import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import fakes
from oakagent import config, prompts, stages
from oakagent.basis import clock, corpora, disk, errors, sandbox, stage, store
from oakagent.basis.config import Corpus
from oakagent.basis.privacy import Visibility

MINIMAL = {
    "identity": {"login": "reviewer-bot"},
    "github": {"owner": "acme"},
    "models": {"review": "test/model-a", "verify": "test/model-b", "names": {"test/model-a": "A"}},
}
TEXT = "first\nsecond\nthird\n"


def declared(root: Path, repos: tuple[str, ...] = ("acme/widget",)) -> dict[str, Corpus]:
    settings = {}
    for name, stages_, public, when in (
        ("technical", ("review-verify",), True, ("*.rs", "Cargo.toml")),
        ("history", ("review-curate", "review-challenge"), False, ()),
    ):
        source = root / (name + ".md")
        source.write_text(TEXT)
        skill = root / (name + "-skill.md")
        skill.write_text("Read the surrounding context.")
        settings[name] = Corpus(
            source=str(source),
            description=f"the {name} corpus",
            stages=stages_,
            repos=repos,
            skill=str(skill),
            public=public,
            when_files=when,
        )
    return settings


@pytest.fixture
def setup(tmp_path: Path):
    settings = declared(tmp_path)
    pinned = corpora.catalog(settings)
    inputs = tmp_path / "input"
    (inputs / "repo/src").mkdir(parents=True)
    (inputs / "repo/src/a.rs").write_text("fn main() {}")
    return settings, pinned, inputs


def test_selection_by_stage_repository_and_files(setup):
    _, pinned, inputs = setup
    expected = {
        "review-commit": set(),
        "review-verify": {"technical"},
        "review-curate": {"history"},
        "review-challenge": {"history"},
        "comment-typos": set(),
    }
    for name, chosen in expected.items():
        assert set(corpora.select(pinned, name, inputs, "acme/widget")) == chosen
        assert corpora.select(pinned, name, inputs, "acme/docs") == {}
    (inputs / "repo/src/a.rs").unlink()
    assert corpora.select(pinned, "review-verify", inputs, "acme/widget") == {}
    (inputs / "repo/src/Cargo.toml").write_text("[package]")
    assert set(corpora.select(pinned, "review-verify", inputs, "acme/widget")) == {"technical"}
    assert set(corpora.select(pinned, "review-curate", inputs, "acme/widget")) == {"history"}


def test_a_pattern_with_a_slash_matches_the_path_from_the_root(tmp_path):
    settings = declared(tmp_path)
    rooted = Corpus(**{**_fields(settings["technical"]), "when_files": ("src/*.rs",)})
    pinned = corpora.catalog({"technical": rooted})
    inputs = tmp_path / "input"
    (inputs / "repo/lib").mkdir(parents=True)
    (inputs / "repo/lib/a.rs").write_text("")
    assert corpora.select(pinned, "review-verify", inputs, "acme/widget") == {}
    (inputs / "repo/src").mkdir()
    (inputs / "repo/src/b.rs").write_text("")
    assert set(corpora.select(pinned, "review-verify", inputs, "acme/widget")) == {"technical"}


def test_a_star_in_when_files_matches_one_path_segment(tmp_path):
    settings = declared(tmp_path)
    nested = Corpus(**{**_fields(settings["technical"]), "when_files": ("crates/*/Cargo.toml",)})
    pinned = corpora.catalog({"technical": nested})
    inputs = tmp_path / "input"
    (inputs / "repo/crates/a/b").mkdir(parents=True)
    (inputs / "repo/crates/a/b/Cargo.toml").write_text("")
    assert corpora.select(pinned, "review-verify", inputs, "acme/widget") == {}
    (inputs / "repo/crates/a/Cargo.toml").write_text("")
    assert set(corpora.select(pinned, "review-verify", inputs, "acme/widget")) == {"technical"}


def test_without_private_corpora_only_public_ones_are_selected(setup):
    _, pinned, inputs = setup
    both = {**pinned, "history": {**pinned["history"], "stages": ["review-verify"]}}
    chosen = corpora.select(both, "review-verify", inputs, "acme/widget", reads=Visibility.PUBLIC)
    assert set(chosen) == {"technical"}


def test_a_stage_reading_private_corpora_is_given_a_private_one(setup):
    _, pinned, inputs = setup
    both = {**pinned, "history": {**pinned["history"], "stages": ["review-verify"]}}
    assert not both["history"]["public"]
    chosen = corpora.select(both, "review-verify", inputs, "acme/widget", reads=Visibility.PRIVATE)
    assert set(chosen) == {"technical", "history"}


def _fields(corpus: Corpus) -> dict[str, Any]:
    return {name: getattr(corpus, name) for name in Corpus.__dataclass_fields__}


def test_disabled_missing_and_changed_sources(setup, tmp_path):
    settings, pinned, _ = setup
    assert corpora.catalog({}) == {}
    Path(settings["technical"].source).unlink()
    missing = corpora.catalog(settings)
    assert missing["technical"]["status"] == "unavailable"
    with pytest.raises(errors.Error):
        corpora.assert_intact(pinned)
    work = tmp_path / "missing"
    work.mkdir()
    result = corpora.audit(work, {"technical": missing["technical"]})
    assert result["references"][0]["status"] == "unavailable"
    off = {**settings, "technical": Corpus(**{**_fields(settings["technical"]), "enabled": False})}
    assert "technical" not in corpora.catalog(off)


@pytest.mark.parametrize(
    ("name", "change", "message"),
    [
        ("Bad Name", {}, "a corpus name"),
        ("ok", {"stages": ()}, "name at least one stage, or leave stages out"),
        ("ok", {"stages": None}, r"corpora\.ok\.stages must name the stages"),
        ("ok", {"repos": ()}, r"corpora\.ok\.repos"),
        ("ok", {"repos": ("",)}, r"corpora\.ok\.repos"),
        ("ok", {"source": ""}, r"corpora\.ok\.source"),
        ("ok", {"description": ""}, r"corpora\.ok\.description"),
        ("ok", {"description": "two\nlines"}, r"corpora\.ok\.description"),
        ("ok", {"when_files": ("",)}, r"corpora\.ok\.when_files"),
        (
            "ok",
            {"stages": ("review-nothing",)},
            "names no stage that reads corpora: review-nothing",
        ),
        (
            "ok",
            {"public": False, "stages": ("followup",)},
            "a private corpus cannot reach followup",
        ),
    ],
)
def test_invalid_corpus_definitions_are_refused(tmp_path, name, change, message):
    corpus = Corpus(**{**_fields(declared(tmp_path)["technical"]), **change})
    with pytest.raises(errors.ConfigError, match=message):
        corpora.check(
            {name: corpus},
            stages=("review-verify", "followup"),
            private_stages=("review-verify",),
        )


def test_a_public_corpus_may_reach_a_stage_a_private_one_may_not(tmp_path):
    corpus = Corpus(**{**_fields(declared(tmp_path)["technical"]), "stages": ("followup",)})
    corpora.check({"ok": corpus}, stages=("followup",), private_stages=())


def test_binding_links_only_the_selected_corpus(setup):
    _, pinned, inputs = setup
    selected = corpora.select(pinned, "review-verify", inputs, "acme/widget")
    corpora.prepare(inputs, selected)
    corpora.bind(inputs, selected)
    link = inputs / "references/technical/source/technical.md"
    assert link.is_symlink()
    assert link.read_text() == TEXT
    assert (inputs / "references/technical/skill.md").is_symlink()
    assert not (inputs / "references/history").exists()
    assert "history" not in disk.read(inputs / "reference-manifest.json")
    with pytest.raises(errors.Error):
        corpora.bind(inputs, selected)


def test_the_agent_view_has_workspace_relative_links_only(setup):
    _, pinned, inputs = setup
    selected = corpora.select(pinned, "review-verify", inputs, "acme/widget")
    view = corpora.visible(selected)["technical"]
    assert view["source"] == {
        "path": "references/technical/source",
        "files": {"technical.md": pinned["technical"]["source"]["files"]["technical.md"]},
    }
    assert view["skill"]["path"] == "references/technical/skill.md"
    assert (view["description"], view["public"]) == ("the technical corpus", True)
    assert str(inputs.parent) not in str(view)


def usage(name: str, status: str, ranges: list[Any], reason: str = "read") -> dict[str, Any]:
    return {"corpus": name, "status": status, "reason": reason, "ranges": ranges}


def test_audit_requires_valid_ranges_and_separate_analysis(setup):
    _, pinned, inputs = setup
    selected = {"technical": pinned["technical"]}
    entry = usage("technical", "consulted", [{"file": "technical.md", "lines": [1, 3]}])
    data: dict[str, Any] = {"references": [entry]}
    disk.write(inputs / "reference-usage.json", data)
    with pytest.raises(errors.AuditError):
        corpora.audit(inputs, selected)
    (inputs / "reference-analysis.md").write_text("Coverage and semantic analysis")
    corpora.audit(inputs, selected)
    # The skill the guide says to follow is context read too.
    entry["ranges"] = [{"file": "skill.md", "lines": [1, 1]}]
    disk.write(inputs / "reference-usage.json", data)
    corpora.audit(inputs, selected)
    for bad in (
        [{"file": "technical.md", "lines": [4, 5]}],
        [{"file": "skill.md", "lines": [2, 2]}],
        [{"file": "technical.md", "lines": [3, 1]}],
        [{"file": "other.md", "lines": [1, 2]}],
        [[1, 3]],
    ):
        entry["ranges"] = bad
        disk.write(inputs / "reference-usage.json", data)
        with pytest.raises(errors.AuditError):
            corpora.audit(inputs, selected)
    entry.update(status="not-needed", ranges=[], reason="No semantic finding")
    disk.write(inputs / "reference-usage.json", data)
    value = corpora.audit(inputs, selected)
    assert value["manifest"] == selected
    assert disk.read(inputs / "reference-usage.json")["provenance"].startswith("agent-reported")


def test_a_file_named_under_source_is_the_same_file(setup):
    _, pinned, inputs = setup
    selected = {"technical": pinned["technical"]}
    entry = usage("technical", "consulted", [{"file": "source/technical.md", "lines": [1, 3]}])
    disk.write(inputs / "reference-usage.json", {"references": [entry]})
    (inputs / "reference-analysis.md").write_text("Coverage and semantic analysis")
    value = corpora.audit(inputs, selected)
    assert value["references"][0]["ranges"] == [{"file": "technical.md", "lines": [1, 3]}]


def test_a_wrong_citation_is_a_citation_error(setup):
    _, pinned, inputs = setup
    entry = usage("technical", "consulted", [{"file": "source/other.md", "lines": [1, 2]}])
    disk.write(inputs / "reference-usage.json", {"references": [entry]})
    (inputs / "reference-analysis.md").write_text("Coverage and semantic analysis")
    with pytest.raises(errors.CitationError):
        corpora.audit(inputs, {"technical": pinned["technical"]})


def test_an_audit_error_is_a_contract_error():
    assert issubclass(corpora.AuditError, errors.ContractError)


def test_only_an_extra_unavailable_known_corpus_is_normalized(setup):
    _, pinned, inputs = setup
    selected = {"history": pinned["history"]}
    original = {
        "references": [
            usage("history", "consulted", [{"file": "history.md", "lines": [1, 3]}]),
            usage("technical", "unavailable", [], "not mounted"),
        ]
    }
    disk.write(inputs / "reference-usage.json", original)
    (inputs / "reference-analysis.md").write_text("Decision coverage")
    value = corpora.audit(inputs, selected, known=pinned)
    assert [x["corpus"] for x in value["references"]] == ["history"]
    assert disk.read(inputs / "reference-usage-normalization.json")["original"] == original
    extra = original["references"][1]
    for bad in (
        dict(extra, status="consulted", ranges=[{"file": "technical.md", "lines": [1, 2]}]),
        dict(extra, corpus="unknown"),
        original["references"][0],
    ):
        disk.write(
            inputs / "reference-usage.json", {"references": [original["references"][0], bad]}
        )
        with pytest.raises(errors.AuditError):
            corpora.audit(inputs, selected, known=pinned)


def test_frozen_corpora_survive_live_edits(setup, tmp_path):
    settings, pinned, _ = setup
    frozen = corpora.freeze(tmp_path / "pinned", pinned)
    live = Path(settings["technical"].source)
    live.write_text("edited while a review runs")
    frozen.assert_intact()
    source = frozen.entries["technical"]["source"]
    assert source["sha256"] == pinned["technical"]["source"]["sha256"]
    copy = Path(source["path"]) / "technical.md"
    assert copy.read_text() == TEXT
    assert source["origin"] == str(live.resolve())
    assert copy.stat().st_mode & 0o222 == 0
    assert Path(source["path"]) in frozen.pinned()
    assert live.resolve() in frozen.pinned()
    copy.chmod(0o644)
    copy.write_text("tampered pinned copy")
    with pytest.raises(errors.Error, match="corpus changed: technical"):
        frozen.assert_intact()


def test_a_source_that_changes_while_pinning_is_refused(setup, tmp_path):
    settings, pinned, _ = setup
    Path(settings["technical"].source).write_text("changed after cataloguing")
    with pytest.raises(errors.Error, match="changed while it was being pinned"):
        corpora.freeze(tmp_path / "pinned", pinned)


def directory(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    root = tmp_path / "notes"
    (root / "2024").mkdir(parents=True)
    (root / "2024/march.md").write_text("one\ntwo\n")
    (root / "index.md").write_text("index\n")
    (root / ".git").mkdir()
    (root / ".git/HEAD").write_text("ref")
    corpus = Corpus(
        source=str(root), description="meeting notes", stages=("review-curate",), repos=("*",)
    )
    return root, corpora.catalog({"notes": corpus})


def test_a_directory_source_pins_every_file(tmp_path):
    root, pinned = directory(tmp_path)
    files = pinned["notes"]["source"]["files"]
    assert set(files) == {"2024/march.md", "index.md"}
    assert files["2024/march.md"]["lines"] == 2
    assert pinned["notes"]["public"] is False
    frozen = corpora.freeze(tmp_path / "pinned", pinned)
    tree = Path(frozen.entries["notes"]["source"]["path"])
    assert (tree / "2024/march.md").read_text() == "one\ntwo\n"
    assert not (tree / ".git").exists()
    (root / "index.md").write_text("rewritten live")
    frozen.assert_intact()
    work = tmp_path / "work"
    work.mkdir()
    corpora.bind(work, frozen.entries)
    assert (work / "references/notes/source/2024/march.md").read_text() == "one\ntwo\n"
    assert set(frozen.private()) == {tree / "2024/march.md", tree / "index.md"}


@pytest.mark.parametrize("edit", ["added", "removed", "changed"])
def test_a_directory_notices_an_added_removed_or_changed_file(tmp_path, edit):
    root, pinned = directory(tmp_path)
    if edit == "added":
        (root / "2024/april.md").write_text("new")
    elif edit == "removed":
        (root / "index.md").unlink()
    else:
        (root / "index.md").write_text("other")
    with pytest.raises(errors.Error, match="corpus changed: notes source"):
        corpora.assert_intact(pinned)
    with pytest.raises(errors.Error, match="changed while it was being pinned"):
        corpora.freeze(tmp_path / "pinned", pinned)


@pytest.mark.parametrize("edit", ["added", "removed", "hidden", "link"])
def test_a_pinned_directory_notices_an_added_or_removed_file(tmp_path, edit):
    _, pinned = directory(tmp_path)
    frozen = corpora.freeze(tmp_path / "pinned", pinned)
    tree = Path(frozen.entries["notes"]["source"]["path"])
    (tree / "2024").chmod(0o755)
    if edit == "added":
        (tree / "2024/april.md").write_text("planted")
    elif edit == "hidden":
        (tree / "2024/.planted").write_text("planted")
    elif edit == "link":
        (tree / "2024/elsewhere.md").symlink_to(tmp_path / "notes/index.md")
    else:
        (tree / "2024/march.md").unlink()
    with pytest.raises(errors.Error, match="corpus changed: notes source"):
        frozen.assert_intact()


def test_links_inside_a_folder_source_are_left_out(tmp_path):
    root, _ = directory(tmp_path)
    outside = tmp_path / "outside"
    (outside / "deep").mkdir(parents=True)
    (outside / "secret.md").write_text("outside the corpus")
    (outside / "deep/more.md").write_text("outside the corpus")
    (root / "secret.md").symlink_to(outside / "secret.md")
    (root / "deep").symlink_to(outside / "deep")
    corpus = Corpus(source=str(root), description="notes", stages=("s",), repos=("*",))
    pinned = corpora.catalog({"notes": corpus})
    assert set(pinned["notes"]["source"]["files"]) == {"2024/march.md", "index.md"}
    frozen = corpora.freeze(tmp_path / "pinned", pinned)
    tree = Path(frozen.entries["notes"]["source"]["path"])
    assert sorted(p.relative_to(tree).as_posix() for p in tree.rglob("*")) == [
        "2024",
        "2024/march.md",
        "index.md",
    ]
    frozen.assert_intact()


def test_nothing_configured_gives_an_empty_pinned_that_does_nothing(tmp_path):
    frozen = corpora.freeze(tmp_path / "pinned", corpora.catalog({}))
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    frozen.assert_intact()
    assert frozen.pinned() == []
    assert frozen.private() == []
    assert frozen.select("review-verify", inputs, "acme/widget") == {}
    frozen.prepare(inputs, {})
    assert frozen.bind(inputs, {}) == []
    assert frozen.instructions({}) == ""
    assert frozen.audit(inputs, {}) == {}
    assert list(inputs.iterdir()) == []
    assert not (tmp_path / "pinned").exists()


def test_instructions_name_each_corpus_and_say_what_may_be_cited(setup):
    settings, pinned, _ = setup
    assert corpora.instructions({}) == ""
    text = corpora.instructions(pinned)
    assert "reference-usage.json" in text
    assert "`technical` (public): the technical corpus" in text
    assert "`history` (private): the history corpus" in text
    assert "Rust" not in text and "decision" not in text.casefold()
    Path(settings["technical"].source).unlink()
    gone = corpora.catalog(settings)
    assert "Do not claim" in corpora.instructions({"technical": gone["technical"]})


def test_only_public_corpora_may_be_cited_in_a_posted_finding(setup):
    _, pinned, _ = setup
    corpora.check_refs(pinned, ["technical", "history"])
    corpora.check_refs(pinned, ["technical"], posted=True)
    with pytest.raises(errors.ContractError, match="private corpus"):
        corpora.check_refs(pinned, ["history"], posted=True)
    with pytest.raises(errors.ContractError, match="delivered"):
        corpora.check_refs({"history": pinned["history"]}, ["technical"])
    with pytest.raises(errors.ContractError, match="delivered"):
        corpora.check_refs(pinned, "technical")


def test_basis_holds_no_stage_name_of_oakagent():
    source = Path(corpora.__file__).read_text()
    assert not [n for n in prompts.names() if f'"{n}"' in source]


def pyright(tmp_path: Path, source: str) -> subprocess.CompletedProcess[str]:
    tool = Path(sys.executable).parent / "pyright"
    if not tool.exists():
        pytest.skip("pyright is not installed")
    probe = tmp_path / "probe.py"
    probe.write_text(source)
    return subprocess.run(
        [str(tool), "--pythonpath", sys.executable, str(probe)],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )


def test_pinned_satisfies_the_agent_interface(tmp_path):
    ok = pyright(
        tmp_path,
        "from oakagent.basis import corpora, stage\n"
        "conforming: stage.References = corpora.Pinned()\n",
    )
    assert ok.returncode == 0, ok.stdout
    bad = pyright(
        tmp_path,
        "from oakagent.basis import stage\n\n"
        "class Partial:\n    def assert_intact(self) -> None: ...\n\n"
        "conforming: stage.References = Partial()\n",
    )
    assert bad.returncode != 0


@pytest.fixture
def unconfined() -> sandbox.Sandbox:
    return fakes.Unconfined()


def build(
    home: store.Disk, runtime: fakes.FakeRuntime, chosen: sandbox.Sandbox, pinned: corpora.Pinned
) -> stage.Agent:
    settings = config.parse({**MINIMAL, "agents": {"retries": 0}})
    return stage.Agent(
        config.stage_settings(settings),
        home,
        runtime,
        chosen,
        clock.Deadline(60),
        home=home.root.parent,
        hooks=stages.hooks(settings, home),
        prompts=prompts.loader,
        references=pinned,
    )


def prepared(home: store.Disk, inputs: Path) -> Path:
    target = home.root.parent / "runs/r1/stage/input"
    target.parent.mkdir(parents=True)
    inputs.rename(target)
    disk.write(target / "meta.json", {"repo": "acme/widget"})
    return target


def test_the_agent_binds_the_selected_corpus_and_records_usage(setup, tmp_path, unconfined):
    _, pinned, inputs = setup
    home = store.Disk(tmp_path / "home" / "state")
    inputs = prepared(home, inputs)

    def consult(work: Path, log: Path, turn: Any) -> None:
        assert (work / "references/technical/source/technical.md").read_text() == TEXT
        assert not (work / "references/history").exists()
        ranges = [{"file": "technical.md", "lines": [1, 3]}]
        disk.write(
            work / "reference-usage.json", {"references": [usage("technical", "consulted", ranges)]}
        )
        (work / "reference-analysis.md").write_text("Coverage report")
        disk.write(work / "result.json", {"post": [], "suppressed": []})

    runtime = fakes.FakeRuntime({"review-verify": [consult]})
    frozen = corpora.freeze(home.root / "references", pinned)
    _, work = build(home, runtime, unconfined, frozen).run(
        inputs, "review-verify", "review", lambda v, w: v
    )
    recorded = disk.read(work / "reference-usage.json")
    assert (
        recorded["manifest"]["technical"]["source"]["sha256"]
        == (pinned["technical"]["source"]["sha256"])
    )
    assert not (inputs / "references").exists()
    assert set(runtime.calls[0].hidden) >= set(frozen.pinned())
    assert disk.read(work / "reference-manifest.json")["technical"]["public"] is True


@pytest.mark.parametrize("target", ["live", "pinned"])
def test_a_corpus_edited_during_a_stage_stops_it_as_changed(setup, tmp_path, unconfined, target):
    settings, pinned, inputs = setup
    home = store.Disk(tmp_path / "home" / "state")
    inputs = prepared(home, inputs)
    corpus = corpora.freeze(home.root / "references", pinned) if target == "pinned" else None
    held = corpus or corpora.Pinned(pinned)

    def edit(work: Path, log: Path, turn: Any) -> None:
        if corpus:
            copy = Path(corpus.entries["technical"]["source"]["path"]) / "technical.md"
            copy.chmod(0o644)
            copy.write_text("Changed during the stage")
        else:
            Path(settings["technical"].source).write_text("Changed externally")
        disk.write(work / "result.json", {"post": [], "suppressed": []})

    runtime = fakes.FakeRuntime({"review-verify": [edit]})
    with pytest.raises(errors.Error, match="corpus changed: technical"):
        build(home, runtime, unconfined, held).run(
            inputs, "review-verify", "review", lambda v, w: v
        )
    assert not (inputs.parent / "attempt-1/execution.json").exists()


def test_a_failed_audit_preserves_the_valid_output(setup, tmp_path, unconfined):
    _, pinned, inputs = setup
    home = store.Disk(tmp_path / "home" / "state")
    inputs = prepared(home, inputs)
    runtime = fakes.FakeRuntime({"review-verify": [{"post": [], "suppressed": []}]})
    with pytest.raises(errors.AuditError, match="technical output preserved"):
        build(home, runtime, unconfined, corpora.Pinned(pinned)).run(
            inputs, "review-verify", "review", lambda v, w: v
        )
    assert (inputs.parent / "attempt-1/result.json").exists()
    assert (inputs.parent / "attempt-1/reference-audit-failure.json").exists()
    assert not (inputs.parent / "attempt-2").exists()


def test_the_same_session_repairs_a_refused_audit(setup, tmp_path, unconfined):
    _, pinned, inputs = setup
    home = store.Disk(tmp_path / "home" / "state")
    inputs = prepared(home, inputs)

    def report(name: str) -> Any:
        def write(work: Path, log: Path, turn: Any) -> None:
            ranges = [{"file": name, "lines": [1, 3]}]
            references = [usage("technical", "consulted", ranges)]
            disk.write(work / "reference-usage.json", {"references": references})
            (work / "reference-analysis.md").write_text("Coverage report")
            disk.write(work / "result.json", {"post": [], "suppressed": []})

        return write

    runtime = fakes.FakeRuntime(
        {"review-verify": [report("source/other.md"), report("technical.md")]}
    )
    _, work = build(home, runtime, unconfined, corpora.Pinned(pinned)).run(
        inputs, "review-verify", "review", lambda v, w: v
    )
    assert "without the source/ prefix" in runtime.calls[1].prompt
    assert disk.read(work / "execution.json")["attempt"] == 1


def test_an_arm_without_extra_context_gets_no_corpora(setup, tmp_path, unconfined):
    _, pinned, inputs = setup
    home = store.Disk(tmp_path / "home" / "state")
    inputs = prepared(home, inputs)

    def blank(work: Path, log: Path, turn: Any) -> None:
        assert not (work / "references").exists()
        assert disk.read(work / "reference-manifest.json") == {}
        disk.write(work / "result.json", {"post": [], "suppressed": []})

    runtime = fakes.FakeRuntime({"review-verify": [blank]})
    build(home, runtime, unconfined, corpora.Pinned(pinned)).run(
        inputs, "review-verify", "review", lambda v, w: v, with_references=False
    )


def test_a_stage_without_private_corpora_still_gets_the_public_ones(setup, tmp_path, unconfined):
    _, pinned, inputs = setup
    home = store.Disk(tmp_path / "home" / "state")
    inputs = prepared(home, inputs)
    both = {**pinned, "history": {**pinned["history"], "stages": ["review-verify"]}}

    def public(work: Path, log: Path, turn: Any) -> None:
        assert (work / "references/technical").exists()
        assert not (work / "references/history").exists()
        disk.write(
            work / "reference-usage.json",
            {"references": [usage("technical", "not-needed", [], "no claim")]},
        )
        disk.write(work / "result.json", {"post": [], "suppressed": []})

    runtime = fakes.FakeRuntime({"review-verify": [public]})
    build(home, runtime, unconfined, corpora.Pinned(both)).run(
        inputs, "review-verify", "review", lambda v, w: v, reads=Visibility.PUBLIC
    )


def test_a_file_read_under_another_name_is_on_the_record(setup):
    _, pinned, inputs = setup
    entry = usage("technical", "consulted", [{"file": "source/technical.md", "lines": [1, 3]}])
    disk.write(inputs / "reference-usage.json", {"references": [entry]})
    (inputs / "reference-analysis.md").write_text("Coverage and semantic analysis")
    corpora.audit(inputs, {"technical": pinned["technical"]})
    record = disk.read(inputs / "reference-usage-normalization.json")
    assert record["changes"] == [
        'references[0].ranges[0].file: read "source/technical.md" as "technical.md"'
    ]
    assert record["original"]["references"][0]["ranges"][0]["file"] == "source/technical.md"


def test_a_range_past_the_files_end_is_cut_there_and_on_the_record(setup):
    _, pinned, inputs = setup
    size = pinned["technical"]["source"]["files"]["technical.md"]["lines"]
    entry = usage("technical", "consulted", [{"file": "technical.md", "lines": [1, size + 9]}])
    disk.write(inputs / "reference-usage.json", {"references": [entry]})
    (inputs / "reference-analysis.md").write_text("Coverage and semantic analysis")
    corpora.audit(inputs, {"technical": pinned["technical"]})
    record = disk.read(inputs / "reference-usage-normalization.json")
    assert record["changes"] == [
        f"references[0].ranges[0].lines: cut [1, {size + 9}] to [1, {size}], the file's end"
    ]
    assert record["original"]["references"][0]["ranges"][0]["lines"] == [1, size + 9]


def test_an_audit_error_names_the_entry_and_range(setup):
    _, pinned, inputs = setup
    selected = {"technical": pinned["technical"]}
    (inputs / "reference-analysis.md").write_text("Coverage and semantic analysis")
    for ranges, kind, message in (
        (
            [{"file": "technical.md", "lines": [1, 3]}, {"file": "technical.md", "lines": [9, 12]}],
            errors.CitationError,
            r"references\[0\]: ranges\[1\]: lines \[9, 12\] are not within technical",
        ),
        (
            [{"file": "technical.md", "lines": [3]}],
            errors.CitationError,
            r"references\[0\]\.ranges\[0\]\.lines: expected at least 2 items; got 1",
        ),
        (
            [{"path": "technical.md", "lines": [1, 3]}],
            errors.CitationError,
            r'references\[0\]\.ranges\[0\]: needs "file"; got "path", "lines"',
        ),
    ):
        disk.write(
            inputs / "reference-usage.json",
            {"references": [usage("technical", "consulted", ranges)]},
        )
        with pytest.raises(kind, match=message):
            corpora.audit(inputs, selected)
    disk.write(inputs / "reference-usage.json", {"references": [usage("technical", "used", [])]})
    with pytest.raises(
        errors.AuditError, match=r"references\[0\]\.status: expected one of"
    ) as caught:
        corpora.audit(inputs, selected)
    assert not isinstance(caught.value, errors.CitationError)
    disk.write(inputs / "reference-usage.json", {"references": []})
    with pytest.raises(errors.AuditError, match="omitted 1 of the corpora"):
        corpora.audit(inputs, selected)


def test_a_stage_that_may_consult_a_corpus_is_given_the_report_schema(setup):
    _, pinned, inputs = setup
    corpora.prepare(inputs, {"technical": pinned["technical"]})
    assert disk.read(inputs / corpora.USAGE_SCHEMA) == corpora.USAGE
    corpora.prepare(inputs, {})
    assert not (inputs / corpora.USAGE_SCHEMA).exists()


def test_a_hard_linked_reference_analysis_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "secret"
    outside.write_text("host secret\n")
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "reference-usage.json").hardlink_to(outside)
    with pytest.raises(errors.AuditError, match="evidence artifact"):
        corpora._evidence(tmp_path / "work", "reference-usage.json")

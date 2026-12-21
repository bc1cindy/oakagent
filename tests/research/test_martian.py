from pathlib import Path
from typing import Any

import pytest

import stages
import world
from oakagent import cli, config, signature
from oakagent.basis import disk
from oakagent.research import martian
from oakagent.review import repro
from oakagent.review.publish import compose, rendered
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

URL = "https://github.com/ai-code-review-evaluation/sentry-greptile/pull/1"
CONFIG = config.parse(stages.MINIMAL)
SNAPSHOT = Snapshot("ai-code-review-evaluation/sentry-greptile", 1, "a" * 40, "b" * 40, "main")
MAP = {URL: "ai-code-review-evaluation/sentry-greptile#1"}
GOLDEN = {
    "pr_title": "Title",
    "url": URL,
    "original_url": "https://github.com/getsentry/sentry/pull/9",
    "az_comment": "note",
    "comments": [{"comment": "bug", "severity": "High", "category": "logic"}],
}
FINDINGS = [
    {
        "id": "a",
        "title": "Null deref",
        "body": "It crashes.",
        "path": "a.py",
        "line": 3,
        "side": "R",
    },
    {"id": "b", "body": "No title.", "path": "b.py", "line": 8, "side": "R"},
]


def golden(tmp_path: Path, *entries: dict[str, Any]) -> Path:
    folder = tmp_path / "golden"
    disk.write(folder / "sentry.json", list(entries or [GOLDEN]))
    return folder


def run(
    home: Path,
    name: str,
    post: list[dict[str, Any]] | None,
    folder: str = "AI-Code-Review-Evaluation-sentry-greptile-pr1",
) -> Path:
    root = home / "runs" / folder / name
    manifest: dict[str, Any] = {
        "snapshot": SNAPSHOT.as_dict(),
        "recipe": "r",
        "created_at": f"at-{name}",
    }
    if post is not None:
        manifest["final_digest"] = "x"
        disk.write(root / "final.json", {"post": post})
    disk.write(root / "manifest.json", manifest)
    return root


def footer() -> str:
    return "\n\n" + signature.footer("a" * 7, config=CONFIG)


def test_a_finished_run_becomes_one_oakagent_review(tmp_path: Path) -> None:
    run(tmp_path, "01", FINDINGS)
    data, missing = martian.export(tmp_path, golden(tmp_path), MAP, CONFIG)
    assert missing == []
    (review,) = data[URL]["reviews"]
    assert review["tool"] == "oakagent"
    assert review["repo_name"] == "ai-code-review-evaluation/sentry-greptile"
    assert review["pr_url"] == URL
    assert review["review_comments"] == [
        {
            "path": c["path"],
            "line": c["line"],
            "body": rendered(c) + footer(),
            "created_at": "at-01",
        }
        for c in FINDINGS
    ]
    assert review["review_comments"][0]["body"].startswith("**Null deref**\n\nIt crashes.")


def test_pull_request_findings_become_the_one_review_body(tmp_path: Path) -> None:
    level = [
        {"id": "p", "scope": "pr", "title": "Scope", "body": "Wide."},
        {"id": "q", "scope": "pr", "body": "Wider."},
    ]
    root = run(tmp_path, "01", [*level, *FINDINGS])
    data, _ = martian.export(tmp_path, golden(tmp_path), MAP, CONFIG)
    first, *inline = data[URL]["reviews"][0]["review_comments"]
    assert first == {
        "path": None,
        "line": None,
        "body": "**Scope**\n\nWide.\n\nWider." + footer(),
        "created_at": "at-01",
    }
    assert [c["path"] for c in inline] == ["a.py", "b.py"]
    body, _ = compose(CONFIG, Run(root, SNAPSHOT, "r"), [*level, *FINDINGS])
    assert first["body"] == body


@pytest.mark.parametrize("shown", [False, True])
def test_bodies_are_byte_equal_to_what_post_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shown: bool
) -> None:
    monkeypatch.setattr(
        repro, "blocks", lambda final, candidates: {c["id"]: "\n\nBLOCK" for c in final}
    )
    w = world.build(tmp_path, monkeypatch, {"review": {"show_failing_tests": shown}})
    w.pipeline.review("acme/widget", 1)
    sent = w.github.sent[-1]["comments"]
    mapping = {URL: "acme/widget#1"}
    data, missing = martian.export(w.ctx.home, golden(tmp_path), mapping, w.ctx.config)
    assert missing == []
    exported = data[URL]["reviews"][0]["review_comments"]
    assert [c["body"] for c in exported] == [c["body"] for c in sent]
    assert [(c["path"], c["line"]) for c in exported] == [(c["path"], c["line"]) for c in sent]
    assert ("BLOCK" in sent[0]["body"]) is shown


def test_a_malformed_golden_url_is_listed_not_raised(tmp_path: Path) -> None:
    run(tmp_path, "01", [])
    bad = dict(GOLDEN, url="not-a-pull-request")
    data, missing = martian.export(
        tmp_path, golden(tmp_path, GOLDEN, bad), {**MAP, bad["url"]: "x/y#1"}, CONFIG
    )
    assert list(data) == [URL]
    assert missing == ["not-a-pull-request"]


def test_a_clean_run_is_an_empty_review(tmp_path: Path) -> None:
    run(tmp_path, "01", [])
    data, missing = martian.export(tmp_path, golden(tmp_path), MAP, CONFIG)
    assert missing == []
    assert data[URL]["reviews"][0]["review_comments"] == []


def test_a_missing_run_is_listed_not_written(tmp_path: Path) -> None:
    run(tmp_path, "01", None)
    data, missing = martian.export(tmp_path, golden(tmp_path), MAP, CONFIG)
    assert data == {}
    assert missing == [URL]


def test_an_unmapped_url_is_missing_and_the_map_picks_the_pull_request(tmp_path: Path) -> None:
    run(tmp_path, "01", FINDINGS)
    assert martian.export(tmp_path, golden(tmp_path), {}, CONFIG) == ({}, [URL])
    elsewhere = {URL: "Other/Copy#4"}
    run(tmp_path, "01", [], "other-copy-pr4")
    data, missing = martian.export(tmp_path, golden(tmp_path), elsewhere, CONFIG)
    assert missing == []
    assert (
        data[URL]["reviews"][0]["pr_url"]
        == "https://github.com/ai-code-review-evaluation/sentry-greptile/pull/1"
    )


def test_a_missing_home_lists_every_url(tmp_path: Path) -> None:
    assert martian.export(tmp_path, golden(tmp_path), MAP, CONFIG) == ({}, [URL])


def test_the_latest_finished_run_wins(tmp_path: Path) -> None:
    run(tmp_path, "01", FINDINGS)
    run(tmp_path, "02", FINDINGS[:1])
    run(tmp_path, "03", None)
    data, _ = martian.export(tmp_path, golden(tmp_path), MAP, CONFIG)
    comments = data[URL]["reviews"][0]["review_comments"]
    assert [c["created_at"] for c in comments] == ["at-02"]


def test_golden_fields_are_copied(tmp_path: Path) -> None:
    run(tmp_path, "01", [])
    data, _ = martian.export(tmp_path, golden(tmp_path), MAP, CONFIG)
    entry = data[URL]
    assert {k: v for k, v in entry.items() if k != "reviews"} == {
        "pr_title": "Title",
        "original_url": GOLDEN["original_url"],
        "source_repo": "sentry-greptile",
        "golden_comments": GOLDEN["comments"],
        "golden_source_file": "sentry.json",
        "az_comment": "note",
    }


def test_the_command_writes_the_file_and_prints_the_missing(tmp_path: Path, capsys: Any) -> None:
    disk.write(tmp_path / "config.json", stages.MINIMAL)
    run(tmp_path, "01", FINDINGS)
    disk.write(tmp_path / "map.json", MAP)
    other = dict(GOLDEN, url=URL.replace("pull/1", "pull/2"))
    out = tmp_path / "out.json"
    argv = ["--home", str(tmp_path), "research", "bench-export", "--format", "martian"]
    argv += [
        "--golden",
        str(golden(tmp_path, GOLDEN, other)),
        "--map",
        str(tmp_path / "map.json"),
        "--out",
        str(out),
    ]
    assert cli.main(argv) == 0
    assert capsys.readouterr().out.splitlines() == [other["url"]]
    assert list(disk.read(out)) == [URL]
    argv[argv.index("--golden") + 1] = str(golden(tmp_path))
    assert cli.main(argv) == 0
    assert capsys.readouterr().out == ""


def test_a_comment_reproducing_a_private_corpus_is_dropped_and_reported(
    tmp_path: Path, capsys: Any
) -> None:
    notes = tmp_path / "state/references/minutes.md"
    secret = "the board decided to sunset the legacy billing service before the merger closes"
    notes.parent.mkdir(parents=True)
    notes.write_text(secret + "\n")
    leaking = dict(FINDINGS[0], body=f"As agreed, {secret}.")
    root = run(tmp_path, "01", [leaking, FINDINGS[1]])
    entry = {"status": "available", "public": False, "source": {"path": str(notes)}}
    disk.write(root / "reference-manifest.json", {"minutes": entry})
    data, _ = martian.export(tmp_path, golden(tmp_path), MAP, CONFIG)
    comments = data[URL]["reviews"][0]["review_comments"]
    assert [c["path"] for c in comments] == ["b.py"]
    assert secret not in str(data)
    assert f"{URL}: dropped a: reproduces private corpus text" in capsys.readouterr().err

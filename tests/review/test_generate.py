import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

import pytest

import fakes
from oakagent import config, ledger, prompts
from oakagent.basis import clock, disk, errors, identity, process, store, text
from oakagent.basis.repository import Repository
from oakagent.basis.sandbox import Network
from oakagent.basis.stage import Agent
from oakagent.config import Mode
from oakagent.review import generate, guard, run
from oakagent.review.context import Context
from oakagent.review.pack import Pack
from oakagent.snapshot import Snapshot

BOT = identity.Token("reviewer-bot", "synthetic-secret")
MINIMAL = {
    "identity": {"login": "reviewer-bot"},
    "github": {"owner": "acme"},
    "models": {"review": "test/model-a", "verify": "test/model-b"},
}
PATCH = "diff --git a/a.rs b/a.rs\n--- a/a.rs\n+++ b/a.rs\n@@ -1 +1 @@\n-old\n+change 2\n"


def git(where: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(where), "-c", "user.name=alice", "-c", "user.email=a@example.org", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def finding(sha: str, claim: str = "bad result", **extra: Any) -> dict[str, Any]:
    return {
        "path": "a.rs",
        "line": 1,
        "side": "RIGHT",
        "quote": "new",
        "body": claim,
        "category": "correctness",
        "numeric_claims": [],
        "evidence": {"kind": "run", "claim": claim, "artifact": "evidence/proof.txt"},
        **extra,
    }


class Recorded(fakes.Unconfined):
    """Records each confined command and runs it as given."""

    def __init__(self) -> None:
        self.sessions: list[dict[str, Any]] = []

    def wrap(self, argv: Sequence[str], **kwargs: Any) -> list[str]:
        self.sessions.append({"argv": list(argv), **kwargs})
        return list(argv)


class Reviewer:
    """Stands in for the agent: validates what it writes the way the real one does."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.sandbox = Recorded()
        self.calls: list[dict[str, Any]] = []
        self.make: Callable[[str, int], list[dict[str, Any]]] = lambda sha, i: [finding(sha)]
        self.fail: Callable[[str, int], None] = lambda sha, i: None
        self.lock = threading.Lock()
        self.patch = ""
        self.executed: list[dict[str, Any]] = []
        self.prefetched: list[Path] = []

    def prefetch(self, inputs: Path) -> None:
        self.prefetched.append(inputs)

    def execute(self, argv: list[str], *, cwd: Path, **kwargs: Any) -> process.Completed:
        """Stands in for cargo in a sandbox session: the test fails where `a.rs` changed."""
        patched = (cwd / "tests/proof.rs").is_file()
        self.executed.append({"argv": argv, "patched": patched, "where": cwd.parent.name, **kwargs})
        if "--list" in argv:
            return process.Completed(0, "proves_it: test\n", "")
        failed = "change" in (cwd / "a.rs").read_text()
        line = f"test proves_it ... {'FAILED' if failed else 'ok'}\n"
        return process.Completed(101 if failed else 0, line, "")

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kwargs: Any):
        meta = disk.read(inputs / "meta.json")
        sha = meta["commit_sha"]
        index = int(inputs.parent.name.rsplit("-s", 1)[1])
        with self.lock:
            self.calls.append(
                {
                    "stage": stage,
                    "sha": sha,
                    "index": index,
                    "inputs": inputs,
                    "meta": meta,
                    "ocr": sorted(p.name for p in (inputs / "ocr").iterdir()),
                    **kwargs,
                }
            )
        self.fail(sha, index)
        work = inputs.parent / "attempt-1"
        shutil.copytree(inputs, work)
        (work / "evidence").mkdir()
        (work / "evidence/proof.txt").write_text(f"proof {sha} {index}")
        (work / "agent.log").write_text("")
        (work / "evidence/t.patch").write_text(self.patch)
        result = {"commit_sha": sha, "post": self.make(sha, index), "suppressed": []}
        return validate(result, work), work

    def stages(self) -> list[tuple[str, int]]:
        return sorted((c["sha"], c["index"]) for c in self.calls)

    def hidden(self) -> list[Path]:
        return [self.home]


class World:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]):
        work = root / "work"
        work.mkdir()
        git(work, "init", "-q", "-b", "main")
        for name, content in files.items():
            (work / name).write_text(content)
        git(work, "add", ".")
        git(work, "commit", "-qm", "base")
        base = git(work, "rev-parse", "HEAD")
        self.commits = []
        for number in (1, 2):
            (work / "a.rs").write_text(f"change {number}\n")
            git(work, "commit", "-qam", f"change {number}")
            self.commits.append(git(work, "rev-parse", "HEAD"))
        head = self.commits[-1]
        bare = root / "remote/acme/widget"
        bare.parent.mkdir(parents=True)
        git(work, "clone", "-q", "--bare", str(work), str(bare))
        git(bare, "update-ref", "refs/pull/1/head", head)
        self.snapshot = Snapshot("acme/widget", 1, head, base, "main")
        self.root = root
        self.reviewer = Reviewer(root / "home")
        self.store = store.Disk(root / "home" / "state")
        self.settings: dict[str, Any] = {}
        self.cache = root / "home/cache/repos"
        self.remote = f"file://{root / 'remote'}"
        self.monkeypatch = monkeypatch

    def context(self) -> Context:
        return Context(
            home=self.root / "home",
            config=config.parse({**MINIMAL, **self.settings}),
            store=self.store,
            ledger=ledger.Ledger(self.store),
            github=cast(Any, None),
            identity=BOT,
            agent=cast(Agent, self.reviewer),
            deadline=clock.Deadline(60),
            references=None,
            mode=Mode.LIVE,
        )

    def pack(self, started: run.Run, commits: list[str] | None = None) -> Pack:
        repository = Repository(
            self.cache, "acme/widget", BOT, clock.Deadline(60), remote=self.remote
        )
        repository.fetch(1, (self.snapshot.head, self.snapshot.base))
        root = started.root
        instructions, context, pool = root / "instructions", root / "context", root / "evidence"
        for folder in (instructions, context, pool):
            folder.mkdir()
        (instructions / "AGENTS.md").write_text("rules\n")
        disk.write(root / "context-manifest.json", [])
        shas = commits or self.commits
        return Pack([{"sha": s} for s in shas], {}, repository, "", "", instructions, context, pool)

    def generate(self, commits: list[str] | None = None) -> tuple[list[dict[str, Any]], Pack]:
        ctx = self.context()
        started = run.start(ctx, self.snapshot, "recipe")
        pack = self.pack(started, commits)
        return generate.samples(
            ctx, started, self.snapshot, pack, generate.newest(ctx.config, pack)
        ), pack

    def cover(self, patch: str) -> list[dict[str, Any]]:
        ctx = self.context()
        started = run.start(ctx, self.snapshot, "recipe")
        pack = self.pack(started)
        head, base = self.snapshot.head, self.snapshot.base
        change = generate.Change(head, base, patch, ("a.rs",), text.digest(patch))
        return generate.samples(ctx, started, self.snapshot, pack, [change])


REAL_RUN = process.run


def ours(fake: Callable[..., process.Completed], argv: list[str], **kwargs: Any):
    """Only the hint tool is faked; git still runs."""
    return fake(argv, **kwargs) if Path(argv[0]).name == "ocr" else REAL_RUN(argv, **kwargs)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setattr(generate.shutil, "which", lambda name: None)
    return World(tmp_path, monkeypatch, {"a.rs": "old\n"})


def test_each_commit_is_sampled_independently_and_the_samples_merged(world: World) -> None:
    results, _ = world.generate()
    assert world.reviewer.stages() == sorted((sha, i) for sha in world.commits for i in (1, 2))
    assert {c["stage"] for c in world.reviewer.calls} == {"review-commit"}
    assert [r["samples_run"] for r in results] == [2, 2]
    for sha, result in zip(world.commits, results, strict=True):
        [merged] = result["post"]
        assert merged["samples"] == [1, 2]
        assert merged["source_commit"] == sha
        assert merged["evidence"]["artifact"].startswith("evidence/")
        assert merged["evidence"]["sha256"]


def test_only_the_last_commits_are_sampled(world: World) -> None:
    world.settings = {"review": {"max_commits_per_pr": 1}}
    results, _ = world.generate()
    assert len(results) == 1
    assert {c["sha"] for c in world.reviewer.calls} == {world.commits[-1]}


def test_evidence_lands_in_the_pool_by_content(world: World) -> None:
    results, pack = world.generate()
    pool = {p.name for p in pack.pool.iterdir()}
    shown = {Path(f["evidence"]["artifact"]).name for r in results for f in r["post"]}
    supported = {Path(e["artifact"]).name for r in results for f in r["post"] for e in f["support"]}
    assert shown <= supported <= pool
    assert len(pool) == 4


def test_a_sample_gets_the_commit_and_its_inputs(world: World) -> None:
    world.generate([world.commits[0]])
    call = world.reviewer.calls[0]
    meta = call["meta"]
    assert (meta["repo"], meta["number"], meta["languages"]) == ("acme/widget", 1, [])
    assert meta["parent_sha"] == world.snapshot.base
    assert meta["pr_head_sha"] == world.snapshot.head
    inputs = call["inputs"]
    assert (inputs / "repo/a.rs").read_text() == "change 1\n"
    assert "change 1" in (inputs / "diff.patch").read_text()
    assert (inputs / "instructions/AGENTS.md").exists() and (inputs / "context").is_dir()
    assert call["languages"] == ()


def test_a_rust_snapshot_asks_for_rust_guidance(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(generate.shutil, "which", lambda name: None)
    world = World(tmp_path, monkeypatch, {"a.rs": "old\n", "Cargo.toml": "[package]\n"})
    world.generate([world.commits[0]])
    assert world.reviewer.calls[0]["meta"]["languages"] == ["rust"]
    assert world.reviewer.calls[0]["meta"]["test_runner"] == "cargo"
    assert world.reviewer.calls[0]["languages"] == ("rust",)


def test_a_test_without_a_runner_stays_unproven(world: World) -> None:
    world.reviewer.make = lambda sha, i: [
        finding(sha, repro={"source": "evidence/proof.txt", "name": "x/t"})
    ]
    results, _ = world.generate([world.commits[0]])
    [merged] = results[0]["post"]
    assert "repro" not in merged
    assert merged["repro_refused"] == "no test runner applies to this tree"


TEST_PATCH = "--- /dev/null\n+++ b/tests/proof.rs\n@@ -0,0 +1 @@\n+#[test] fn proves_it() {}\n"


def test_the_harness_runs_the_test_on_the_commit_and_its_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(generate.shutil, "which", lambda name: None)
    world = World(tmp_path, monkeypatch, {"a.rs": "old\n", "Cargo.toml": "[package]\n"})
    world.reviewer.patch = TEST_PATCH
    world.reviewer.make = lambda sha, i: [
        finding(sha, repro={"source": "evidence/t.patch", "name": "widget/proves_it"})
    ]
    results, _ = world.generate([world.commits[0]])
    [merged] = results[0]["post"]
    assert merged["repro"]["parent"] == "passes"
    assert merged["repro"]["command"] == (
        "cargo test -p widget proves_it -- --exact --include-ignored"
    )
    runs = world.reviewer.executed
    assert {r["where"] for r in runs} == {"commit", "parent"}
    assert all(r["patched"] for r in runs)
    assert {p.name for p in world.reviewer.prefetched} == {"commit", "parent"}


def test_a_pull_request_that_changes_an_entry_point_runs_no_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(generate.shutil, "which", lambda name: None)
    monkeypatch.setattr(guard, "load", lambda root: guard.Guard(entry_points=("build.rs",)))
    world = World(tmp_path, monkeypatch, {"a.rs": "old\n", "Cargo.toml": "[package]\n"})
    world.reviewer.patch = TEST_PATCH
    world.reviewer.make = lambda sha, i: [
        finding(sha, repro={"source": "evidence/t.patch", "name": "widget/proves_it"})
    ]
    results, _ = world.generate([world.commits[0]])
    [merged] = results[0]["post"]
    assert "repro" not in merged and merged["repro_refused"] == f"not run: {guard.ENTRY}"
    assert world.reviewer.executed == [] and world.reviewer.prefetched == []


def test_hints_are_off_when_the_setting_says_so(world: World) -> None:
    world.settings = {"review": {"ocr": False}}
    world.generate([world.commits[0]])
    assert {tuple(c["ocr"]) for c in world.reviewer.calls} == {("disabled.txt",)}


def test_hints_are_unavailable_without_the_tool(world: World) -> None:
    world.generate([world.commits[0]])
    assert {tuple(c["ocr"]) for c in world.reviewer.calls} == {("unavailable.txt",)}


def test_hints_come_from_the_tool_when_present(world: World, monkeypatch) -> None:
    asked: list[list[str]] = []
    monkeypatch.setenv("OAKAGENT_GITHUB_TOKEN", "ghp_service_token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-model-key")

    def delegate(argv: list[str], **kwargs: Any) -> process.Completed:
        asked.append(list(argv))
        assert (kwargs["cwd"] / "a.rs").exists()
        env = kwargs["env"]
        assert "PATH" in env
        assert env["HOME"] != str(Path.home())
        assert not [name for name in env if name.startswith("OAKAGENT_")]
        assert "ANTHROPIC_API_KEY" not in env
        return process.Completed(0, f"hint {argv[2]}\n", "")

    monkeypatch.setattr(generate.shutil, "which", lambda name: "/opt/oakagent/ocr")
    monkeypatch.setattr(generate.process, "run", lambda argv, **kw: ours(delegate, argv, **kw))
    world.generate([world.commits[0]])
    assert {tuple(c["ocr"]) for c in world.reviewer.calls} == {("preview.txt", "rules.txt")}
    assert [a[2] for a in asked].count("preview") == 1
    assert not list((world.root / "home").rglob("ocr-repo"))


def test_the_samples_of_a_change_share_one_hint_run_outside_the_repository_lock(
    world: World, monkeypatch
) -> None:
    world.settings = {"review": {"samples": 3, "agent_concurrency": 3}}
    asked: list[str] = []

    def delegate(argv: list[str], **kwargs: Any) -> process.Completed:
        asked.append(argv[2])
        # Another review of the repository adds its own worktree meanwhile.
        with world.store.lock("repo-acme-widget"):
            pass
        time.sleep(0.05)
        return process.Completed(0, "hint\n", "")

    monkeypatch.setattr(generate.shutil, "which", lambda name: "/opt/oakagent/ocr")
    monkeypatch.setattr(generate.process, "run", lambda argv, **kw: ours(delegate, argv, **kw))
    world.generate([world.commits[0]])
    assert asked == ["preview", "rule"]
    assert [tuple(c["ocr"]) for c in world.reviewer.calls] == [("preview.txt", "rules.txt")] * 3


def test_hints_run_in_the_sandbox_without_network(world: World, monkeypatch) -> None:
    def delegate(argv: list[str], **kwargs: Any) -> process.Completed:
        return process.Completed(0, "hint\n", "")

    monkeypatch.setattr(generate.shutil, "which", lambda name: "/opt/oakagent/ocr")
    monkeypatch.setattr(generate.process, "run", lambda argv, **kw: ours(delegate, argv, **kw))
    world.generate([world.commits[0]])
    sessions = world.reviewer.sandbox.sessions
    assert {tuple(s["argv"][1:3]) for s in sessions} == {
        ("delegate", "preview"),
        ("delegate", "rule"),
    }
    for session in sessions:
        assert session["network"] is Network.NONE
        assert session["hidden"] == [world.root / "home"]
        assert not session["writable"]
        assert session["readonly"][1].name == "ocr-repo"
        assert session["work"] not in session["readonly"]


@pytest.mark.parametrize(("files", "excluded"), [(("z[1].rs",), ["a.rs"]), (("a.rs",), [])])
def test_a_chunk_previews_only_its_own_files(
    world: World, monkeypatch, files: tuple[str, ...], excluded: list[str]
) -> None:
    previews: list[list[str]] = []

    def delegate(argv: list[str], **kwargs: Any) -> process.Completed:
        if argv[2] == "preview":
            previews.append(argv[3:])
        return process.Completed(0, "hint\n", "")

    monkeypatch.setattr(generate.shutil, "which", lambda name: "/opt/oakagent/ocr")
    monkeypatch.setattr(generate.process, "run", lambda argv, **kw: ours(delegate, argv, **kw))
    ctx = world.context()
    started = run.start(ctx, world.snapshot, "recipe")
    head, base = world.snapshot.head, world.snapshot.base
    change = generate.Change(head, base, PATCH, files, text.digest([PATCH, files]))
    generate.samples(ctx, started, world.snapshot, world.pack(started), [change])
    flags = ["--exclude", ",".join(excluded)] if excluded else []
    assert previews == [["--from", base, "--to", head, *flags]]


def test_a_path_is_excluded_literally() -> None:
    assert generate._literal("src/x[1]*.rs") == "src/x\\[1]\\*.rs"


def test_a_tool_that_fails_leaves_a_note_not_a_failure(world: World, monkeypatch) -> None:
    def broken(argv: list[str], **kwargs: Any) -> process.Completed:
        return process.Completed(2, "", "no rules")

    monkeypatch.setattr(generate.shutil, "which", lambda name: "/opt/oakagent/ocr")
    monkeypatch.setattr(generate.process, "run", lambda argv, **kw: ours(broken, argv, **kw))
    world.generate([world.commits[0]])
    assert {tuple(c["ocr"]) for c in world.reviewer.calls} == {("unavailable.txt",)}


def test_the_commit_cache_serves_a_second_run(world: World) -> None:
    first, _ = world.generate()
    count = len(world.reviewer.calls)
    again, pack = world.generate()
    assert len(world.reviewer.calls) == count
    assert again == first
    assert len(list(pack.pool.iterdir())) == 4


def test_the_cache_layout_is_kept(world: World) -> None:
    world.generate([world.commits[0]])
    [entry] = list((world.store.root / "commit-cache").iterdir())
    assert sorted(p.name for p in entry.iterdir()) == [
        "evidence",
        "reference-audits.json",
        "result.json",
        "samples",
    ]
    assert sorted(p.name for p in (entry / "samples").iterdir()) == [
        "1-evidence",
        "1.json",
        "2-evidence",
        "2.json",
    ]


def test_a_changed_setting_is_not_served_from_the_cache(world: World) -> None:
    world.generate([world.commits[0]])
    world.settings = {"review": {"samples": 3}}
    world.generate([world.commits[0]])
    assert len(world.reviewer.calls) == 5


def test_a_retry_regenerates_only_the_sample_that_did_not_finish(world: World) -> None:
    failed: list[int] = []

    def fail(sha: str, index: int) -> None:
        if index == 2 and not failed:
            failed.append(1)
            raise errors.Stalled("process timeout")

    world.reviewer.fail = fail
    with pytest.raises(errors.Stalled):
        world.generate([world.commits[0]])
    before = len(world.reviewer.calls)
    world.generate([world.commits[0]])
    again = world.reviewer.calls[before:]
    assert [c["index"] for c in again] == [2]


def test_a_cut_run_propagates_as_expired(world: World) -> None:
    def fail(sha: str, index: int) -> None:
        raise errors.Expired("time is up")

    world.reviewer.fail = fail
    with pytest.raises(errors.Expired):
        world.generate([world.commits[0]])


def test_an_incomplete_cached_set_is_refused(world: World) -> None:
    world.generate([world.commits[0]])
    [entry] = list((world.store.root / "commit-cache").iterdir())
    result = disk.read(entry / "result.json")
    result["samples_run"] = 1
    disk.write(entry / "result.json", result)
    with pytest.raises(errors.Error, match="incomplete cached sample set"):
        world.generate([world.commits[0]])


def test_a_free_slot_takes_the_next_commits_sample_without_waiting(
    world: World, monkeypatch
) -> None:
    started: dict[tuple[str, int], float] = {}
    finished: dict[tuple[str, int], float] = {}
    first = world.commits[0]

    def cached(ctx, started_run, snapshot, pack, change, index, *rest):
        started[(change.sha, index)] = time.monotonic()
        time.sleep(0.8 if (change.sha, index) == (first, 1) else 0.1)
        finished[(change.sha, index)] = time.monotonic()
        return {"post": [], "suppressed": []}, []

    monkeypatch.setattr(generate, "cached_sample", cached)
    world.generate()
    assert started[(world.commits[1], 1)] < finished[(first, 1)]


def test_a_failed_sample_does_not_leave_the_queued_ones_running(world: World, monkeypatch) -> None:
    begun: list[tuple[str, int]] = []
    world.settings = {"review": {"agent_concurrency": 1}}

    def cached(ctx, started_run, snapshot, pack, sha, index, *rest):
        begun.append((sha, index))
        time.sleep(0.2)
        if len(begun) == 1:
            raise errors.ProviderError("provider down")
        return {"post": [], "suppressed": []}, []

    monkeypatch.setattr(generate, "cached_sample", cached)
    with pytest.raises(errors.ProviderError):
        world.generate()
    assert len(begun) <= 2


def test_a_new_version_of_the_generator_is_not_served_from_the_cache(
    world: World, monkeypatch
) -> None:
    world.generate([world.commits[0]])
    monkeypatch.setattr(generate, "VERSION", generate.VERSION + 1)
    world.generate([world.commits[0]])
    assert len(world.reviewer.calls) == 4


def test_new_language_guidance_is_not_served_from_the_cache(world: World, monkeypatch) -> None:
    world.generate([world.commits[0]])
    original = prompts.language
    monkeypatch.setattr(prompts, "language", lambda name: original(name) + "\nMore guidance.\n")
    world.generate([world.commits[0]])
    assert len(world.reviewer.calls) == 4


def test_the_results_of_every_commit_combine_in_order(world: World) -> None:
    ordinal = dict(zip(world.commits, ("first", "second"), strict=True))
    world.reviewer.make = lambda sha, i: [finding(sha, f"claim of the {ordinal[sha]} commit")]
    results, _ = world.generate()
    results[0]["suppressed"].append({"finding": "x", "reason": "y"})
    both = generate.combined(results)
    assert [f["source_commit"] for f in both["post"]] == world.commits
    assert both["suppressed"] == [{"finding": "x", "reason": "y"}]


def test_a_claim_two_chunks_of_one_head_share_is_posted_once(world: World) -> None:
    other = PATCH.replace("change 2", "change 3")
    ctx = world.context()
    started = run.start(ctx, world.snapshot, "recipe")
    head, base = world.snapshot.head, world.snapshot.base
    changes = [generate.Change(head, base, p, ("a.rs",), text.digest(p)) for p in (PATCH, other)]
    both = generate.combined(
        generate.samples(ctx, started, world.snapshot, world.pack(started), changes)
    )
    assert len(both["post"]) == 1


def test_a_commit_keeps_its_cache_key(world: World) -> None:
    ctx = world.context()
    started = run.start(ctx, world.snapshot, "recipe")
    pack = world.pack(started)
    change = generate.newest(ctx.config, pack)[-1]
    instructions = {"AGENTS.md": text.digest("rules\n")}
    code = generate.touched(pack, change)
    assert list(code) == list(change.files) and all(after for _, after in code.values())
    assert generate._key(ctx, started, pack, change) == text.digest(
        ["acme/widget", code, generate.recipe(ctx.config), instructions, []]
    )


def test_a_coverage_change_never_reads_the_head_commit_cache(world: World) -> None:
    world.generate()
    calls = len(world.reviewer.calls)
    world.cover(PATCH)
    assert len(world.reviewer.calls) == calls + 2
    assert world.reviewer.calls[-1]["inputs"].parent.name.startswith("coverage-")
    assert world.reviewer.calls[-1]["meta"]["commit_sha"] == world.snapshot.head


def test_a_retried_chunk_reuses_its_samples(world: World) -> None:
    world.cover(PATCH)
    calls = len(world.reviewer.calls)
    world.cover(PATCH)
    assert len(world.reviewer.calls) == calls


def test_a_chunk_sample_reads_only_its_patch(world: World) -> None:
    world.cover(PATCH)
    assert (world.reviewer.calls[-1]["inputs"] / "diff.patch").read_text() == PATCH


def test_chunks_of_one_head_keep_their_own_results_and_audits(world: World) -> None:
    other = PATCH.replace("change 2", "change 3")
    ctx = world.context()
    started = run.start(ctx, world.snapshot, "recipe")
    pack = world.pack(started)
    head, base = world.snapshot.head, world.snapshot.base
    changes = [generate.Change(head, base, p, ("a.rs",), text.digest(p)) for p in (PATCH, other)]
    world.reviewer.make = lambda sha, i: []
    first = generate.samples(ctx, started, world.snapshot, pack, changes)
    assert len(first) == 2 and len(world.reviewer.calls) == 4
    again = run.start(ctx, world.snapshot, "recipe")
    generate.samples(ctx, again, world.snapshot, world.pack(again), changes)
    assert len(world.reviewer.calls) == 4
    assert sorted(p.name for p in again.root.glob("cached-reference-audits-*.json")) == sorted(
        f"cached-reference-audits-{c.name.removeprefix('commit-')}.json" for c in changes
    )


def test_each_language_in_the_tree_gets_its_notes(tmp_path: Path) -> None:
    assert generate.languages(tmp_path) == ()
    for name, content in {
        "Cargo.toml": "",
        "go.mod": "module x\n",
        "pyproject.toml": "[project]\n",
        "package.json": "{}",
        "flake.nix": "{}",
    }.items():
        (tmp_path / name).write_text(content)
    assert generate.languages(tmp_path) == ("rust", "go", "python", "javascript", "nix")
    assert "fixed-output derivation" in prompts.language("nix")
    assert set(generate.languages(tmp_path)) <= set(prompts.languages())


def test_a_configured_command_is_named_to_the_sample(world: World) -> None:
    world.settings = {
        "runners": {"repos": {"acme/widget": {"test": "make one T={test}", "ran": "{test}"}}}
    }
    world.generate([world.commits[0]])
    meta = world.reviewer.calls[0]["meta"]
    assert (meta["test_runner"], meta["test_command"]) == (
        "the configured command",
        "make one T={test}",
    )


@pytest.mark.parametrize("artifact", ["evidence/link.txt", "inner/proof.txt", "hard.txt"])
def test_evidence_is_read_through_no_link(tmp_path: Path, artifact: str) -> None:
    work, pool, outside = tmp_path / "work", tmp_path / "pool", tmp_path / "outside"
    for folder in (work / "evidence", pool, outside):
        folder.mkdir(parents=True)
    (outside / "proof.txt").write_text("a host secret")
    (work / "evidence/link.txt").symlink_to(work / "evidence/real.txt")
    (work / "evidence/real.txt").write_text("proof")
    (work / "inner").symlink_to(outside)
    os.link(work / "evidence/real.txt", work / "hard.txt")
    result = {"post": [{"evidence": {"artifact": artifact}}]}
    with pytest.raises(errors.ContractError, match="evidence artifact"):
        generate.capture(result, work, pool)
    assert list(pool.iterdir()) == []


def test_evidence_of_a_plain_file_lands_in_the_pool(tmp_path: Path) -> None:
    work, pool = tmp_path / "work", tmp_path / "pool"
    (work / "evidence").mkdir(parents=True)
    pool.mkdir()
    (work / "evidence/proof.txt").write_text("proof")
    result = {"post": [{"evidence": {"artifact": "evidence/proof.txt"}}]}
    for artifact in ("/etc/hosts", "../work/evidence/proof.txt", "evidence/absent.txt"):
        with pytest.raises(errors.ContractError):
            generate.capture({"post": [{"evidence": {"artifact": artifact}}]}, work, pool)
    [item] = generate.capture(result, work, pool)["post"]
    assert (pool / Path(item["evidence"]["artifact"]).name).read_text() == "proof"


def test_evidence_past_the_limit_is_refused_unread(tmp_path: Path) -> None:
    work, pool = tmp_path / "work", tmp_path / "pool"
    (work / "evidence").mkdir(parents=True)
    pool.mkdir()
    (work / "evidence/dump.txt").write_bytes(b"x" * (disk.EVIDENCE_LIMIT + 1))
    result = {"post": [{"evidence": {"artifact": "evidence/dump.txt"}}]}
    with pytest.raises(errors.ContractError, match="over"):
        generate.capture(result, work, pool)
    assert list(pool.iterdir()) == []

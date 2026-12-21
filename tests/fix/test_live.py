import contextlib
import datetime as dt
import re
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from oakagent import config
from oakagent.basis import clock, disk, errors, github, identity, store
from oakagent.checks import sweep
from oakagent.config import Mode
from oakagent.fix import detect, draft, live, report, trigger
from oakagent.fix import run as run_module
from world import git

BOT = "reviewer-bot"
REPO = "acme/widget"
SETTINGS: dict[str, Any] = {
    "identity": {"login": BOT},
    "github": {"owner": "acme", "trusted_authors": ["maintainer"]},
    "models": {"review": "test/model-a", "verify": "test/model-b"},
}
CHANGE = (
    "diff --git a/src/parse.py b/src/parse.py\n--- a/src/parse.py\n+++ b/src/parse.py\n"
    "@@ -1,2 +1,3 @@\n def parse(text):\n+    if not text: raise ValueError\n     return text\n"
)
CRITERIA = [{"id": "C1", "says": "parse rejects an empty input"}]
BRANCH = "add-notes"


class Crash(BaseException):
    """The process dying between two steps."""


class Hub:
    """GitHub as the live steps see it: issues, pull requests, comments, forks and what was
    posted, with a write that can land and lose its answer, fail before landing, or crash."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.issues: dict[int, dict[str, Any]] = {}
        self.pulls: dict[int, dict[str, Any]] = {}
        self.inline: dict[int, dict[str, Any]] = {}
        self.listed: dict[str, list[dict[str, Any]]] = {}
        self.opened: list[dict[str, Any]] = []
        self.posts: list[tuple[str, Any]] = []
        self.lose: dict[str, bool] = {}
        self.crash = ""
        self.recorded: list[tuple[str, str, Any, str]] = []

    def record(self, method: str, path: str, data: Any, outcome: str) -> None:
        self.recorded.append((method, path, data, outcome))

    def get(self, path: str) -> Any:
        tail = path.removeprefix("/repos/")
        if path == "/user":
            return {"login": BOT}
        if found := re.fullmatch(r"acme/widget/(issues|pulls|pulls/comments)/(\d+)", tail):
            held = {"issues": self.issues, "pulls": self.pulls, "pulls/comments": self.inline}
            return held[found[1]][int(found[2])]
        if tail == f"{BOT}/widget" and (self.root / "remote" / BOT / "widget").exists():
            return {"full_name": tail}
        raise github.APIError("not found", status=404)

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        if "/pulls?" in path:
            head = urllib.parse.unquote(path.partition("head=")[2])
            return [p for p in self.opened if p["head"] == head]
        return list(self.listed.get(path, []))

    def post(self, path: str, data: Any) -> Any:
        self.posts.append((path, data))
        if self.crash and path.endswith(self.crash):
            raise Crash
        lost = next((s for s in self.lose if path.endswith(s)), None)
        if lost is not None and not self.lose.pop(lost):
            raise github.APIError("lost", delivery=github.Delivery.UNKNOWN)
        made = self.land(path, data)
        if lost is not None:
            raise github.APIError("lost", delivery=github.Delivery.UNKNOWN)
        return made

    def land(self, path: str, data: Any) -> dict[str, Any]:
        if path.endswith("/forks"):
            fork = self.root / "remote" / BOT / "widget"
            if not fork.exists():
                git(self.root, "clone", "-q", "--bare", str(self.root / "remote" / REPO), str(fork))
            return {"full_name": f"{BOT}/widget", "owner": {"login": BOT}}
        if path.endswith("/pulls"):
            made = {"number": 100 + len(self.opened), "html_url": "u", **data}
            self.opened.append(made)
            return made
        listing = re.sub(r"/comments/\d+/replies$", "/comments", path)
        made = {"id": len(self.posts), "body": data["body"], "user": {"login": BOT}}
        made["html_url"] = f"https://github.com/{REPO}#comment-{made['id']}"
        if replied := re.search(r"/comments/(\d+)/replies$", path):
            made["in_reply_to_id"] = int(replied[1])
        self.listed.setdefault(listing, []).append(made)
        return made

    def within(self, deadline: Any) -> "Hub":
        return self

    def sent(self, suffix: str) -> list[Any]:
        return [data for path, data in self.posts if path.endswith(suffix)]


def upstream(root: Path) -> str:
    """acme/widget with one commit on main, served from a local remote; returns its sha."""
    work = root / "work"
    (work / "src").mkdir(parents=True)
    git(work, "init", "-q", "-b", "main")
    (work / "src" / "parse.py").write_text("def parse(text):\n    return text\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "Add parse")
    git(work, "clone", "-q", "--bare", str(work), str(root / "remote" / REPO))
    return git(work, "rev-parse", "HEAD")


def opened_pr(root: Path) -> str:
    """The bot's own pull request #1: one commit on main, on a branch of its fork."""
    work = root / "work"
    git(work, "checkout", "-qb", "fix")
    (work / "notes.txt").write_text("notes\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "Add notes\n\nAsked for in #3.")
    head = git(work, "rev-parse", "HEAD")
    git(root / "remote" / REPO, "fetch", "-q", str(work), f"+{head}:refs/pull/1/head")
    fork = root / "remote" / BOT / "widget"
    git(work, "clone", "-q", "--bare", str(work), str(fork))
    git(fork, "update-ref", f"refs/heads/{BRANCH}", head)
    return head


def context(root: Path, hub: Hub, monkeypatch: pytest.MonkeyPatch, run: str = "live") -> Any:
    monkeypatch.setattr(github, "web", lambda api: str(root / "remote"))
    monkeypatch.setattr(live, "FORK_PAUSE", 0)
    return SimpleNamespace(
        home=root,
        config=config.parse({**SETTINGS, "fix": {"run": run}}),
        store=store.Disk(root / "state"),
        github=hub,
        identity=identity.Token(BOT, "secret"),
        deadline=clock.Deadline(600),
        mode=Mode.LIVE,
    )


def folder(root: Path, **files: Any) -> Path:
    place = root / "runs" / "fix" / "0193abcd0000feed"
    place.mkdir(parents=True)
    disk.put(place / "best.patch", CHANGE)
    disk.write(place / "criteria.json", {"criteria": CRITERIA})
    for name, value in files.items():
        disk.write(place / f"{name}.json", value)
    return place


def outcome(place: Path, head: str, decision: str = run_module.WOULD_OPEN, **more: Any) -> dict:
    return {"run": str(place), "repo": REPO, "head": head, "decision": decision, **more}


def planned(ctx: Any, case: run_module.Case, found: dict[str, Any]) -> str:
    name = trigger.key(case)
    entry = {"decision": found["decision"], "run": found["run"]}
    entry["live"] = live.plan(ctx, case, found)
    sweep.record(ctx.store.document(trigger.DOCUMENT), name, entry)
    return name


def opened(ctx: Any, number: int) -> None:
    """Records pull request `number` as one a fix opened."""
    entry = {"live": {"state": live.DONE, "repo": REPO, "pr": {"number": number}}}
    sweep.record(ctx.store.document(trigger.DOCUMENT), f"{REPO}#3:1", entry)


def step(ctx: Any, name: str) -> dict[str, Any]:
    return ctx.store.document(trigger.DOCUMENT).read({})[name]["live"]


def asking(number: int, source: str = "comment", root: str = "") -> run_module.Case:
    body = "@reviewer-bot fix reject an empty input"
    return run_module.Case(REPO, number, "maintainer", body, {}, source, "55", "", root)


def issue_with_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **more: Any
) -> tuple[Any, Hub, str]:
    head = upstream(tmp_path)
    hub = Hub(tmp_path)
    hub.issues[7] = {"number": 7, "title": "Reject empty input"}
    ctx = context(tmp_path, hub, monkeypatch)
    said = {"title": "Reject empty input", "why": "Empty input reached the parser.", "closes": True}
    pull = draft.request(REPO, 7, BOT, "main", said, "reject-empty")
    place = folder(tmp_path, draft=pull)
    return ctx, hub, planned(ctx, asking(7), outcome(place, head, **more))


def test_an_issue_gets_a_draft_from_the_bots_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub, name = issue_with_fix(tmp_path, monkeypatch)
    assert step(ctx, name)["action"] == live.OPEN
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    branch = "reject-empty"
    fork = tmp_path / "remote" / BOT / "widget"
    pushed = git(fork, "rev-parse", f"refs/heads/{branch}")
    assert "raise ValueError" in git(fork, "show", f"{pushed}:src/parse.py")
    assert git(fork, "log", "-1", "--format=%an %s", pushed) == f"{BOT} Reject empty input"
    assert git(fork, "log", "-1", "--format=%b", pushed) == "Empty input reached the parser."
    [pull] = hub.sent("/acme/widget/pulls")
    assert pull["head"] == f"{BOT}:{branch}" and pull["base"] == "main"
    assert (
        pull["draft"]
        and pull["maintainer_can_modify"]
        and pull["body"].startswith("Empty input reached the parser.\n\nCloses #7\n\n")
    )
    [said] = hub.sent("/issues/7/comments")
    # A run from before asks has no answers to give.
    assert said["body"].startswith("Opened #100 as a draft for this.\n\n<sub>")
    assert step(ctx, name)["state"] == live.DONE
    ref = f"/repos/{BOT}/widget/git/refs/heads/{branch}"
    assert hub.recorded == [("PUSH", ref, {"before": None, "after": pushed}, "sent")]
    assert step(ctx, name)["reply"]["url"] == f"https://github.com/{REPO}#comment-3"
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    assert len(hub.posts) == 3


def test_the_draft_reply_answers_the_questions_and_asks_at_most_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asks = [
        {"id": "A1", "kind": "change", "quote": "reject an empty input"},
        {"id": "A2", "kind": "question", "quote": "why did no\n check catch it?"},
        {"id": "A3", "kind": "gap", "quote": None},
    ]
    answers = [
        {
            "ask": "A2",
            "says": "Only clippy denies warnings.",
            "evidence": [{"evidence": "ci.yml:3", "quote": "cargo clippy -- -D warnings"}],
        },
        {
            "ask": "A3",
            "says": "Coverage builds without the flag.",
            "evidence": [{"argv": ["cargo", "llvm-cov"], "quote": "warning: unused import"}],
        },
    ]
    left = "Should coverage deny warnings too?"
    ctx, hub, name = issue_with_fix(
        tmp_path, monkeypatch, asks=asks, answers=answers, open_question=left
    )
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    [said] = hub.sent("/issues/7/comments")
    assert said["body"].startswith(
        "Opened #100 as a draft for this.\n\n"
        "> why did no check catch it?\nOnly clippy denies warnings.\n"
        "- `ci.yml:3`: `cargo clippy -- -D warnings`\n\n"
        "Coverage builds without the flag.\n- `$ cargo llvm-cov`: `warning: unused import`\n\n"
        "Should coverage deny warnings too?\n\n"
    )
    [pull] = hub.sent("/acme/widget/pulls")
    assert "clippy" not in pull["body"]


def test_the_reply_shows_the_guard_failing_alone_and_passing_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    verify = {"kind": "command", "argv": ["cargo", "clippy", "--", "-D", "warnings"]}
    listed = [*CRITERIA, {"id": "C2", "says": "clippy denies warnings", "verify": verify}]
    proof = {"criterion": "C2", "whole": True, "alone": False, "failing": "error: unused\nfailed"}
    ctx, hub, name = issue_with_fix(tmp_path, monkeypatch, criteria=listed, guard=proof)
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    [said] = hub.sent("/issues/7/comments")
    assert said["body"].startswith(
        "Opened #100 as a draft for this.\n\n"
        "`$ cargo clippy -- -D warnings` fails without the rest of the change and passes with it:"
        "\n\n```text\nerror: unused\nfailed\n```\n\n"
    )


@pytest.mark.parametrize(
    "proof",
    [
        {"criterion": "C2", "whole": True, "alone": True},
        {"criterion": "C2", "whole": True, "alone": None},
        {"criterion": "C2", "whole": False, "alone": False},
    ],
)
def test_an_unproven_guard_shows_no_proof(proof: dict[str, Any]) -> None:
    verify = {"kind": "command", "argv": ["ci"]}
    listed = [{"id": "C2", "says": "ci is strict", "verify": verify}]
    assert live.answered({"criteria": listed, "guard": proof}) == ""


def test_a_crash_between_push_and_pull_request_opens_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub, name = issue_with_fix(tmp_path, monkeypatch)
    document = ctx.store.document(trigger.DOCUMENT)
    hub.crash = "/acme/widget/pulls"
    with pytest.raises(Crash):
        live.act(ctx, document, name)
    # As if it died right after the push, before writing down that it pushed or tried to open.
    with document.mutate({}) as record:
        record[name]["live"].pop("pushed")
        record[name]["live"].pop("opening")
    hub.crash = ""
    live.act(ctx, document, name)
    assert len(hub.opened) == 1 and len(hub.sent("/issues/7/comments")) == 1
    assert step(ctx, name)["state"] == live.DONE


def test_a_pull_request_whose_answer_was_lost_is_found_not_opened_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub, name = issue_with_fix(tmp_path, monkeypatch)
    document = ctx.store.document(trigger.DOCUMENT)
    hub.lose["/acme/widget/pulls"] = True
    with pytest.raises(github.APIError):
        live.act(ctx, document, name)
    live.act(ctx, document, name)
    assert len(hub.sent("/acme/widget/pulls")) == 1 and len(hub.opened) == 1
    assert step(ctx, name)["pr"]["number"] == 100 and step(ctx, name)["state"] == live.DONE


WORKFLOW = (
    "refusing to allow a Personal Access Token to create or update workflow"
    " `.github/workflows/x.yml` without `workflow` scope"
)


def refusing(root: Path, said: str) -> Path:
    """Makes the bot's fork turn every push away with `said`; returns the file each try is
    written to."""
    fork = root / "remote" / BOT / "widget"
    git(root, "clone", "-q", "--bare", str(root / "remote" / REPO), str(fork))
    tries = root / "tries"
    hook = fork / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\necho try >> '{tries}'\necho '{said}' >&2\nexit 1\n")
    hook.chmod(0o755)
    return tries


def test_a_push_denied_for_the_workflow_scope_sends_the_patch_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub, name = issue_with_fix(tmp_path, monkeypatch)
    document = ctx.store.document(trigger.DOCUMENT)
    tries = refusing(tmp_path, WORKFLOW)
    hub.lose["/issues/7/comments"] = False
    with pytest.raises(github.APIError):
        live.act(ctx, document, name)
    with document.mutate({}) as record:
        record[name]["live"]["reply"] |= {
            "tried": "2020-01-01T00:00:00+00:00",
            "misses": ["2020-01-01T00:05:00+00:00"],
        }
    live.act(ctx, document, name)
    live.act(ctx, document, name)
    assert tries.read_text() == "try\n" and not hub.sent("/acme/widget/pulls")
    first, said = hub.sent("/issues/7/comments")
    assert first == said
    assert said["body"].startswith(
        "This change could not be pushed: it changes a workflow file and the bot's token lacks"
        " the `workflow` scope.\n\n<details><summary>Patch</summary>\n\n"
        f"```diff\n{CHANGE}```\n\n</details>\n\n"
        "Save it as `fix.patch` and apply it with `git apply fix.patch`.\n\n<sub>"
    )
    done = step(ctx, name)
    assert done["state"] == live.DELIVERED and "workflow" in done["denied"]
    assert done["reply"]["url"] == f"https://github.com/{REPO}#comment-3"


LEAKED = "ghp_" + "a" * 36
OWN = "a-token-of-no-known-form"


@pytest.mark.parametrize("secret", [LEAKED, OWN])
@pytest.mark.parametrize("where", ["patch", "message"])
def test_a_change_that_adds_a_credential_is_never_pushed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secret: str, where: str
) -> None:
    ctx, hub, head, place = own_pr(tmp_path, monkeypatch)
    ctx.identity = identity.Token(BOT, OWN)
    patch = CHANGE.replace("raise ValueError", f"raise ValueError('{secret}')")
    held = {"patch": CHANGE, "message": "Reject empty input"}
    held |= {"patch": patch} if where == "patch" else {"message": f"Reject {secret}"}
    disk.write(place / run_module.COMMITS, [held])
    name = planned(ctx, asking(1), outcome(place, head))
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    done = step(ctx, name)
    assert (done["state"], done["reason"]) == (live.REFUSED, "the change adds a credential")
    assert git(tmp_path / "remote" / BOT / "widget", "rev-parse", f"refs/heads/{BRANCH}") == head
    assert hub.posts == []


def test_a_change_that_removes_a_credential_is_pushed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _, _, place = own_pr(tmp_path, monkeypatch)
    work = tmp_path / "work"
    (work / "key.txt").write_text(f"{LEAKED}\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "Add a key")
    head = git(work, "rev-parse", "HEAD")
    git(tmp_path / "remote" / REPO, "fetch", "-q", str(work), f"+{head}:refs/pull/1/head")
    fork = tmp_path / "remote" / BOT / "widget"
    git(fork, "fetch", "-q", str(work), head)
    git(fork, "update-ref", f"refs/heads/{BRANCH}", head)
    removal = (
        "diff --git a/key.txt b/key.txt\n--- a/key.txt\n+++ b/key.txt\n"
        f"@@ -1 +1 @@\n-{LEAKED}\n+see the vault\n"
    )
    disk.write(place / run_module.COMMITS, [{"patch": removal, "message": "Drop the key"}])
    name = planned(ctx, asking(1), outcome(place, head))
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    assert step(ctx, name)["state"] == live.DONE
    assert git(fork, "show", f"refs/heads/{BRANCH}:key.txt") == "see the vault"


def test_a_denied_patch_is_fenced_past_its_backticks_and_cut_at_a_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    place = folder(tmp_path)
    ticks = "+``````\n"
    disk.put(place / "best.patch", CHANGE + ticks)
    step = {"run": str(place), "denied": "no"}
    said = live.delivered(step)
    assert "\n```````diff\n" in said and said.count("```````") == 2
    monkeypatch.setattr(live, "PATCH_CHARS", len(CHANGE))
    cut = live.delivered(step)
    assert ticks not in cut and f"{CHANGE}```\n" in cut
    assert cut.endswith("The patch is cut after 7 of its 8 lines to fit in a reply.")


def test_a_push_that_fails_otherwise_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub, name = issue_with_fix(tmp_path, monkeypatch)
    document = ctx.store.document(trigger.DOCUMENT)
    tries = failing(tmp_path)
    for _ in range(2):
        with pytest.raises(errors.Error):
            live.act(ctx, document, name)
    assert len(hub.recorded) == 2 and not hub.sent("/issues/7/comments")
    assert all(outcome.startswith("failed: ") for *_, outcome in hub.recorded)
    assert step(ctx, name)["state"] == live.PLANNED and "denied" not in step(ctx, name)
    tries.unlink()
    live.act(ctx, document, name)
    assert step(ctx, name)["state"] == live.DONE


def failing(root: Path) -> Path:
    """Makes every push to the bot's fork fail while the returned lock stands."""
    fork = root / "remote" / BOT / "widget"
    git(root, "clone", "-q", "--bare", str(root / "remote" / REPO), str(fork))
    lock = fork / "refs" / "heads" / "reject-empty.lock"
    lock.write_text("")
    return lock


@pytest.mark.parametrize(
    ("said", "why"),
    [
        ("error: GH006: Protected branch update failed", "its branch is protected"),
        ("error: GH013: Repository rule violations found", "a repository rule refuses it"),
        ("no", "GitHub refused the push"),
    ],
)
def test_a_push_refused_for_good_sends_the_patch_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, said: str, why: str
) -> None:
    ctx, hub, name = issue_with_fix(tmp_path, monkeypatch)
    tries = refusing(tmp_path, said)
    for _ in range(2):
        live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    [reply] = hub.sent("/issues/7/comments")
    assert reply["body"].startswith(f"This change could not be pushed: {why}.\n\n<details>")
    assert tries.read_text() == "try\n" and step(ctx, name)["state"] == live.DELIVERED


def test_a_change_github_found_a_secret_in_is_not_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub, name = issue_with_fix(tmp_path, monkeypatch)
    ctx.identity = identity.Token(BOT, OWN)
    refusing(tmp_path, "error: GH013: Repository rule violations. Push cannot contain secrets")
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    [reply] = hub.sent("/issues/7/comments")
    assert reply["body"].startswith(
        "This change could not be pushed: GitHub found a secret in it. So it is not shown here."
    )
    assert "raise ValueError" not in reply["body"]


def test_a_step_that_keeps_failing_waits_longer_and_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub, name = issue_with_fix(tmp_path, monkeypatch)
    failing(tmp_path)
    ahead = 0
    for tries in range(1, live.TRIES + 1):
        trigger.pending(SimpleNamespace(ctx=ctx))
        trigger.pending(SimpleNamespace(ctx=ctx))
        assert len(hub.recorded) == tries
        ahead += 25
        moved(monkeypatch, hours=ahead)
    trigger.pending(SimpleNamespace(ctx=ctx))
    [reply] = hub.sent("/issues/7/comments")
    assert reply["body"].startswith("This change could not be pushed: the push failed 8 times.")
    assert len(hub.recorded) == live.TRIES and step(ctx, name)["state"] == live.DELIVERED


def test_a_push_that_lands_at_last_leaves_the_pull_request_every_try(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub, name = issue_with_fix(tmp_path, monkeypatch)
    lock, document = failing(tmp_path), ctx.store.document(trigger.DOCUMENT)
    for _ in range(live.TRIES - 1):
        with pytest.raises(errors.Error):
            live.act(ctx, document, name)
    lock.unlink()
    hub.lose["/acme/widget/pulls"] = True
    with pytest.raises(github.APIError):
        live.act(ctx, document, name)
    assert "denied" not in step(ctx, name) and step(ctx, name)["failing"]["failures"] == 1
    live.act(ctx, document, name)
    assert step(ctx, name)["pr"] and step(ctx, name)["state"] == live.DONE


def test_a_reply_that_keeps_failing_is_given_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Hub(tmp_path)
    hub.issues[7] = {"number": 7}
    ctx = context(tmp_path, hub, monkeypatch)
    found = outcome(folder(tmp_path), "abc", run_module.QUESTION, question="which parser?")
    name = planned(ctx, asking(7), found)

    def unlisted(path: str, field: str | None = None) -> list[Any]:
        raise github.APIError("GitHub GET failed: TimeoutError")

    hub.lose["/issues/7/comments"] = False
    monkeypatch.setattr(hub, "pages", unlisted)
    for _ in range(live.TRIES):
        with pytest.raises(github.APIError):
            live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    done = step(ctx, name)
    assert done["state"] == live.ABANDONED and done["reason"].startswith("failed 8 times: ")


def test_a_reply_not_found_waits_before_it_is_sent_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Hub(tmp_path)
    hub.issues[7] = {"number": 7}
    ctx = context(tmp_path, hub, monkeypatch)
    document = ctx.store.document(trigger.DOCUMENT)
    found = outcome(folder(tmp_path), "abc", run_module.QUESTION, question="which parser?")
    name = planned(ctx, asking(7), found)
    hub.lose["/issues/7/comments"] = False
    with pytest.raises(github.APIError):
        live.act(ctx, document, name)
    live.act(ctx, document, name)
    live.act(ctx, document, name)
    assert len(hub.sent("/issues/7/comments")) == 1 and step(ctx, name)["state"] == live.PLANNED
    with document.mutate({}) as record:
        record[name]["live"]["reply"] |= {
            "tried": "2020-01-01T00:00:00+00:00",
            "misses": ["2020-01-01T00:05:00+00:00"],
        }
    live.act(ctx, document, name)
    [*_, sent] = hub.sent("/issues/7/comments")
    assert sent["body"].startswith("A question before changing anything: which parser?")
    assert step(ctx, name)["state"] == live.DONE
    assert len(hub.listed["/repos/acme/widget/issues/7/comments"]) == 1


def test_a_reply_that_landed_is_not_sent_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Hub(tmp_path)
    hub.issues[7] = {"number": 7}
    ctx = context(tmp_path, hub, monkeypatch)
    document = ctx.store.document(trigger.DOCUMENT)
    done = [{"evidence": "src/parse.py:1", "quote": "def parse(text):"}]
    found = outcome(
        folder(tmp_path), "abc", run_module.NOTHING, reason="the tree already does it", done=done
    )
    name = planned(ctx, asking(7), found)
    hub.lose["/issues/7/comments"] = True
    with pytest.raises(github.APIError):
        live.act(ctx, document, name)
    live.act(ctx, document, name)
    [sent] = hub.sent("/issues/7/comments")
    assert sent["body"].startswith(
        "Nothing to change: the tree already does it.\n- `src/parse.py:1`: `def parse(text):`"
    )
    assert step(ctx, name)["state"] == live.DONE
    # The reply found again keeps its link, as one whose answer came back does.
    assert step(ctx, name)["reply"]["url"] == f"https://github.com/{REPO}#comment-1"


def own_pr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Hub, str, Path]:
    """The bot's own pull request #1 with a ready fix asked for in its thread; returns the head
    the fix ran on and its run folder."""
    upstream(tmp_path)
    head = opened_pr(tmp_path)
    hub = Hub(tmp_path)
    hub.issues[1] = {"number": 1, "pull_request": {}}
    owned = {"full_name": f"{BOT}/widget", "owner": {"login": BOT}}
    hub.pulls[1] = {"user": {"login": BOT}, "head": {"sha": head, "ref": BRANCH, "repo": owned}}
    ctx = context(tmp_path, hub, monkeypatch)
    opened(ctx, 1)
    place = folder(tmp_path)
    disk.write(place / live.DESCRIBED, {"title": "Reject empty input", "why": "w", "closes": True})
    return ctx, hub, head, place


def test_a_commit_of_its_own_goes_on_top_of_the_bots_pull_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub, head, place = own_pr(tmp_path, monkeypatch)
    message = "Reject empty input\n\nEmpty input reached the parser."
    disk.write(place / run_module.COMMITS, [{"patch": CHANGE, "message": message}])
    name = planned(ctx, asking(1), outcome(place, head))
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    fork = tmp_path / "remote" / BOT / "widget"
    now = git(fork, "rev-parse", f"refs/heads/{BRANCH}")
    assert git(fork, "rev-parse", f"{now}^") == head
    assert git(fork, "log", "-1", "--format=%B", now) == message
    assert "raise ValueError" in git(fork, "show", f"{now}:src/parse.py")
    [said] = hub.sent("/issues/1/comments")
    assert said["body"].splitlines()[0] == f"Done in `{now[:7]}`: reject empty input."


def test_a_new_message_rewrites_the_last_commit_and_keeps_its_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub, head, place = own_pr(tmp_path, monkeypatch)
    disk.put(place / "best.patch", "")
    message = "Reject empty input\n\nThe parser and its notes both change."
    disk.write(place / run_module.MESSAGE, {"message": message})
    name = planned(ctx, asking(1), outcome(place, head))
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    fork = tmp_path / "remote" / BOT / "widget"
    now = git(fork, "rev-parse", f"refs/heads/{BRANCH}")
    assert now != head and git(fork, "log", "-1", "--format=%B", now) == message
    assert git(fork, "rev-parse", f"{now}^{{tree}}") == git(fork, "rev-parse", f"{head}^{{tree}}")
    assert git(fork, "rev-parse", f"{now}^") == git(fork, "rev-parse", f"{head}^")
    [said] = hub.sent("/issues/1/comments")
    assert said["body"].splitlines()[0] == f"Done in `{now[:7]}`: reject empty input."


def test_a_fix_and_its_rule_go_on_top_in_that_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub, head, place = own_pr(tmp_path, monkeypatch)
    rule = "--- a/notes.txt\n+++ b/notes.txt\n@@ -1 +1 @@\n-notes\n+strict notes\n"
    commits = [
        {"patch": CHANGE, "message": "Reject empty input\n\nw", "title": "Reject empty input"},
        {"patch": rule, "message": "Make notes strict\n\nw", "title": "Make notes strict"},
    ]
    disk.write(place / run_module.COMMITS, commits)
    name = planned(ctx, asking(1), outcome(place, head))
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    fork = tmp_path / "remote" / BOT / "widget"
    last = git(fork, "rev-parse", f"refs/heads/{BRANCH}")
    first = git(fork, "rev-parse", f"{last}^")
    assert git(fork, "rev-parse", f"{first}^") == head
    assert git(fork, "show", f"{first}:notes.txt") == "notes"
    assert "raise ValueError" in git(fork, "show", f"{first}:src/parse.py")
    assert git(fork, "show", f"{last}:notes.txt") == "strict notes"
    [said] = hub.sent("/issues/1/comments")
    assert said["body"].splitlines()[0] == (
        f"Done in `{first[:7]}`: reject empty input, then `{last[:7]}`: make notes strict."
    )


def test_an_amend_planned_for_a_pull_request_no_fix_opened_pushes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream(tmp_path)
    head = opened_pr(tmp_path)
    hub = Hub(tmp_path)
    hub.issues[1] = {"number": 1, "pull_request": {}}
    hub.pulls[1] = {
        "user": {"login": BOT},
        "head": {
            "sha": head,
            "ref": BRANCH,
            "repo": {"full_name": f"{BOT}/widget", "owner": {"login": BOT}},
        },
    }
    ctx = context(tmp_path, hub, monkeypatch)
    place = folder(tmp_path)
    disk.write(place / live.DESCRIBED, {"title": "Reject empty input", "why": "w", "closes": True})
    name = planned(ctx, asking(1), outcome(place, head))
    document = ctx.store.document(trigger.DOCUMENT)
    fork = tmp_path / "remote" / BOT / "widget"
    before = git(fork, "for-each-ref")
    with document.mutate({}) as latest:
        latest[name]["live"] |= {"action": live.AMEND, "fork": f"{BOT}/widget", "branch": BRANCH}
    live.act(ctx, document, name)
    assert git(fork, "for-each-ref") == before
    assert step(ctx, name)["state"] == live.REFUSED


def test_the_bots_own_pull_request_is_amended_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = upstream(tmp_path)
    head = opened_pr(tmp_path)
    hub = Hub(tmp_path)
    hub.issues[1] = {"number": 1, "pull_request": {}}
    hub.pulls[1] = {
        "user": {"login": BOT},
        "head": {
            "sha": head,
            "ref": BRANCH,
            "repo": {"full_name": f"{BOT}/widget", "owner": {"login": BOT}},
        },
    }
    hub.inline[9] = {"id": 9, "path": "src/parse.py", "line": 2, "side": "RIGHT"}
    ctx = context(tmp_path, hub, monkeypatch)
    opened(ctx, 1)
    place = folder(tmp_path)
    disk.write(place / live.DESCRIBED, {"title": "Reject empty input", "why": "w", "closes": True})
    name = planned(ctx, asking(1, "inline", "9"), outcome(place, head))
    assert step(ctx, name)["action"] == live.AMEND
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    fork = tmp_path / "remote" / BOT / "widget"
    now = git(fork, "rev-parse", f"refs/heads/{BRANCH}")
    assert git(fork, "rev-parse", f"{now}^") == base
    assert git(fork, "log", "-1", "--format=%B", now) == "Add notes\n\nAsked for in #3."
    assert "raise ValueError" in git(fork, "show", f"{now}:src/parse.py")
    assert git(fork, "show", f"{now}:notes.txt") == "notes"
    [said] = hub.sent("/pulls/1/comments/9/replies")
    # One line for the reviewer: what changed, and in which commit.
    assert said["body"].splitlines()[0] == f"Done in `{now[:7]}`: reject empty input."
    assert not hub.sent("/pulls") and not hub.sent("/forks")


def test_a_moved_branch_is_left_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    upstream(tmp_path)
    head = opened_pr(tmp_path)
    fork = tmp_path / "remote" / BOT / "widget"
    git(fork, "update-ref", f"refs/heads/{BRANCH}", f"{head}^")
    hub = Hub(tmp_path)
    hub.issues[1] = {"number": 1, "pull_request": {}}
    owned = {"full_name": f"{BOT}/widget", "owner": {"login": BOT}}
    hub.pulls[1] = {"user": {"login": BOT}, "head": {"sha": head, "ref": BRANCH, "repo": owned}}
    ctx = context(tmp_path, hub, monkeypatch)
    opened(ctx, 1)
    name = planned(ctx, asking(1), outcome(folder(tmp_path), head))
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    assert step(ctx, name)["state"] == live.ABANDONED and not hub.posts
    assert git(fork, "rev-parse", f"refs/heads/{BRANCH}") == git(fork, "rev-parse", f"{head}^")


def someone_elses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Hub]:
    hub = Hub(tmp_path)
    hub.issues[4] = {"number": 4, "pull_request": {}}
    repo = {"full_name": "alice/widget", "owner": {"login": "alice"}}
    hub.pulls[4] = {"user": {"login": "alice"}, "head": {"sha": "abc", "ref": "f", "repo": repo}}
    return context(tmp_path, hub, monkeypatch), hub


def test_someone_elses_pull_request_gets_a_suggestion_in_the_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub = someone_elses(tmp_path, monkeypatch)
    hub.inline[9] = {"id": 9, "path": "src/parse.py", "line": 2, "start_line": 1, "side": "RIGHT"}
    name = planned(ctx, asking(4, "inline", "9"), outcome(folder(tmp_path), "abc"))
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    [said] = hub.sent("/pulls/4/comments/9/replies")
    assert (
        "```suggestion\ndef parse(text):\n    if not text: raise ValueError\n    return text\n```"
        in said["body"]
    )
    assert not hub.sent("/pulls") and not hub.sent("/forks")


def test_someone_elses_pull_request_gets_the_patch_outside_a_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub = someone_elses(tmp_path, monkeypatch)
    name = planned(ctx, asking(4, "review"), outcome(folder(tmp_path), "abc"))
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    [said] = hub.sent("/issues/4/comments")
    assert f"```diff\n{CHANGE}```" in said["body"]


def test_a_suggestion_holds_only_a_change_inside_the_lines() -> None:
    assert live.suggestion(CHANGE, "src/parse.py", 1, 1) == [
        "def parse(text):",
        "    if not text: raise ValueError",
    ]
    assert live.suggestion(CHANGE, "src/parse.py", 2, 2) == [
        "    if not text: raise ValueError",
        "    return text",
    ]
    assert live.suggestion(CHANGE, "src/other.py", 1, 2) is None
    assert live.suggestion(CHANGE, "src/parse.py", 1, 5) is None
    removing = CHANGE.replace("+1,3", "+1,1").replace("+    if not text: raise ValueError\n", "")
    removing = removing.replace("     return text", "-    return text")
    assert live.suggestion(removing, "src/parse.py", 2, 2) == []
    assert live.suggestion(removing, "src/parse.py", 1, 1) is None
    assert live.fenced("suggestion", []) == "```suggestion\n```"
    assert live.fenced("diff", ["```"]).startswith("````diff\n")


def moved(monkeypatch: pytest.MonkeyPatch, **ahead: float) -> None:
    """Sets the clock `ahead` of the real time."""
    now = (dt.datetime.now(dt.UTC) + dt.timedelta(**ahead)).isoformat(timespec="seconds")
    monkeypatch.setattr(clock, "now", lambda: now)


def mentioned(ctx: Any, body: str) -> None:
    item = {"repo": REPO, "number": 7, "kind": "comment", "author": "maintainer", "body": body}
    with ctx.store.document("mentions").mutate({}) as record:
        record |= {"since": None, "items": {f"{REPO}:comment:55": item}}


def test_a_message_is_not_a_mention_with_its_id_elsewhere(tmp_path: Path) -> None:
    held = store.Disk(tmp_path / "state")
    said = {"number": 7, "kind": "comment", "author": "maintainer", "body": "@reviewer-bot fix it"}
    other = {"number": 9, "kind": "review", "author": "mallory", "body": "@reviewer-bot fix mine"}
    items = {"acme/other:review:55": other, f"{REPO}:review:55": other, f"{REPO}:comment:55": said}
    with held.document("mentions").mutate({}) as record:
        record |= {"since": None, "items": items}
    case = trigger.message(held, f"{REPO}#7:55", "maintainer", "mention")
    assert case and (case.body, case.source) == ("@reviewer-bot fix it", "comment")
    assert trigger.message(held, f"{REPO}#8:55", "maintainer", "mention") is None


@pytest.mark.parametrize(
    ("run", "body", "acts"),
    [
        ("dry", "@reviewer-bot fix the typo", False),
        ("live", "could the typo be fixed?", False),
        ("live", "@reviewer-bot fix the typo", True),
    ],
)
def test_only_a_live_fix_said_outright_acts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: str, body: str, acts: bool
) -> None:
    hub = Hub(tmp_path)
    hub.issues[7] = {"number": 7}
    ctx = context(tmp_path, hub, monkeypatch, run)
    mentioned(ctx, body)
    place = folder(tmp_path)

    def fixed(ctx: Any, case: run_module.Case, live: bool = False) -> dict[str, Any]:
        return outcome(place, "abc", run_module.QUESTION, question="which typo?")

    monkeypatch.setattr(run_module, "fix", fixed)
    monkeypatch.setattr(
        detect, "detect", lambda ctx, case: {"asks_change": True, "change": "c", "reason": "r"}
    )
    found = trigger.pending(SimpleNamespace(ctx=ctx))
    if run == "live" and not acts:
        # A live fix makes no request it only inferred.
        assert found == [] and not hub.posts
        return
    [(_, entry)] = found
    assert entry["decision"] == run_module.QUESTION
    assert ("live" in entry) is acts and bool(hub.posts) is acts
    trigger.pending(SimpleNamespace(ctx=ctx))
    assert len(hub.sent("/issues/7/comments")) == int(acts)


def test_the_bots_pull_request_in_a_repository_not_reviewed_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Hub(tmp_path)
    query = urllib.parse.quote(f"is:pr is:open author:{BOT}")
    hub.listed[f"/search/issues?q={query}"] = [
        {"repository_url": "https://api.github.com/repos/elsewhere/tool", "number": 4}
    ]
    hub.listed["/repos/elsewhere/tool/issues/4/comments"] = [
        {"id": 9, "user": {"login": "maintainer"}, "body": "rewrite it", "created_at": "x"}
    ]
    ctx = context(tmp_path, hub, monkeypatch)
    assert trigger.reviewed(ctx, BOT, {"maintainer"}) == []


@pytest.mark.parametrize(("asks", "acts"), [(True, True), (False, False)])
def test_a_review_on_the_bots_own_pull_request_acts_without_a_fix_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asks: bool, acts: bool
) -> None:
    hub = Hub(tmp_path)
    hub.issues[7] = {"number": 7, "pull_request": {}}
    hub.pulls[7] = {"number": 7, "head": {"sha": "abc", "repo": None}, "user": {"login": BOT}}
    query = urllib.parse.quote(f"is:pr is:open author:{BOT}")
    hub.listed[f"/search/issues?q={query}"] = [
        {"repository_url": f"https://api.github.com/repos/{REPO}", "number": 7}
    ]
    said = {"id": 9, "user": {"login": "maintainer"}, "body": "post a marker on draft"}
    found = {"id": 10, "user": {"login": BOT}, "body": "**A finding**\n\nThe label is wrong."}
    reply = {"id": 11, "user": {"login": BOT}, "body": "Done in `abc1234`.", "in_reply_to_id": 9}
    hub.listed[f"/repos/{REPO}/pulls/7/comments"] = [
        c | {"created_at": "2026-11-22T20:00:00Z"} for c in (said, found, reply)
    ]
    hub.listed[f"/repos/{REPO}/pulls/7/reviews"] = [
        {"id": 3, "user": {"login": "stranger"}, "body": "do it differently", "submitted_at": "x"}
    ]
    for id in (9, 10):
        hub.inline[id] = {"id": id, "path": "src/parse.py", "line": 2, "side": "RIGHT"}
    ctx = context(tmp_path, hub, monkeypatch)
    opened(ctx, 7)
    place = folder(tmp_path)
    cases: list[run_module.Case] = []

    def fixed(ctx: Any, case: run_module.Case, live: bool = False) -> dict[str, Any]:
        cases.append(case)
        return outcome(place, "abc", run_module.QUESTION, question="which marker?")

    monkeypatch.setattr(run_module, "fix", fixed)
    monkeypatch.setattr(
        detect, "detect", lambda ctx, case: {"asks_change": asks, "change": "c", "reason": "r"}
    )
    found = trigger.pending(SimpleNamespace(ctx=ctx))
    assert bool(found) is acts and ("live" in found[0][1] if found else False) is acts
    # Only a trusted person's comment counts: the stranger's review is never read as a request.
    # The bot's own finding is taken up after the person's; its reply in a thread is not.
    assert [(c.source, c.id) for c in cases] == ([("inline", "9")] if acts else [])
    if acts:
        trigger.pending(SimpleNamespace(ctx=ctx))
        assert [(c.source, c.id) for c in cases] == [("inline", "9"), ("inline", "10")]
        trigger.pending(SimpleNamespace(ctx=ctx))
        assert len(cases) == 2


def test_the_bots_own_reviews_are_fixed_a_few_rounds_and_then_said_to_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Hub(tmp_path)
    hub.issues[1] = {"number": 1, "pull_request": {}}
    hub.pulls[1] = {"number": 1, "head": {"sha": "abc", "repo": None}, "user": {"login": BOT}}
    query = urllib.parse.quote(f"is:pr is:open author:{BOT}")
    hub.listed[f"/search/issues?q={query}"] = [
        {"repository_url": f"https://api.github.com/repos/{REPO}", "number": 1}
    ]
    ctx = context(tmp_path, hub, monkeypatch)
    opened(ctx, 1)
    place = folder(tmp_path)
    ran: list[str] = []

    def fixed(ctx: Any, case: run_module.Case, live: bool = False) -> dict[str, Any]:
        ran.append(case.id)
        return outcome(place, "abc", run_module.NOTHING, reason="done", done=[])

    monkeypatch.setattr(run_module, "fix", fixed)
    monkeypatch.setattr(
        detect, "detect", lambda ctx, case: {"asks_change": True, "change": "c", "reason": "r"}
    )

    def said(id: int, who: str, review: int) -> None:
        hub.inline[id] = {"id": id, "path": "src/parse.py", "line": 1}
        hub.listed.setdefault(f"/repos/{REPO}/pulls/1/comments", []).append(
            hub.inline[id]
            | {"user": {"login": who}, "body": "Fix it.", "pull_request_review_id": review}
            | {"created_at": f"2026-11-22T20:00:{id % 60:02d}Z"}
        )

    # Each fix brings the bot's next review, with two findings.
    for nth in range(5):
        said(900 + 2 * nth, BOT, nth + 1)
        said(901 + 2 * nth, BOT, nth + 1)
        for _ in range(3):
            trigger.pending(SimpleNamespace(ctx=ctx))
    assert ran == [str(id) for id in range(900, 906)]
    [notice] = [d["body"] for d in hub.sent("/issues/1/comments")]
    assert notice.startswith("Stopped: the bot has acted on 3 of its own reviews here")
    # A trusted person's word starts the count again, for the reviews after it.
    said(920, "maintainer", 8)
    said(921, BOT, 9)
    for _ in range(3):
        trigger.pending(SimpleNamespace(ctx=ctx))
    assert ran[6:] == ["920", "921"] and len(hub.sent("/issues/1/comments")) == 1


def test_the_bots_own_messages_start_no_fix_even_when_it_is_trusted(tmp_path: Path) -> None:
    held = store.Disk(tmp_path / "state")
    item = {"number": 7, "kind": "comment", "body": "@reviewer-bot fix the typo"}
    items = {
        f"{REPO}:comment:55": item | {"author": BOT},
        f"{REPO}:comment:56": item | {"author": "maintainer"},
    }
    with held.document("mentions").mutate({}) as record:
        record |= {"since": None, "items": items}
    listed = {"owner": "acme", "trusted_authors": ["maintainer", BOT]}
    people = trigger.trusted(config.parse({**SETTINGS, "github": listed}))
    assert [case.id for case, _ in trigger.candidates(held, BOT, people)] == ["56"]


def test_a_branch_name_the_fork_holds_gets_a_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub, name = issue_with_fix(tmp_path, monkeypatch)
    fork = tmp_path / "remote" / BOT / "widget"
    git(tmp_path, "clone", "-q", "--bare", str(tmp_path / "remote" / REPO), str(fork))
    git(fork, "update-ref", "refs/heads/reject-empty", "HEAD")
    git(fork, "update-ref", "refs/heads/reject-empty-2", "HEAD")
    live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    assert step(ctx, name)["branch"] == "reject-empty-3"
    [pull] = hub.sent("/acme/widget/pulls")
    assert pull["head"] == f"{BOT}:reject-empty-3"


def test_a_live_fix_that_fails_is_recorded_nowhere_and_made_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Hub(tmp_path)
    ctx = context(tmp_path, hub, monkeypatch)
    mentioned(ctx, "@reviewer-bot fix the typo")
    tried: list[bool] = []

    def failing(ctx: Any, case: run_module.Case, live: bool = False) -> dict[str, Any]:
        tried.append(live)
        raise errors.ProviderError("no cross-provider judge: codex: usage limit")

    monkeypatch.setattr(run_module, "fix", failing)
    assert trigger.pending(SimpleNamespace(ctx=ctx)) == []
    assert trigger.pending(SimpleNamespace(ctx=ctx)) == [] and tried == [True]
    moved(monkeypatch, hours=1)
    assert trigger.pending(SimpleNamespace(ctx=ctx)) == []
    assert tried == [True, True] and not hub.posts
    assert ctx.store.document(trigger.DOCUMENT).read({}) == {}


def test_a_fix_command_runs_before_an_inferred_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Hub(tmp_path)
    ctx = context(tmp_path, hub, monkeypatch, "dry")
    inferred = run_module.Case("acme/widget", 1, "alice", "this could be simpler", id="1")
    command = run_module.Case("acme/widget", 2, "alice", "@reviewer-bot fix", id="2")
    monkeypatch.setattr(trigger, "candidates", lambda *a: [(inferred, False), (command, True)])
    monkeypatch.setattr(trigger, "wanted", lambda ctx, found, budget: [c for c, _ in found])
    ran: list[str] = []
    place = folder(tmp_path)

    def fixed(ctx: Any, case: run_module.Case, live: bool = False) -> dict[str, Any]:
        ran.append(case.id)
        return outcome(place, "abc", run_module.NOTHING)

    monkeypatch.setattr(run_module, "fix", fixed)
    trigger.pending(SimpleNamespace(ctx=ctx))
    assert ran == ["2"]


def test_a_live_fix_makes_no_inferred_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = context(tmp_path, Hub(tmp_path), monkeypatch)
    inferred = run_module.Case("acme/widget", 1, "alice", "this could be simpler", id="1")
    monkeypatch.setattr(trigger, "candidates", lambda *a: [(inferred, False)])
    monkeypatch.setattr(trigger, "reviewed", lambda *a: [])
    monkeypatch.setattr(trigger, "wanted", lambda ctx, found, budget: [c for c, _ in found])
    ran: list[str] = []
    monkeypatch.setattr(run_module, "fix", lambda ctx, case, live=False: ran.append(case.id))
    assert trigger.pending(SimpleNamespace(ctx=ctx)) == [] and ran == []


def test_a_live_fix_at_the_ceiling_says_nothing_and_is_made_again_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Hub(tmp_path)
    hub.issues[7] = {"number": 7}
    ctx = context(tmp_path, hub, monkeypatch)
    mentioned(ctx, "@reviewer-bot fix the typo")
    place = folder(tmp_path)
    runs: list[str] = []

    def fixed(ctx: Any, case: run_module.Case, live: bool = False) -> dict[str, Any]:
        runs.append(case.id)
        return outcome(place, "abc", run_module.NOT_READY, missing=["C1 unmet"])

    monkeypatch.setattr(run_module, "fix", fixed)
    [(name, entry)] = trigger.pending(SimpleNamespace(ctx=ctx))
    assert entry["decision"] == run_module.NOT_READY and entry["attempts"] == 1
    assert "live" not in entry and not hub.posts
    [(_, again)] = trigger.pending(SimpleNamespace(ctx=ctx))
    assert again["attempts"] == 2 and runs == ["55", "55"] and not hub.posts
    assert ctx.store.document(trigger.DOCUMENT).read({})[name] == again
    with ctx.store.document(trigger.DOCUMENT).mutate({}) as record:
        record[name]["retry_after"] = "2999-01-01T00:00:00+00:00"
    assert trigger.pending(SimpleNamespace(ctx=ctx)) == [] and len(runs) == 2


def test_a_new_fix_said_outright_goes_before_a_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Hub(tmp_path)
    hub.issues[7] = {"number": 7}
    ctx = context(tmp_path, hub, monkeypatch)
    item = {"repo": REPO, "number": 7, "kind": "comment", "author": "maintainer"}
    with ctx.store.document("mentions").mutate({}) as record:
        record |= {
            "since": None,
            "items": {
                f"{REPO}:comment:55": item | {"body": "@reviewer-bot fix the typo", "at": "1"},
                f"{REPO}:comment:56": item | {"body": "@reviewer-bot fix the docs", "at": "2"},
            },
        }
    with ctx.store.document(trigger.DOCUMENT).mutate({}) as record:
        record[f"{REPO}#7:55"] = {
            "decision": run_module.NOT_READY,
            "retry_after": "2020-01-01T00:00:00+00:00",
            "attempts": 1,
        }
    place = folder(tmp_path)
    runs: list[str] = []

    def fixed(ctx: Any, case: run_module.Case, live: bool = False) -> dict[str, Any]:
        runs.append(case.id)
        return outcome(place, "abc", run_module.NOT_READY)

    monkeypatch.setattr(run_module, "fix", fixed)
    trigger.pending(SimpleNamespace(ctx=ctx))
    trigger.pending(SimpleNamespace(ctx=ctx))
    assert runs == ["56", "55"]


def test_a_request_held_for_want_of_a_vm_runs_once_one_is_set_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Hub(tmp_path)
    hub.issues[7] = {"number": 7}
    ctx = context(tmp_path, hub, monkeypatch)
    mentioned(ctx, "@reviewer-bot fix the typo")
    place = folder(tmp_path)
    held = outcome(place, "abc", run_module.HELD, reason="it changes build.rs")
    outcomes = [held | {"uncontained": True}, held]
    monkeypatch.setattr(run_module, "fix", lambda ctx, case, live=False: outcomes.pop(0))
    monkeypatch.setattr(run_module, "contained", lambda settings: False)
    [(_, entry)] = trigger.pending(SimpleNamespace(ctx=ctx))
    assert entry["uncontained"] and len(hub.sent("/issues/7/comments")) == 1
    assert trigger.pending(SimpleNamespace(ctx=ctx)) == []
    monkeypatch.setattr(run_module, "contained", lambda settings: True)
    [(_, again)] = trigger.pending(SimpleNamespace(ctx=ctx))
    # Held again for another reason, it says nothing new and is not made again.
    assert again["decision"] == run_module.HELD and "uncontained" not in again
    assert len(hub.sent("/issues/7/comments")) == 1
    assert trigger.pending(SimpleNamespace(ctx=ctx)) == [] and outcomes == []


def test_a_dry_fix_at_the_ceiling_is_recorded_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Hub(tmp_path)
    ctx = context(tmp_path, hub, monkeypatch, "dry")
    mentioned(ctx, "@reviewer-bot fix the typo")
    place = folder(tmp_path)
    monkeypatch.setattr(
        run_module, "fix", lambda ctx, case, live=False: outcome(place, "abc", run_module.NOT_READY)
    )
    [(_, entry)] = trigger.pending(SimpleNamespace(ctx=ctx))
    assert entry["decision"] == run_module.NOT_READY and "retry_after" not in entry
    assert trigger.pending(SimpleNamespace(ctx=ctx)) == [] and not hub.posts


def test_a_request_that_failed_goes_after_one_not_yet_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Hub(tmp_path)
    ctx = context(tmp_path, hub, monkeypatch)
    mentioned(ctx, "@reviewer-bot fix the typo")
    tried: list[str] = []

    def failing(ctx: Any, case: run_module.Case, live: bool = False) -> dict[str, Any]:
        tried.append(case.body)
        raise errors.ProviderError("the issue is gone")

    monkeypatch.setattr(run_module, "fix", failing)
    trigger.pending(SimpleNamespace(ctx=ctx))
    later = {"repo": REPO, "number": 7, "kind": "comment", "author": "maintainer"}
    with ctx.store.document("mentions").mutate({}) as record:
        record["items"][f"{REPO}:comment:56"] = later | {"body": "@reviewer-bot fix the name"}
    trigger.pending(SimpleNamespace(ctx=ctx))
    assert tried == ["@reviewer-bot fix the typo", "@reviewer-bot fix the name"]


@pytest.mark.parametrize("body", ["reject an empty input?", "@reviewer-bot fix this"])
@pytest.mark.parametrize("fixed", [False, True])
def test_a_pull_request_the_account_opened_by_hand_is_never_pushed_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, fixed: bool
) -> None:
    ctx, hub, head, place = own_pr(tmp_path, monkeypatch)
    if not fixed:
        with ctx.store.document(trigger.DOCUMENT).mutate({}) as record:
            record.clear()
    query = urllib.parse.quote(f"is:pr is:open author:{BOT}")
    hub.listed[f"/search/issues?q={query}"] = [
        {"repository_url": f"https://api.github.com/repos/{REPO}", "number": 1}
    ]
    said = {"id": 55, "user": {"login": "maintainer"}, "body": body, "created_at": "1"}
    hub.listed[f"/repos/{REPO}/issues/1/comments"] = [said]
    item = {"repo": REPO, "number": 1, "author": "maintainer", "body": body, "at": "1"}
    with ctx.store.document("mentions").mutate({}) as record:
        record |= {"since": None, "items": {f"{REPO}:comment:55": item}}
    monkeypatch.setattr(run_module, "fix", lambda ctx, case, live=False: outcome(place, head))
    monkeypatch.setattr(
        detect, "detect", lambda ctx, case: {"asks_change": True, "change": "c", "reason": "r"}
    )
    trigger.pending(SimpleNamespace(ctx=ctx))
    now = git(tmp_path / "remote" / BOT / "widget", "rev-parse", f"refs/heads/{BRANCH}")
    assert (now != head) is fixed
    replies = [data["body"].split(":")[0] for data in hub.sent("/issues/1/comments")]
    if fixed:
        assert replies == [f"Done in `{now[:7]}`"]
    else:
        # Only the outright command is answered, with the change for the author to apply.
        suggested = "A change that does this, checked against the request and the checks"
        assert replies == ([suggested] if "fix" in body else [])


@pytest.mark.parametrize("last", [run_module.NOT_READY, run_module.CLOSED])
def test_a_live_fix_that_never_passes_is_given_up_with_one_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, last: str
) -> None:
    hub = Hub(tmp_path)
    hub.issues[7] = {"number": 7}
    ctx = context(tmp_path, hub, monkeypatch)
    mentioned(ctx, "@reviewer-bot fix the typo")
    place = folder(tmp_path)
    decisions = [run_module.NOT_READY, run_module.NOT_READY, last]
    left = list(decisions)
    runs: list[str] = []

    def fixed(ctx: Any, case: run_module.Case, live: bool = False) -> dict[str, Any]:
        runs.append(case.id)
        return outcome(place, "abc", left.pop(0))

    monkeypatch.setattr(run_module, "fix", fixed)
    for _ in range(10):
        trigger.pending(SimpleNamespace(ctx=ctx))
    assert runs == ["55"] * 3
    [said] = hub.sent("/issues/7/comments")
    assert said["body"].startswith("Not changed: ") and "asking again starts over" in (
        said["body"].lower()
    )
    # A new message is a new request, with tries of its own.
    left += decisions
    again = {"repo": REPO, "number": 7, "kind": "comment", "author": "maintainer"}
    with ctx.store.document("mentions").mutate({}) as record:
        record["items"][f"{REPO}:comment:56"] = again | {"body": "@reviewer-bot fix the typo"}
    for _ in range(10):
        trigger.pending(SimpleNamespace(ctx=ctx))
    assert runs == ["55"] * 3 + ["56"] * 3 and len(hub.sent("/issues/7/comments")) == 2


def test_a_held_request_closed_since_says_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Hub(tmp_path)
    hub.issues[7] = {"number": 7}
    ctx = context(tmp_path, hub, monkeypatch)
    mentioned(ctx, "@reviewer-bot fix the typo")
    place = folder(tmp_path)
    held = outcome(place, "abc", run_module.HELD, reason="it changes build.rs", uncontained=True)
    outcomes = [held, outcome(place, "abc", run_module.CLOSED)]
    monkeypatch.setattr(run_module, "fix", lambda ctx, case, live=False: outcomes.pop(0))
    monkeypatch.setattr(run_module, "contained", lambda settings: True)
    for _ in range(4):
        trigger.pending(SimpleNamespace(ctx=ctx))
    assert outcomes == [] and len(hub.sent("/issues/7/comments")) == 1


def test_a_request_on_a_pull_request_whose_author_gets_no_posts_is_not_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Hub(tmp_path)
    hub.issues[7] = {"number": 7}
    ctx = context(tmp_path, hub, monkeypatch)
    mentioned(ctx, "@reviewer-bot fix the typo")
    outcomes = [outcome(folder(tmp_path), "abc", run_module.SILENT)]
    monkeypatch.setattr(run_module, "fix", lambda ctx, case, live=False: outcomes.pop(0))
    for _ in range(3):
        trigger.pending(SimpleNamespace(ctx=ctx))
    assert outcomes == [] and hub.sent("/issues/7/comments") == []


def test_a_denied_fork_sends_the_patch_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx, hub, name = issue_with_fix(tmp_path, monkeypatch)
    land = hub.land

    def denying(path: str, data: Any) -> dict[str, Any]:
        if path.endswith("/forks"):
            raise github.APIError("GitHub POST forks: HTTP 403", status=403)
        return land(path, data)

    monkeypatch.setattr(hub, "land", denying)
    for _ in range(2):
        live.act(ctx, ctx.store.document(trigger.DOCUMENT), name)
    [said] = hub.sent("/issues/7/comments")
    assert said["body"].startswith(
        "This change could not be pushed: GitHub did not let the bot fork the repository.\n\n"
        "<details><summary>Patch</summary>"
    )
    assert CHANGE in said["body"] and step(ctx, name)["state"] == live.DELIVERED
    assert len(hub.sent("/forks")) == 1 and "HTTP 403" in "".join(capsys.readouterr())


def failing_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> tuple[Any, Hub, list[str]]:
    """A `@bot fix` whose every run raises `error`; returns the runs made of it."""
    hub = Hub(tmp_path)
    hub.issues[7] = {"number": 7}
    ctx = context(tmp_path, hub, monkeypatch)
    mentioned(ctx, "@reviewer-bot fix the typo")
    made: list[str] = []

    def cut(ctx: Any, case: run_module.Case, *rest: Any) -> dict[str, Any]:
        made.append(case.id)
        raise error

    monkeypatch.setattr(run_module, "unjudged", lambda settings: None)
    monkeypatch.setattr(run_module, "_fix", cut)
    return ctx, hub, made


def raising(error: Exception) -> Any:
    def call(*args: Any, **kwargs: Any) -> Any:
        raise error

    return call


def hourly(ctx: Any, monkeypatch: pytest.MonkeyPatch, start: int, end: int) -> None:
    """Runs the fix once an hour from hour `start` to hour `end`."""
    for hour in range(start, end):
        moved(monkeypatch, hours=hour)
        with contextlib.suppress(errors.Expired):
            trigger.pending(SimpleNamespace(ctx=ctx))


def gave_up(ctx: Any, hub: Hub) -> None:
    """Checks that one reply gave the request up and that its record reads as replied."""
    [said] = hub.sent("/issues/7/comments")
    assert said["body"].startswith("Not changed: ") and "given up" in said["body"]
    [found] = report.fixes(ctx.home)
    assert (found["state"], found["error"], found["live"]["state"]) == ("not ready", None, "done")
    [asked] = report.requests(ctx.home, BOT, {"maintainer"})
    assert asked["fix"]["live"] == "done" and asked["fix"]["reply_url"]


@pytest.mark.parametrize(
    "error", [errors.Expired("run deadline exceeded"), errors.TimedOut("ran past 3600s")]
)
def test_a_run_cut_by_its_time_limit_spends_a_try(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    ctx, hub, made = failing_runs(tmp_path, monkeypatch, error)
    hourly(ctx, monkeypatch, 0, 1)
    [entry] = ctx.store.document(trigger.DOCUMENT).read({}).values()
    assert entry["attempts"] == 1 and Path(entry["run"]).is_dir()
    [shown] = report.fixes(tmp_path)
    assert shown["error"] == str(error) and not hub.posts
    hourly(ctx, monkeypatch, 1, 72)
    assert len(made) == 3
    gave_up(ctx, hub)


@pytest.mark.parametrize(
    "error",
    [
        errors.Unavailable("rate limited"),
        errors.Unslotted("no VM slot came free"),
        errors.Stalled("made no progress for 600s"),
    ],
)
def test_an_error_not_the_requests_own_spends_no_try_and_is_given_up_after_a_week(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    ctx, hub, made = failing_runs(tmp_path, monkeypatch, error)
    hourly(ctx, monkeypatch, 0, 6 * 24)
    # The wait grows up to a day.
    assert 8 <= len(made) <= 10 and not hub.posts
    assert ctx.store.document(trigger.DOCUMENT).read({}) == {}
    hourly(ctx, monkeypatch, 6 * 24, 12 * 24)
    assert len(made) <= 12
    gave_up(ctx, hub)


def test_an_outage_that_ends_leaves_the_request_its_tries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub, _ = failing_runs(tmp_path, monkeypatch, errors.Unavailable("down"))
    hourly(ctx, monkeypatch, 0, 48)
    place = folder(tmp_path)
    monkeypatch.setattr(
        run_module,
        "fix",
        lambda ctx, case, live=False: outcome(place, "abc", run_module.NOT_READY),
    )
    hourly(ctx, monkeypatch, 48, 73)
    [entry] = ctx.store.document(trigger.DOCUMENT).read({}).values()
    assert entry["attempts"] == trigger.ATTEMPTS and len(hub.sent("/issues/7/comments")) == 1


def test_a_request_on_an_issue_since_deleted_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = github.APIError("HTTP 404", status=404)
    ctx, hub, _ = failing_runs(tmp_path, monkeypatch, gone)
    monkeypatch.setattr(live, "plan", raising(gone))
    hourly(ctx, monkeypatch, 0, 20 * 24)
    runs = len(list((tmp_path / "runs/fix/acme-widget-pr7").iterdir()))
    hourly(ctx, monkeypatch, 20 * 24, 25 * 24)
    assert len(list((tmp_path / "runs/fix/acme-widget-pr7").iterdir())) == runs
    assert not hub.posts


def test_a_run_cut_by_a_stop_of_the_service_is_no_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, hub, made = failing_runs(tmp_path, monkeypatch, errors.Expired("the run was stopped"))
    ctx.deadline.stop.set()
    for _ in range(2):
        with pytest.raises(run_module.Stopped):
            trigger.pending(SimpleNamespace(ctx=ctx))
    assert len(made) == 2 and not hub.posts
    assert ctx.store.document(trigger.DOCUMENT).read({}) == {}


def test_a_refused_pull_request_is_answered_once_with_the_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx, hub, name = issue_with_fix(tmp_path, monkeypatch)
    land = hub.land

    def denying(path: str, data: Any) -> dict[str, Any]:
        if path.endswith("/pulls"):
            raise github.APIError("GitHub POST pulls: HTTP 403", status=403)
        return land(path, data)

    monkeypatch.setattr(hub, "land", denying)
    monkeypatch.setattr(run_module, "fix", lambda *a, **k: pytest.fail("made again"))
    mentioned(ctx, "@reviewer-bot fix reject an empty input")
    for _ in range(3):
        trigger.pending(SimpleNamespace(ctx=ctx))
    [said] = hub.sent("/issues/7/comments")
    assert said["body"].startswith(
        f"The change is on the branch `reject-empty` of `{BOT}/widget`, but GitHub did not let the"
        " bot open a pull request from it.\n\n<sub>"
    )
    fork = tmp_path / "remote" / BOT / "widget"
    assert "raise ValueError" in git(fork, "show", "refs/heads/reject-empty:src/parse.py")
    done = step(ctx, name)
    assert done["state"] == live.DELIVERED and done["reply"]["url"]
    assert len(hub.sent("/acme/widget/pulls")) == 1
    assert "HTTP 403" in "".join(capsys.readouterr())

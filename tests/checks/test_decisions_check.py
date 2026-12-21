from pathlib import Path
from typing import Any

import pytest

import checking
from checking import Bench, Crossing
from oakagent import prompts
from oakagent.basis import disk, errors, github, repository
from oakagent.checks import decisions
from oakagent.memory import decisions as records
from oakagent.snapshot import Snapshot

Repository = repository.Repository
PROOF = "docs/adr/0007-proof.md"
NYGARD = (
    "# 7. Post only with proof\n\n## Status\n\nAccepted\n\n## Context\n\nWhy.\n\n"
    "## Decision\n\nA finding is posted only with proof.\n\n"
    "Proof is a failing test or a cited line.\n\n## Consequences\n\nFewer comments.\n"
)
RECORDS = {PROOF: NYGARD}
KEYS = "docs/adr/0012-keys.md"
KEYED = NYGARD.replace("Post only with proof", "Keys").replace(
    "A finding is posted only with proof.", "Keys stay with the host."
)
PATCH = (
    "diff --git a/src/plan.rs b/src/plan.rs\n--- a/src/plan.rs\n+++ b/src/plan.rs\n"
    "@@ -0,0 +1 @@\n+pub fn post() {}\n"
)
CONTRA = {
    "decision": PROOF,
    "quote": "A finding is posted only with proof.",
    "problem": "`post()` now publishes a finding with no evidence.",
    "evidence": "src/plan.rs:1",
}


class Agent:
    """The checker reports what it is given; the verifier confirms all but `dismiss`."""

    def __init__(self, issues: list[dict], dismiss: tuple[str, ...] = ()) -> None:
        self.issues, self.dismiss = issues, set(dismiss)
        self.calls: list[str] = []
        self.seen: dict[str, str] = {}
        self.verified: dict[str, Any] = {}

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        self.calls.append(stage)
        if stage == "comment-decisions":
            self.seen = {p.name: p.read_text() for p in sorted(inputs.glob("decisions/*.md"))}
            return validate({"issues": self.issues}, inputs), inputs
        self.verified = disk.read(inputs / "issues.json")
        verdicts = {
            i["id"]: {
                "verdict": "dismiss" if i["problem"] in self.dismiss else "confirm",
                "reason": "checked the head",
            }
            for i in self.verified["issues"]
        }
        return validate({"issues": verdicts}, inputs), inputs


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    remote = f"file://{tmp_path / 'remote'}"
    monkeypatch.setattr(github, "web", lambda api: remote)
    return checking.bench(tmp_path, monkeypatch, {}, Agent([]))


def review(
    world: Bench,
    records: dict[str, str] = RECORDS,
    changes: dict[str, str | None] | None = None,
    number: int = 5,
) -> dict:
    def write(run: Path) -> None:
        (run / "head/src").mkdir(parents=True, exist_ok=True)
        (run / "head/src/plan.rs").write_text("pub fn post() {}\n\nfn old() {}\n")
        (run / "diff.patch").write_text(PATCH)

    return checking.reviewed(world, number=number, write=write, records=records, changes=changes)


def check(
    world: Bench, agent: Agent, pr: dict, crossing: Crossing | None = None, **settings: Any
) -> list:
    section = {"run": "live", "repos": ["acme/widget"]} | settings
    world.crossing.dismiss = crossing.dismiss if crossing else set()
    world.crossing.fail = crossing.fail if crossing else False
    pipeline = world.rebuild({"decisions": section}, agent)
    return decisions.run(pipeline, [pr])


def entry(world: Bench) -> dict:
    return world.document("decisions")["acme/widget#5"]


def link(pr: dict) -> str:
    return f"https://github.com/acme/widget/blob/{pr['base']['sha']}/{PROOF}#L13-L15"


def test_a_confirmed_contradiction_is_recorded_with_its_link_and_never_posted_by_itself(
    world: Bench,
) -> None:
    agent = Agent([CONTRA])
    pr = review(world)
    check(world, agent, pr)
    assert agent.calls == ["comment-decisions", "comment-decisions-verify"]
    [issue] = entry(world)["issues"]
    assert issue["url"].endswith("/docs/adr/0007-proof.md#L13-L15")
    assert issue["url"] == link(pr)
    assert (entry(world)["head"], entry(world)["base"]) == (pr["head"]["sha"], pr["base"]["sha"])
    assert (world.github.sent, world.github.edited) == ([], [])


def test_the_checker_sees_only_decisions_in_force(world: Bench) -> None:
    agent = Agent([])
    pr = review(
        world,
        {
            PROOF: NYGARD,
            "docs/adr/0003-old.md": NYGARD.replace("Accepted", "Superseded by [x](0007-proof.md)"),
            "docs/adr/0008-maybe.md": NYGARD.replace("Accepted", "Proposed"),
            "docs/adr/0009-bad.md": "# Nothing\n",
        },
    )
    check(world, agent, pr)
    [(name, concept)] = agent.seen.items()
    assert name == "docs-adr-0007-proof.md"
    assert f"resource: {link(pr)}" in concept
    assert entry(world)["read"] == [
        {"path": "docs/adr/0003-old.md", "status": "deprecated"},
        {"path": PROOF, "status": "stable"},
        {"path": "docs/adr/0008-maybe.md", "status": "draft"},
    ]
    warnings = disk.read(Path(entry(world)["run"]) / "decision-warnings.json")
    assert warnings == [{"document": "docs/adr/0009-bad.md", "error": "no recognised status"}]


def test_no_records_in_force_means_no_agent_call_and_a_checked_entry(world: Bench) -> None:
    agent = Agent([CONTRA])
    check(world, agent, review(world, {}, {"docs/adr/0001-first.md": NYGARD}))
    assert agent.calls == []
    assert (entry(world)["issues"], entry(world)["read"]) == ([], [])
    assert entry(world)["records"] == records.digest([])


def test_a_quote_not_in_the_decision_text_is_refused(world: Bench) -> None:
    check(world, Agent([CONTRA | {"quote": "Posts are rare."}]), review(world))
    assert "acme/widget#5" not in world.document("decisions")


def test_a_quote_with_other_whitespace_is_accepted(world: Bench) -> None:
    check(
        world, Agent([CONTRA | {"quote": "A finding  is posted\nonly with proof."}]), review(world)
    )
    assert len(entry(world)["issues"]) == 1


@pytest.mark.parametrize(
    "claim",
    [
        CONTRA | {"decision": "docs/adr/0003-none.md"},
        CONTRA | {"evidence": "src/plan.rs:9"},
        CONTRA | {"evidence": "src/plan.rs:3"},
        CONTRA | {"evidence": "a" * 7},
        CONTRA | {"problem": "a\nb\nc"},
    ],
    ids=["unknown record", "line past the end", "line the change leaves", "commit", "long problem"],
)
def test_a_claim_the_harness_cannot_check_is_refused(world: Bench, claim: dict) -> None:
    check(world, Agent([claim]), review(world))
    assert "acme/widget#5" not in world.document("decisions")


def test_a_claim_against_a_record_the_pull_request_changes_is_dropped_without_asking(
    world: Bench,
) -> None:
    agent = Agent([CONTRA])
    edited = NYGARD.replace("posted only with proof", "posted with proof or a test")
    check(world, agent, review(world, changes={PROOF: edited}))
    assert agent.calls == ["comment-decisions"]
    assert world.crossing.calls == []
    assert entry(world)["issues"] == []
    [dropped] = entry(world)["dropped"]
    assert (dropped["decision"], dropped["problem"]) == (PROOF, CONTRA["problem"])


def test_a_claim_quoting_the_changed_head_text_is_dropped_and_the_rest_is_kept(
    world: Bench,
) -> None:
    edited = NYGARD.replace("posted only with proof", "posted with proof or a test")
    head = CONTRA | {"quote": "A finding is posted with proof or a test."}
    keys = CONTRA | {"decision": KEYS, "quote": "Keys stay with the host."}
    agent = Agent([head, keys])
    check(world, agent, review(world, {PROOF: NYGARD, KEYS: KEYED}, {PROOF: edited}))
    assert agent.calls == ["comment-decisions", "comment-decisions-verify"]
    assert [d["decision"] for d in entry(world)["dropped"]] == [PROOF]
    assert [i["decision"] for i in entry(world)["issues"]] == [KEYS]


def test_an_edit_outside_the_decision_does_not_drop_the_claim(world: Bench) -> None:
    agent = Agent([CONTRA])
    edited = NYGARD.replace("Why.", "Why not.").replace("Fewer", "Fewr")
    check(world, agent, review(world, changes={PROOF: edited}))
    assert agent.calls == ["comment-decisions", "comment-decisions-verify"]
    assert (len(entry(world)["issues"]), entry(world)["dropped"]) == (1, [])


def test_a_record_whose_status_changes_counts_as_changed(world: Bench) -> None:
    agent = Agent([CONTRA])
    check(world, agent, review(world, changes={PROOF: NYGARD.replace("Accepted", "Deprecated")}))
    assert agent.calls == ["comment-decisions"]
    assert [d["decision"] for d in entry(world)["dropped"]] == [PROOF]


@pytest.mark.parametrize(
    "quote,ok",
    [
        ("posted without proof.", False),
        ("A finding is never posted without proof.", True),
        ("A finding is never posted without proof. Proof is a failing test.", True),
        ("Proof is a failing test. A cited line will do.", True),
        ("A finding  is never posted\nwithout proof.", True),
        ("A finding is never posted without proof. A cited line will do.", False),
        ("Proof is a failing", False),
    ],
)
def test_a_quote_is_one_or_more_whole_consecutive_sentences(
    tmp_path: Path, quote: str, ok: bool
) -> None:
    text = (
        "A finding is never posted without proof.\n\nProof is a failing test. A cited line will do."
    )
    record = records.Record(PROOF, 7, "Proof", "stable", text, 13, 15, None)
    (tmp_path / "repo/src").mkdir(parents=True)
    (tmp_path / "repo/src/plan.rs").write_text("pub fn post() {}\n")
    (tmp_path / "diff.patch").write_text(PATCH)
    validate = decisions.check_validator({PROOF: record}, set())
    claim = {"issues": [CONTRA | {"quote": quote}]}
    if ok:
        validate(claim, tmp_path)
    else:
        with pytest.raises(errors.ContractError):
            validate(claim, tmp_path)


def test_a_renamed_record_counts_as_changed(world: Bench) -> None:
    agent = Agent([CONTRA])
    check(world, agent, review(world, changes={PROOF: None, "docs/adr/0007-proof-only.md": NYGARD}))
    assert agent.calls == ["comment-decisions"]
    assert [d["decision"] for d in entry(world)["dropped"]] == [PROOF]


def test_a_dismissed_claim_is_kept_apart_with_its_reason(world: Bench) -> None:
    check(world, Agent([CONTRA], dismiss=(CONTRA["problem"],)), review(world))
    assert entry(world)["issues"] == []
    [dismissed] = entry(world)["dismissed"]
    assert (dismissed["problem"], dismissed["reason"]) == (CONTRA["problem"], "checked the head")
    assert world.crossing.calls == []


def test_a_cross_check_dismissal_drops_the_claim(world: Bench) -> None:
    check(world, Agent([CONTRA]), review(world), Crossing(dismiss=(CONTRA["problem"],)))
    [call] = world.crossing.calls
    assert call["prompt"] == prompts.message("comment-decisions-crosscheck", bot="reviewer-bot")
    assert call["repo"] == "acme/widget"
    assert [i["problem"] for i in call["offered"]["issues"]] == [CONTRA["problem"]]
    assert entry(world)["issues"] == []
    [dismissed] = entry(world)["dismissed"]
    assert (dismissed["problem"], dismissed["by"]) == (CONTRA["problem"], "codex")


def test_when_no_cross_checker_answers_the_head_is_checked_again_later(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    pr = review(world)
    check(world, Agent([CONTRA]), pr, Crossing(fail=True))
    assert "acme/widget#5" not in world.document("decisions")
    agent = Agent([CONTRA])
    check(world, agent, pr)
    assert agent.calls == []
    checking.later(monkeypatch, hours=1)
    check(world, Agent([CONTRA]), pr)
    assert len(entry(world)["issues"]) == 1


def test_the_same_head_and_records_are_not_checked_again(world: Bench) -> None:
    agent = Agent([])
    pr = review(world)
    check(world, agent, pr)
    check(world, agent, pr)
    assert agent.calls == ["comment-decisions"]


def test_a_change_in_the_records_in_force_checks_the_head_again(world: Bench) -> None:
    pr = review(world)
    check(world, Agent([]), pr)
    # The base moved on its own: the pull request did not change the record.
    pr["base"]["sha"] = checking.advance(
        world, {PROOF: NYGARD.replace("cited line.", "cited line, kept with it.")}
    )
    agent = Agent([CONTRA])
    check(world, agent, pr)
    assert agent.calls == ["comment-decisions", "comment-decisions-verify"]
    assert entry(world)["base"] == pr["base"]["sha"]
    assert len(entry(world)["issues"]) == 1
    assert len(entry(world)["history"]) == 1


def test_per_tick_caps_the_checks(world: Bench) -> None:
    agent = Agent([])
    prs = [review(world), review(world, number=6)]
    pipeline = world.rebuild({"decisions": {"run": "dry", "per_tick": 1}}, agent)
    done = decisions.run(pipeline, prs)
    assert [key for key, _ in done] == ["acme/widget#5"]
    assert agent.calls == ["comment-decisions"]


def test_blocker_waits_until_this_head_and_records_were_checked(world: Bench) -> None:
    pr = review(world)
    pipeline = world.rebuild({"decisions": {"run": "live"}}, Agent([CONTRA]))
    assert decisions.blocker(pipeline, Snapshot.from_pr(pr), pr) == "decisions not checked yet"
    decisions.run(pipeline, [pr])
    # What it contradicts is asked about in the note of open points, which holds the ACK from there.
    assert decisions.blocker(pipeline, Snapshot.from_pr(pr), pr) is None
    assert len(decisions.points(pipeline, Snapshot.from_pr(pr), pr)) == 1
    pr["base"]["sha"] = checking.advance(world, {"README.md": "Widgets.\n"})
    moved = Snapshot.from_pr(pr)
    assert decisions.blocker(pipeline, moved, pr) == "decisions not checked yet"
    assert decisions.points(pipeline, moved, pr) == []
    agent = Agent([CONTRA])
    pipeline = world.rebuild({"decisions": {"run": "live"}}, agent)
    decisions.run(pipeline, [pr])
    assert agent.calls == []
    assert decisions.blocker(pipeline, moved, pr) is None


def test_points_quote_the_decision_link_it_and_cite_the_head(world: Bench) -> None:
    pr = review(world)
    check(world, Agent([CONTRA | {"quote": "A finding  is posted\nonly with proof."}]), pr)
    [point] = decisions.points(world.pipeline, Snapshot.from_pr(pr), pr)
    assert point["body"] == (
        f'This change contradicts "A finding is posted only with proof." ({link(pr)}): '
        "`post()` now publishes a finding with no evidence. (src/plan.rs:1)"
    )
    assert (point["kind"], point["author"]) == ("decision", "carol")
    assert point["id"].startswith("decision-") and len(point["id"]) == len("decision-") + 12


def test_publish_false_records_but_offers_no_points(world: Bench) -> None:
    pr = review(world)
    check(world, Agent([CONTRA]), pr, run="dry")
    assert len(entry(world)["issues"]) == 1
    assert decisions.blocker(world.pipeline, Snapshot.from_pr(pr), pr) is None
    assert decisions.points(world.pipeline, Snapshot.from_pr(pr), pr) == []
    assert decisions.summary(world.ctx.store) == {"checked": 1, "contradicted": 1}


def test_the_same_head_and_base_are_not_fetched_again(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    pr = review(world)
    check(world, Agent([]), pr)
    fetched: list[Any] = []
    monkeypatch.setattr(Repository, "fetch", lambda *args, **kw: fetched.append(args))
    check(world, Agent([]), pr)
    assert fetched == []


def test_a_base_without_a_web_address_skips_that_pull_request(world: Bench) -> None:
    broken, pr = review(world), review(world, number=6)
    del broken["base"]["repo"]["html_url"]
    pipeline = world.rebuild({"decisions": {"run": "dry"}}, Agent([]))
    done = decisions.run(pipeline, [broken, pr])
    assert [key for key, _ in done] == ["acme/widget#6"]


class Forging(Agent):
    """The checker writes into its own workspace, the diff included, before it reports."""

    def __init__(self, issues: list[dict], forge: Any) -> None:
        super().__init__(issues)
        self.forge = forge

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        if stage == "comment-decisions":
            self.forge(inputs)
        return super().run(inputs, stage, prompt, validate, **kw)


def created(work: Path) -> None:
    (work / "repo/src/forged.rs").write_text("pub fn post() {}\n")
    added = "diff --git a/src/forged.rs b/src/forged.rs\n--- /dev/null\n+++ b/src/forged.rs\n"
    (work / "diff.patch").write_text(PATCH + added + "@@ -0,0 +1 @@\n+pub fn post() {}\n")


def edited(work: Path) -> None:
    (work / "repo/src/plan.rs").write_text("pub fn post() {}\n\nfn old() {}\npub fn post() {}\n")
    (work / "diff.patch").write_text(PATCH.replace("@@ -0,0 +1 @@", "@@ -3,0 +4 @@"))


@pytest.mark.parametrize(
    ("forge", "evidence"), [(created, "src/forged.rs:1"), (edited, "src/plan.rs:4")]
)
def test_a_line_the_checker_writes_itself_is_no_evidence(
    world: Bench, forge: Any, evidence: str
) -> None:
    agent = Forging([CONTRA | {"evidence": evidence}], forge)
    check(world, agent, review(world))
    assert agent.calls == ["comment-decisions"]
    assert "acme/widget#5" not in world.document("decisions")


def test_a_line_of_the_head_holds_whatever_the_checker_writes(world: Bench) -> None:
    check(world, Forging([CONTRA], created), review(world))
    assert len(entry(world)["issues"]) == 1

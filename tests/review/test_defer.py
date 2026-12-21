import json
from pathlib import Path
from typing import Any

import pytest

from oakagent.basis import disk, errors, process
from oakagent.review import crosscheck, defer, grounds, recheck, reconcile
from stages import World, finding

KNOWN = "Known: the planner will add payoff curves."
DEAD = """#[cfg_attr(not(test), expect(dead_code, reason = "payoff curves"))]
fn payoff(point: i64) -> i64 {
    new
}
"""


@pytest.fixture(autouse=True)
def absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: None)


def looping(tmp_path: Path, run: str = "live") -> World:
    """A run whose curator drops its finding as deferred and whose blind judge finds it real."""
    world = World(tmp_path, {"ackloop": {"run": run}})
    world.agent.script["review-curate"] = dropping
    world.agent.script["review-recheck"] = confirming
    return world


def dropping(work: Path, prompt: str) -> Any:
    offered = disk.read(work / "candidates.json")
    gone = [
        {"id": c["id"], "finding": c["body"], "reason": KNOWN, "code": "deferred"}
        for c in offered["post"]
    ]
    return dict(offered, post=[], suppressed=gone)


def confirming(work: Path, prompt: str) -> Any:
    found = disk.read(work / "findings.json")
    return {
        "verdicts": [
            {"id": f["id"], "verdict": "confirm", "reason": "real", "evidence": "a.rs:1"}
            for f in found
        ]
    }


def claiming(**claim: Any):
    def propose(work: Path, prompt: str) -> Any:
        return {
            "claims": [
                {"id": f["id"], "reason": "r"} | claim for f in disk.read(work / "findings.json")
            ]
        }

    return propose


def review(world: World, *items: dict[str, Any]) -> dict[str, Any]:
    return reconcile.run(world.context(), world.run, world.run.snapshot, world.candidates(*items))


def outcomes(world: World) -> list[dict[str, Any]]:
    return disk.read(world.run.root / defer.RECORD)["outcomes"]


def test_off_runs_no_stage_and_the_dismissal_holds_the_ack(tmp_path: Path) -> None:
    world = looping(tmp_path, "off")
    review(world)
    assert defer.STAGE not in world.agent.stages()
    assert not (world.run.root / defer.RECORD).exists()
    assert defer.held(world.run.root) == [recheck.DISMISSED]


def test_a_finding_with_no_ground_is_blocking_and_holds_the_ack_as_a_finding(
    tmp_path: Path,
) -> None:
    world = looping(tmp_path)
    review(world)
    [made] = outcomes(world)
    assert (made["outcome"], made["ground"]) == (defer.BLOCKING, "none")
    assert made["finding"]["body"] == "bad result" and "evidence" not in made["finding"]
    assert defer.held(world.run.root) == [defer.FOUND]
    # The stage reads the finding with the ground it was dropped on, and the review comments.
    [inputs] = [i for s, i, _ in world.agent.calls if s == defer.STAGE]
    assert sorted(p.name for p in inputs.iterdir()) == [
        "comments.json",
        "diff.patch",
        "findings.json",
        "meta.json",
        "repo",
    ]
    [shown] = disk.read(inputs / "findings.json")
    assert shown["dropped"] == {"code": "deferred", "reason": KNOWN}
    assert "evidence" not in shown


def test_dry_records_the_outcomes_and_the_ack_waits_as_before(tmp_path: Path) -> None:
    world = looping(tmp_path, "dry")
    review(world)
    assert disk.read(world.run.root / defer.RECORD)["run"] == "dry"
    assert [o["outcome"] for o in outcomes(world)] == [defer.BLOCKING]
    assert defer.held(world.run.root) == [recheck.DISMISSED]


def test_a_private_repository_s_stage_reads_only_trusted_comments(tmp_path: Path) -> None:
    from oakagent.basis.privacy import Visibility

    world = looping(tmp_path)
    world.agent.repository = Visibility.PRIVATE
    review(world)
    [inputs] = [i for s, i, _ in world.agent.calls if s == defer.STAGE]
    assert (inputs / "comments-trusted.json").exists() and not (inputs / "comments.json").exists()


def test_a_test_only_scope_notes_the_finding_until_it_is_posted(tmp_path: Path) -> None:
    world = looping(tmp_path)
    (world.run.root / "head/a.rs").write_text("#[cfg(test)]\nfn probe() { new }\n")
    world.agent.script["review-defer"] = claiming(
        ground="unreached", via="cfg-test", evidence="a.rs:1", live_when="a caller outside tests"
    )
    review(world, finding(line=2))
    [made] = outcomes(world)
    assert made["outcome"] == defer.NOTED and made["live_when"] == "a caller outside tests"
    assert defer.held(world.run.root) == [defer.UNPOSTED]
    record = disk.read(world.run.root / defer.RECORD)
    disk.write(world.run.root / defer.RECORD, record | {"posts": {made["id"]: {"comment_id": 3}}})
    assert defer.held(world.run.root) == []


class Cargo:
    def __init__(self, out: str = "") -> None:
        self.out, self.calls = out, []

    def __call__(self, argv: list[str], **options: Any) -> process.Completed:
        self.calls.append(argv)
        return process.Completed(0, self.out, "")


def checking(world: World, monkeypatch: pytest.MonkeyPatch, cargo: Cargo) -> None:
    (world.run.root / "head/a.rs").write_text(DEAD)
    (world.run.root / "head/Cargo.toml").write_text('[package]\nname = "core"\n')
    monkeypatch.setattr(defer, "bench", lambda ctx: grounds.Bench(cargo, ctx.store, 60))
    world.agent.script["review-defer"] = claiming(
        ground="unreached", via="expect", evidence="a.rs:1", live_when="a caller of payoff"
    )


def test_code_rustc_proves_dead_is_noted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, cargo = looping(tmp_path), Cargo()
    checking(world, monkeypatch, cargo)
    review(world, finding(line=3))
    [made] = outcomes(world)
    assert made["outcome"] == defer.NOTED and "fulfilled" in made["proof"]
    assert cargo.calls == [list(grounds.CHECK)]


def test_code_rustc_finds_used_is_blocking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = looping(tmp_path)
    message = {
        "code": {"code": grounds.UNFULFILLED},
        "spans": [{"file_name": "a.rs", "line_start": 1}],
    }
    used = json.dumps({"reason": "compiler-message", "message": message}) + "\n"
    checking(world, monkeypatch, Cargo(used))
    review(world, finding(line=3))
    [made] = outcomes(world)
    assert made["outcome"] == defer.BLOCKING and "unfulfilled" in made["proof"]
    assert defer.held(world.run.root) == [defer.FOUND]


def test_a_quoted_review_comment_on_the_same_file_follows_its_thread(tmp_path: Path) -> None:
    world = looping(tmp_path)
    said = {
        "id": 41,
        "path": "a.rs",
        "line": 1,
        "user": {"login": "carol"},
        "author_association": "MEMBER",
        "body": "This gives a bad result.",
    }
    disk.write(
        world.run.root / "comments.json", {"inline": [said], "conversation": [], "reviews": []}
    )
    world.agent.script["review-defer"] = claiming(
        ground="covered", comment=41, quote="gives a bad result"
    )
    review(world)
    [made] = outcomes(world)
    assert (made["outcome"], made["thread"]) == (defer.FOLLOWED, 41)
    assert defer.held(world.run.root) == []
    [inputs] = [i for s, i, _ in world.agent.calls if s == defer.STAGE]
    assert disk.read(inputs / "comments.json") == [
        {
            "id": 41,
            "path": "a.rs",
            "line": 1,
            "in_reply_to_id": None,
            "body": said["body"],
            "author": "carol",
            "trusted": True,
            "own": False,
        }
    ]
    # The same comment by someone who is not trusted covers nothing: the finding is posted.
    world = looping(tmp_path / "stranger")
    comments = {
        "inline": [said | {"author_association": "NONE"}],
        "conversation": [],
        "reviews": [],
    }
    disk.write(world.run.root / "comments.json", comments)
    world.agent.script["review-defer"] = claiming(
        ground="covered", comment=41, quote="gives a bad result"
    )
    review(world)
    [made] = outcomes(world)
    assert made["outcome"] == defer.BLOCKING


def test_a_stage_that_cannot_run_leaves_every_finding_blocking(tmp_path: Path) -> None:
    world = looping(tmp_path)

    def fail(work: Path, prompt: str) -> Any:
        raise errors.ProviderError("provider down")

    world.agent.script["review-defer"] = fail
    review(world)
    record = disk.read(world.run.root / defer.RECORD)
    assert record["status"] == "unavailable"
    assert [o["outcome"] for o in record["outcomes"]] == [defer.BLOCKING]


def test_nothing_confirmed_records_no_outcome(tmp_path: Path) -> None:
    world = World(tmp_path, {"ackloop": {"run": "live"}})
    world.agent.script["review-curate"] = dropping
    review(world)
    assert defer.STAGE not in world.agent.stages()
    assert disk.read(world.run.root / defer.RECORD) == {"run": "live", "outcomes": []}
    assert defer.held(world.run.root) == []


def test_a_judge_that_left_findings_unjudged_still_holds_the_ack(tmp_path: Path) -> None:
    world = looping(tmp_path)
    review(world)
    record = disk.read(world.run.root / recheck.RECORD)
    disk.write(world.run.root / recheck.RECORD, record | {"unjudged": ["x"]})
    assert defer.held(world.run.root) == [recheck.DISMISSED, defer.FOUND]


def test_a_settled_blocking_finding_holds_nothing(tmp_path: Path) -> None:
    world = looping(tmp_path)
    review(world)
    record = disk.read(world.run.root / defer.RECORD)
    [made] = record["outcomes"]
    disk.write(world.run.root / defer.RECORD, record | {"settled": {made["id"]: "k"}})
    assert defer.held(world.run.root) == []


HEAD = {"a.rs": "new\n", "doc.md": "Every commit is checked.\n"}


def tree(tmp_path: Path) -> Path:
    for name, body in HEAD.items():
        (tmp_path / "repo" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "repo" / name).write_text(body)
    return tmp_path


INLINE = [{"id": 5, "path": "a.rs", "line": 1, "body": "this gives the wrong answer"}]


@pytest.mark.parametrize(
    ("claim", "message"),
    [
        ({"ground": "unreached", "via": "expect", "live_when": "x"}, "unreached claim"),
        ({"ground": "unreached", "via": "expect", "evidence": "a.rs:1"}, "unreached claim"),
        (
            {"ground": "unreached", "via": "feature", "evidence": "a.rs:1", "live_when": "x"},
            "unreached claim",
        ),
        (
            {"ground": "unreached", "via": "macro", "evidence": "a.rs:1", "live_when": "x"},
            "unreached claim",
        ),
        ({"ground": "covered", "comment": 6, "quote": "gives the wrong answer"}, "covered claim"),
        ({"ground": "covered", "comment": 5, "quote": "the right answer"}, "covered claim"),
        ({"ground": "covered", "comment": [5], "quote": "gives the wrong answer"}, "covered claim"),
        ({"ground": "intended", "other": "doc.md:9"}, "other is a path:line"),
        ({"ground": "intended", "comment": 5, "quote": "the right answer"}, "cites a thread"),
        ({"ground": "known"}, "names one of"),
        ({"ground": "none", "reason": " "}, "names one of"),
    ],
)
def test_a_claim_names_the_citations_its_check_needs(
    tmp_path: Path, claim: dict[str, Any], message: str
) -> None:
    validate = defer.validator(["f1"], INLINE)
    with pytest.raises(errors.ContractError, match=message):
        validate({"claims": [{"id": "f1", "reason": "r"} | claim]}, tree(tmp_path))


def test_one_claim_per_finding(tmp_path: Path) -> None:
    validate = defer.validator(["f1", "f2"], INLINE)
    one = {"id": "f1", "ground": "none", "reason": "r"}
    with pytest.raises(errors.ContractError, match="no claim for f2"):
        validate({"claims": [one]}, tree(tmp_path))
    with pytest.raises(errors.ContractError, match="one claim per finding"):
        validate({"claims": [one, one]}, tree(tmp_path))
    with pytest.raises(errors.ContractError, match="one claim per finding"):
        validate({"claims": [one | {"id": ["f1"]}]}, tree(tmp_path))
    good = [
        {
            "id": "f1",
            "ground": "covered",
            "comment": 5,
            "quote": "gives the wrong answer",
            "reason": "r",
        },
        {"id": "f2", "ground": "intended", "other": "doc.md:1", "reason": "r"},
    ]
    assert validate({"claims": good}, tree(tmp_path)) == {"claims": good}


def no_bench() -> Any:
    raise AssertionError("no cargo command runs")


def test_intended_is_blocking_and_names_the_line_it_disagrees_with(tmp_path: Path) -> None:
    claim = {"id": "f1", "ground": "intended", "other": "doc.md:1", "reason": "said intended"}
    made = defer.decide(claim, finding() | {"id": "f1"}, tmp_path, [], set(), None, no_bench)
    assert (made["outcome"], made["other"]) == (defer.BLOCKING, "doc.md:1")


OUTDATED = [
    {"id": 50, "path": "a.rs", "line": None, "body": "This gives a bad result.", "author": "oak"},
    {
        "id": 51,
        "path": "a.rs",
        "in_reply_to_id": 50,
        "body": "Intended, leave it.",
        "trusted": True,
    },
    {"id": 60, "path": "a.rs", "line": None, "body": "This gives a bad result.", "author": "oak"},
    {"id": 61, "path": "a.rs", "in_reply_to_id": 60, "body": "Intended, leave it."},
]


@pytest.mark.parametrize(
    ("ground", "comment", "outcome"),
    [
        ("covered", 50, defer.FOLLOWED),
        ("intended", 51, defer.FOLLOWED),
        ("covered", 60, defer.BLOCKING),
        ("intended", 61, defer.BLOCKING),
    ],
)
def test_an_outdated_thread_a_trusted_person_spoke_in_holds_the_finding(
    tmp_path: Path, ground: str, comment: int, outcome: str
) -> None:
    quote = next(c["body"] for c in OUTDATED if c["id"] == comment)[:-1]
    claim = {"id": "f1", "ground": ground, "comment": comment, "quote": quote, "reason": "r"}
    made = defer.decide(claim, finding() | {"id": "f1"}, tmp_path, OUTDATED, set(), None, no_bench)
    assert made["outcome"] == outcome
    assert made.get("thread") == (comment // 10 * 10 if outcome == defer.FOLLOWED else None)


def test_the_stage_reads_which_comments_trusted_people_wrote(tmp_path: Path) -> None:
    world = looping(tmp_path)
    inline = [
        {"id": 41, "path": "a.rs", "line": 1, "user": {"login": "carol"}, "body": "Bad result."},
        {
            "id": 42,
            "path": "a.rs",
            "in_reply_to_id": 41,
            "user": {"login": "dave"},
            "author_association": "MEMBER",
            "body": "Intended.",
        },
    ]
    disk.write(
        world.run.root / "comments.json", {"inline": inline, "conversation": [], "reviews": []}
    )
    world.agent.script["review-defer"] = claiming(ground="none")
    review(world)
    [inputs] = [i for s, i, _ in world.agent.calls if s == defer.STAGE]
    assert [c["trusted"] for c in disk.read(inputs / "comments.json")] == [False, True]


@pytest.mark.parametrize(
    ("path", "experiment", "unreached"),
    [("a.rs", True, True), ("a.py", True, False), ("spec.md", False, False), (None, True, False)],
)
def test_what_settles_a_held_finding_fits_its_file(
    path: str | None, experiment: bool, unreached: bool
) -> None:
    said = defer.standing({"proof": "p", "finding": {"path": path}})
    assert said.startswith("What would settle it: a new head without the defect")
    assert ("experiment" in said) is experiment and ("cargo check" in said) is unreached
    assert said.endswith("The last check found: p.")


@pytest.mark.parametrize(("kept", "outcome"), [({"f0"}, defer.FOLLOWED), (set(), defer.BLOCKING)])
def test_a_duplicate_follows_its_survivor_only_while_the_review_posts_it(
    tmp_path: Path, kept: set[str], outcome: str
) -> None:
    claim = {"id": "f1", "ground": "duplicate", "reason": "same as f0"}
    made = defer.decide(claim, finding() | {"id": "f1"}, tmp_path, [], kept, "f0", no_bench)
    assert made["outcome"] == outcome


def dup(id: str, ground: str = "duplicate", outcome: str = defer.BLOCKING) -> dict[str, Any]:
    return {"id": id, "ground": ground, "outcome": outcome, "proof": "p", "finding": {}}


def test_a_duplicate_of_another_deferred_finding_follows_it_instead_of_being_posted() -> None:
    made = [dup("a"), dup("b", "unreached"), dup("c"), dup("d"), dup("e"), dup("f")]
    # a repeats b, which is posted; c repeats d, which repeats b; e and f repeat each other.
    defer.follow_survivors(made, {"a": "b", "c": "d", "d": "b", "e": "f", "f": "e"})
    assert [(o["id"], o["outcome"], o.get("survivor")) for o in made] == [
        ("a", defer.FOLLOWED, "b"),
        ("b", defer.BLOCKING, None),
        ("c", defer.FOLLOWED, "d"),
        ("d", defer.FOLLOWED, "b"),
        ("e", defer.BLOCKING, None),
        ("f", defer.BLOCKING, None),
    ]


RENAMED = """diff --git a/old/n.py b/src/n.py
similarity index 90%
rename from old/n.py
rename to src/n.py
--- a/old/n.py
+++ b/src/n.py
@@ -1,2 +1,3 @@
 first = 1
+added = 2
 last = powers(dust)
"""


@pytest.mark.parametrize(
    ("given", "placed"),
    [
        # A path the pull request renamed since takes its name at the head, its line found by
        # its quote.
        ({"path": "n.py", "line": 9}, {"path": "src/n.py", "line": 3}),
        ({"path": "src/n.py", "line": 3}, {"path": "src/n.py", "line": 3}),
        # A quote no line of the head carries puts the finding on its whole file.
        ({"path": "src/n.py", "line": 3, "quote": "gone()"}, {"path": "src/n.py", "line": 3}),
    ],
)
def test_a_deferred_finding_is_placed_on_the_head(
    tmp_path: Path, given: dict[str, Any], placed: dict[str, Any]
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "n.py").write_text("first = 1\nadded = 2\nlast = powers(dust)\n")
    finding = {"id": "f1", "side": "RIGHT", "quote": "last = powers(dust)"} | given
    made = defer.place(finding, tmp_path, RENAMED)
    assert {k: made[k] for k in placed} == placed
    assert made.get(defer.WHOLE_FILE, False) is (given.get("quote") == "gone()")


def test_a_ground_on_a_finding_without_a_line_is_blocking(tmp_path: Path) -> None:
    claim = {
        "id": "f1",
        "ground": "unreached",
        "via": "expect",
        "evidence": "a.rs:1",
        "live_when": "x",
        "reason": "r",
    }
    pr = {"id": "f1", "scope": "pr", "body": "b", "category": "correctness"}
    made = defer.decide(claim, pr, tmp_path, [], set(), None, no_bench)
    assert made["outcome"] == defer.BLOCKING and "names no line" in made["proof"]

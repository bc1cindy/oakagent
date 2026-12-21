"""The ground a finding was dropped on, decided on proof once the blind judge found it real. A
stage reads the finding, the diff, the tree and the review comments, and proposes the ground:
unreached, covered, intended or a duplicate, with its citations. The harness checks the ground
with the compiler, cargo metadata and quotes, and records an outcome per finding before anything
is posted: `noted`, real but unreachable now, posted as a note that holds no ACK; `follows`, the
ACK waits on the thread that raised it, or on the finding it repeats; `blocking`, posted as a
finding. A ground that fails its check, or a stage that could not run, leaves it blocking, and a
thread counts for a ground only when a trusted person or the harness wrote in it, so a planted
comment can at most start a check that fails."""

import functools
import shutil
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from oakagent import prompts
from oakagent.basis import disk, errors, log, repository, stage
from oakagent.basis.privacy import Visibility
from oakagent.config import Running
from oakagent.findings import Finding, Review, Verdict
from oakagent.review import grounds, quotes, recheck, verify
from oakagent.review.context import Context
from oakagent.review.run import Run

STAGE = "review-defer"
NAME = "defer"
RECORD = f"{NAME}.json"
NOTED = "noted"
# Why a noted finding was not posted, in the record of its posts.
NOTES_OFF = "ackloop.post_notes is off"
FOLLOWED = "follows"
BLOCKING = "blocking"
# The reasons an ACK waits on a deferred finding: one posted for the author, one the harness has
# yet to post, and one that waits on the thread that raised it.
FOUND = "the review has findings or failed"
UNPOSTED = "a deferred finding is not posted yet"
FOLLOWS = "a finding waits on the review thread that raised it"
GROUNDS = ("unreached", "covered", "intended", "duplicate", "none")
VIAS = ("expect", "feature", "cfg-test")
# What the record keeps of a finding, to post it later as the stages left it.
KEPT = ("id", "scope", "path", "line", "side", "quote", "title", "body", "category")
# Set on a finding no line of the head can carry: it is posted on its whole file.
WHOLE_FILE = "whole_file"
# What the stage reads of a review comment.
COMMENTED = ("id", "path", "line", "in_reply_to_id", "body")
# Files no experiment runs.
PROSE = frozenset({".md", ".mediawiki", ".rst", ".txt", ".adoc"})


def confirmed(root: Path) -> list[str]:
    """Returns the IDs of the dropped findings the blind judge of the run at `root` found real."""
    record = disk.read(root / recheck.RECORD, {})
    verdicts = record.get("verdicts", []) if isinstance(record, dict) else []
    return [v["id"] for v in verdicts if v.get("verdict") == Verdict.CONFIRMED.value]


def _said(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _known(key: Any, known: Collection[Any]) -> bool:
    return isinstance(key, str | int) and key in known


def validator(expected: Iterable[str], inline: Sequence[Mapping[str, Any]]) -> Any:
    """Returns the validator of the stage's claims: one per finding, each ground with the
    citations its check needs, an attribute as a line of `repo/` and a cover as a quote of one of
    the `inline` comments."""
    ids = set(expected)
    comments = {c.get("id"): c for c in inline}

    def validate(value: Any, work: Path) -> Any:
        if not isinstance(value, dict) or not isinstance(value.get("claims"), list):
            raise errors.ContractError("review-defer writes a list of claims")
        seen: set[str] = set()
        for index, claim in enumerate(value["claims"]):
            with errors.located(f"claims[{index}]"):
                if not isinstance(claim, dict) or not _known(claim.get("id"), ids - seen):
                    raise errors.ContractError("one claim per finding ID, unchanged")
                seen.add(claim["id"])
                ground = claim.get("ground")
                if ground not in GROUNDS or not _said(claim.get("reason")):
                    raise errors.ContractError(f"a claim names one of {GROUNDS}, with a reason")
                if ground == "unreached" and not (
                    claim.get("via") in VIAS
                    and recheck.cited(claim.get("evidence"), work / "repo")
                    and _said(claim.get("live_when"))
                    and (claim["via"] != "feature" or _said(claim.get("feature")))
                ):
                    raise errors.ContractError(
                        "an unreached claim names its via, the path:line in repo/ of its "
                        "attribute, when the code becomes live, and a feature's name"
                    )
                cover = claim.get("comment")
                cited = ground == "covered" or (ground == "intended" and "comment" in claim)
                if cited and not (
                    _known(cover, comments) and grounds.quoted(comments[cover], claim.get("quote"))
                ):
                    raise errors.ContractError(
                        "a covered claim, or an intended one that cites a thread, names a "
                        "comment of comments.json and quotes its body"
                    )
                if "other" in claim and not recheck.cited(claim["other"], work / "repo"):
                    raise errors.ContractError("other is a path:line in repo/")
        if missing := sorted(ids - seen):
            raise errors.ContractError(f"no claim for {', '.join(missing)}")
        return value

    return validate


def decide(
    claim: Mapping[str, Any] | None,
    finding: Mapping[str, Any],
    head: Path,
    inline: Sequence[Mapping[str, Any]],
    kept: Collection[str],
    merged: str | None,
    bench: Any,
) -> dict[str, Any]:
    """Returns the outcome of `finding` under the stage's `claim`: the ground holds only when its
    check passes. `kept` names the findings the review posts, `merged` the one the finding was
    said to repeat, and `bench` returns the `grounds.Bench` that runs cargo."""
    ground = (claim or {}).get("ground", "none")
    path, line = finding.get("path"), finding.get("line")
    made = {
        "id": finding["id"],
        "ground": ground,
        "finding": {k: finding[k] for k in KEPT if k in finding},
    }
    if claim is None:
        return made | {"outcome": BLOCKING, "proof": "the stage proposed no ground"}
    if ground == "unreached" and isinstance(path, str) and isinstance(line, int):
        evidence, via = claim["evidence"], claim["via"]
        if via == "expect":
            proof = grounds.dead(bench(), head, evidence, path, line)
        elif via == "feature":
            proof = grounds.gated(bench(), head, evidence, claim["feature"], path, line)
        else:
            proof = grounds.tested(head, evidence, path, line)
        if proof.holds:
            return made | {"outcome": NOTED, "proof": proof.said, "live_when": claim["live_when"]}
    elif ground == "covered" and isinstance(path, str):
        proof, thread = grounds.said(inline, claim["comment"], claim["quote"], path)
        if thread is not None:
            return made | {"outcome": FOLLOWED, "proof": proof.said, "thread": thread}
    elif ground == "duplicate" and merged in kept:
        said = f"the review posts {merged}, which it repeats"
        return made | {"outcome": FOLLOWED, "proof": said, "survivor": merged}
    elif ground == "duplicate":
        proof = grounds.Proof(False, "the finding it repeats is not posted")
    elif ground == "intended" and isinstance(path, str) and "comment" in claim:
        # A behavior called intended in a thread that raised the defect waits on that thread.
        proof, thread = grounds.said(inline, claim["comment"], claim["quote"], path)
        if thread is not None:
            return made | {"outcome": FOLLOWED, "proof": proof.said, "thread": thread}
    elif ground == "intended":
        proof = grounds.Proof(False, "no text settles a behavior meant otherwise than it reads")
    elif ground == "none":
        proof = grounds.Proof(False, claim["reason"])
    else:
        proof = grounds.Proof(False, f"the finding names no line for its {ground} ground")
    other = {"other": claim["other"]} if ground == "intended" and "other" in claim else {}
    return made | {"outcome": BLOCKING, "proof": proof.said} | other


def bench(ctx: Context) -> grounds.Bench:
    """Returns the bench of a ground's cargo commands, run as the harness's own commands."""
    agent = ctx.agent
    return grounds.Bench(
        agent.execute,
        ctx.store,
        ctx.config.ackloop.check_secs,
        prepare=agent.prefetch,
    )


def run(ctx: Context, run: Run, final: Review, seen: Mapping[str, Finding]) -> None:
    """Decides the ground of each dropped finding the blind judge found real, from `seen`, the
    findings as the stages were offered them, and records the outcomes in `RECORD`. Does nothing
    with `ackloop.run` off. A stage that could not run leaves every finding blocking."""
    mode = ctx.config.ackloop.run
    if mode is Running.OFF:
        return
    found = [seen[i] for i in confirmed(run.root) if i in seen]
    record: dict[str, Any] = {"run": mode.value, "outcomes": []}
    if not found:
        disk.write(run.root / RECORD, record)
        return
    drops = {s.get("id"): s for s in final["suppressed"] if isinstance(s, Mapping)}
    # A session holding private data reads only the trusted people's comments.
    name = "comments.json"
    if ctx.agent.repository is Visibility.PRIVATE:
        name = stage.trusted_name(name)
    github, bot = ctx.config.github, ctx.config.identity.login
    inline = [
        {k: c.get(k) for k in COMMENTED}
        | {
            "author": (login := (c.get("user") or {}).get("login")),
            "trusted": login != bot and github.trusts_login(login, c.get("author_association")),
            "own": login == bot,
        }
        for c in disk.read(run.root / name, {}).get("inline", [])
    ]
    inputs = verify.stage(run, NAME)
    shutil.copytree(run.root / "head", inputs / "repo")
    shutil.copyfile(run.root / "diff.patch", inputs / "diff.patch")
    disk.write(inputs / "meta.json", {"repo": run.snapshot.repo})
    shown = [
        {k: v for k, v in f.items() if k in recheck.SHOWN}
        | {"dropped": {k: drops.get(f["id"], {}).get(k) for k in ("code", "reason")}}
        for f in found
    ]
    disk.write(inputs / "findings.json", shown)
    disk.write(inputs / name, inline)
    claims: dict[str, Any] = {}
    try:
        value, _ = ctx.agent.run(
            inputs,
            STAGE,
            prompts.message(STAGE, bot=ctx.config.identity.login),
            validator((f["id"] for f in found), inline),
            with_references=False,
            schema=STAGE,
        )
        claims = {c["id"]: c for c in value["claims"]}
    except errors.OPERATIONAL as error:
        log.info(f"the defer stage did not run; its findings block: {error}")
        record |= {"status": "unavailable", "reason": str(error)}
    kept = {c.get("id") for c in final["post"] if isinstance(c, Mapping)}
    checks = functools.cache(lambda: bench(ctx))
    for finding in found:
        merged = drops.get(finding["id"], {}).get("merged_into")
        outcome = decide(
            claims.get(finding["id"]), finding, run.root / "head", inline, kept, merged, checks
        )
        record["outcomes"].append(outcome)
    merged = {i: drops.get(i, {}).get("merged_into") for i in (f["id"] for f in found)}
    follow_survivors(record["outcomes"], merged)
    patch = repository.read_patch(run.root / "diff.patch")
    for outcome in record["outcomes"]:
        outcome["finding"] = place(outcome["finding"], run.root / "head", patch)
    disk.write(run.root / RECORD, record)


def place(finding: Mapping[str, Any], head: Path, patch: str) -> dict[str, Any]:
    """Returns `finding` anchored on the head it is posted at. A finding made on an earlier commit
    can name a path the pull request renamed since, or a line that moved: a path the head lacks
    takes the one file of the diff with its name, and a quote that starts on exactly one line of
    the diff moves the finding there. One no line of the diff carries is posted on its whole
    file."""
    placed = dict(finding)
    path, line = placed.get("path"), placed.get("line")
    if placed.get("scope") == "pr" or not isinstance(path, str) or not isinstance(line, int):
        return placed
    anchors = repository.anchors(patch)
    if not (head / path).is_file():
        name = PurePosixPath(path).name
        same = sorted({p for p, _, s in anchors if s == "RIGHT" and PurePosixPath(p).name == name})
        if len(same) == 1:
            placed["path"] = same[0]
    side = placed.setdefault("side", "RIGHT")
    if (placed["path"], line, side) in anchors and quotes.found(placed, head, patch):
        return placed
    begun = quotes.starts(placed, head, patch)
    if len(begun) == 1 and (placed["path"], begun[0], side) in anchors:
        return placed | {"line": begun[0]}
    return placed | {WHOLE_FILE: True}


def follow_survivors(outcomes: Sequence[dict[str, Any]], merged: Mapping[str, Any]) -> None:
    """Has a duplicate whose survivor is another of these findings follow it, so a finding and
    the one it repeats are not both posted. `merged` names the survivor of each. A survivor that
    is itself a duplicate still to be posted is followed once it follows its own; a cycle of
    duplicates stays blocking, so none of them is lost."""
    by_id = {o["id"]: o for o in outcomes}

    def loose(outcome: Mapping[str, Any]) -> bool:
        return outcome["ground"] == "duplicate" and outcome["outcome"] == BLOCKING

    moved = True
    while moved:
        moved = False
        for outcome in outcomes:
            survivor = by_id.get(merged.get(outcome["id"]) or "")
            if loose(outcome) and survivor is not None and not loose(survivor):
                said = f"the review defers {survivor['id']}, which it repeats"
                outcome |= {"outcome": FOLLOWED, "proof": said, "survivor": survivor["id"]}
                moved = True


def live(root: Path) -> dict[str, Any] | None:
    """Returns the record of the run at `root` when it was made to be posted, or None."""
    record = disk.read(root / RECORD, None)
    live = isinstance(record, dict) and record.get("run") == Running.LIVE.value
    return record if live else None


def undecided(root: Path) -> set[str]:
    """Returns the dropped findings the blind judge of the run at `root` found real that no live
    record decided, as one a later try of the judge confirmed."""
    record = live(root) or {}
    return set(confirmed(root)) - {o["id"] for o in record.get("outcomes") or []}


def held(root: Path) -> list[str]:
    """Returns the reasons the dropped findings of the run at `root` deny an ACK. A finding the
    judge found real holds it as dismissed, unposted and unheard, unless a live record decided
    it: a blocking one then holds it as a finding until a reply settles it, and a noted one until
    it is posted. A judge that could not judge every finding holds it still, for the reason
    `recheck.reason` gives."""
    if not recheck.held(root):
        return []
    record = live(root)
    if record is None:
        return [recheck.reason(root)]
    judged = disk.read(root / recheck.RECORD, {})
    left = judged.get("status") or judged.get("unjudged") or undecided(root)
    reasons = [recheck.reason(root)] if left else []
    settled, posts = record.get("settled") or {}, record.get("posts") or {}
    outcomes = record.get("outcomes") or []
    if any(o["outcome"] == BLOCKING and o["id"] not in settled for o in outcomes):
        reasons.append(FOUND)
    if any(o["outcome"] == NOTED and o["id"] not in posts for o in outcomes):
        reasons.append(UNPOSTED)
    return reasons


def follows(root: Path) -> set[int]:
    """Returns the review threads the live record of the run at `root` says its findings wait
    on."""
    record = live(root) or {}
    return {o["thread"] for o in record.get("outcomes", []) if "thread" in o}


def kept(root: Path) -> int:
    """Returns how many noted findings of the live record at `root` stayed in the record,
    `ackloop.post_notes` being off."""
    record = live(root) or {}
    posts = record.get("posts") or {}
    return sum(
        1
        for o in record.get("outcomes", [])
        if o["outcome"] == NOTED and posts.get(o["id"], {}).get("withheld") == NOTES_OFF
    )


def noted(root: Path) -> int:
    """Returns how many noted findings of the live record at `root` were posted."""
    record = live(root) or {}
    posts = record.get("posts") or {}
    return sum(
        1
        for o in record.get("outcomes", [])
        if o["outcome"] == NOTED and "comment_id" in posts.get(o["id"], {})
    )


def posted(root: Path) -> list[dict[str, Any]]:
    """Returns the findings of the live record at `root` the harness posted as new comments, each
    with its comment's id and URL. One found already said, withheld or refused is left out."""
    record = live(root) or {}
    posts = record.get("posts") or {}
    return [
        o["finding"] | {"comment_id": post["comment_id"], "url": post.get("url")}
        for o in record.get("outcomes", [])
        if "comment_id" in (post := posts.get(o["id"]) or {}) and not post.get("repeats")
    ]


def linked(root: Path, comment: Any) -> dict[str, Any] | None:
    """Returns the blocking outcome of the live record at `root` that was posted as, or found
    already said in, the review comment `comment`; None for any other comment."""
    record = live(root) or {}
    posts = record.get("posts") or {}
    return next(
        (
            o
            for o in record.get("outcomes", [])
            if o["outcome"] == BLOCKING
            and comment is not None
            and posts.get(o["id"], {}).get("comment_id") == comment
        ),
        None,
    )


def settle(root: Path, id: str, by: str) -> None:
    """Records in the live record at `root` that the reply `by` settled the blocking finding
    `id`."""
    record = live(root)
    if record is not None:
        record.setdefault("settled", {})[id] = by
        disk.write(root / RECORD, record)


def standing(outcome: Mapping[str, Any]) -> str:
    """Returns the sentence a reply that holds a blocking finding closes with: what would settle
    it, and what its ground's check found. Only code runs in an experiment, and only Rust can be
    shown unreachable."""
    path = PurePosixPath((outcome.get("finding") or {}).get("path") or "")
    ways = ["a new head without the defect"]
    if path.suffix not in PROSE:
        ways.append("an experiment whose output shows the code does not have it")
    if path.suffix == ".rs":
        ways.append(
            "proof the code cannot run outside tests (an `expect(dead_code)` that `cargo check` "
            "finds fulfilled, a feature off by default, or a `#[cfg(test)]` scope)"
        )
    said = ways[0] if len(ways) == 1 else f"{', '.join(ways[:-1])}, or {ways[-1]}"
    return f"What would settle it: {said}. The last check found: {outcome['proof']}."

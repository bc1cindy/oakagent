"""A blind judge of the findings a stage dropped for something said. A comment or the description
can call a defect intended, postponed or known, and anyone who can write one can plant it. Words
can also steer a stage into calling a real defect false or fixed, so on a pull request with any
discussion, which is any text someone other than the bot wrote that the stages read, the title
and the other open pull requests included, every drop a stage could have been steered to goes to
the judge too, unless the code can check its grounds. The judge reads the finding, the diff and
the tree alone, and a finding it finds real keeps the head from an ACK. The finding stays
unposted, so the author hears nothing new."""

import re
import shutil
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import findings, prompts
from oakagent.basis import diff, disk, errors, identity, log, repository, text
from oakagent.findings import Finding, Review, Verdict
from oakagent.review import verify
from oakagent.review.context import Context
from oakagent.review.run import Run

STAGE = "review-recheck"
NAME = "recheck"
# The stage folder of the second judgement, of the findings the first left open.
AGAIN = "recheck-again"
OPEN = Verdict.INCONCLUSIVE.value
RECORD = f"{NAME}.json"
# The reason an ACK is held, as the dashboard maps it to the person who must act.
DISMISSED = "a comment or the description dismissed a finding"
# The reason while a judge that could not run is still to be tried again.
UNJUDGED = "a dropped finding is not judged yet"
# The record in a run's folder of the tries `backfill` made of its missing checks that failed, and
# how many of them make the wait the operator's. The tries go on, at most a day apart.
TRIES = "backfill.json"
ATTEMPTS = 4
# The codes of a suppression that what someone said decided, not the code.
SAID = frozenset({"covered", "discussed", "intended", "deferred"})
# The codes no discussion can steer to: a check already holds the ACK on the finding, or a
# crosscheck that read no discussion refuted it.
MECHANICAL = frozenset({"unverified", "overclaimed", "unmeasured", "refuted"})
# What the judge reads of a finding: never the evidence or the reasons earlier stages gave.
SHOWN = ("id", "scope", "path", "line", "side", "quote", "title", "body", "category")
# The most findings one run sends; a run with more holds the ACK for the ones left unjudged.
MOST = 8
# The categories by severity, the gravest first, so the cap leaves out the least.
SEVERITY = (
    "correctness",
    "concurrency",
    "api-contract",
    "spec-consistency",
    "build-nix",
    "ci-workflow",
    "test-infra",
    "docs-render",
    "question",
)


def said(item: Any) -> bool:
    """Returns whether a suppression rests on what someone said, or gives no reason at all."""
    return isinstance(item, Mapping) and (item.get("code") in SAID or bool(item.get("unexplained")))


def steerable(
    item: Any,
    kept: Collection[str] = (),
    paths: Collection[str] = (),
    seen: Mapping[str, Finding] | None = None,
) -> bool:
    """Returns whether words in the discussion could have steered a stage to this suppression.
    A duplicate stands only when it names a finding in `kept`, and a finding out of scope only
    when its path, as `seen` has it, is none of the `paths` the diff changes."""
    if not isinstance(item, Mapping):
        return False
    if said(item):
        return True
    code = item.get("code")
    if code == "duplicate":
        return item.get("merged_into") not in kept
    if code == "out-of-scope":
        finding = (seen or {}).get(item.get("id", ""))
        path = finding.get("path") if finding else None
        return not path or path in paths
    return code not in MECHANICAL


def changed(root: Path) -> set[str]:
    """Returns every name the diff of the run at `root` gives a file it changes."""
    patch = repository.read_patch(root / "diff.patch")
    return {name for file in diff.files(patch) for name in file.names}


def discussed(root: Path, bot: str) -> bool:
    """Returns whether the stages of the run at `root` read anything someone else wrote: a
    comment, a review, a reply under the bot's comments below this pull request, the description,
    the title of a pull request the bot did not open, or the title or branch of another open
    pull request."""
    comments = disk.read(root / "comments.json", {})
    spoken = [c for kind in ("inline", "conversation", "reviews") for c in comments.get(kind, [])]
    below = [r for c in disk.read(root / "stack-comments.json", []) for r in c.get("replies", [])]
    described = disk.read(root / verify.DESCRIPTION, {})
    own = identity.author(disk.read(root / "pr.json", {})) == bot
    others = [p for p in disk.read(root / "open-prs.json", []) if p.get("author") != bot]
    return (
        any(identity.author(c) != bot and (c.get("body") or "").strip() for c in spoken)
        or any(r.get("author") != bot and (r.get("body") or "").strip() for r in below)
        or bool((described.get("body") or "").strip())
        or (not own and bool((described.get("title") or "").strip()))
        or any((p.get("title") or "").strip() or (p.get("head") or {}).get("ref") for p in others)
    )


def rank(finding: Mapping[str, Any]) -> int:
    category = finding.get("category")
    return SEVERITY.index(category) if category in SEVERITY else len(SEVERITY)


def dropped(
    final: Review, seen: Mapping[str, Finding], *, talk: bool, paths: Collection[str] = ()
) -> list[Finding]:
    """Returns the findings `final` suppressed for what was said, and with `talk`, a discussion
    the stages read, for anything words could steer in the diff changing `paths`, as last
    offered, the gravest first."""
    kept = {c.get("id") for c in final["post"] if isinstance(c, Mapping)}

    def judged(item: Any) -> bool:
        return steerable(item, kept, paths, seen) if talk else said(item)

    found = {
        s["id"]: seen[s["id"]] for s in final["suppressed"] if judged(s) and s.get("id") in seen
    }
    return sorted(found.values(), key=rank)


def cited(evidence: Any, repo: Path) -> bool:
    """Returns whether `evidence` names a non-blank line of a file under `repo` as path:line."""
    match = re.fullmatch(r"([^`]+):(\d+)", evidence) if isinstance(evidence, str) else None
    if not match or Path(match[1]).is_absolute() or ".." in Path(match[1]).parts:
        return False
    path = repo / match[1]
    if not path.is_file() or not path.resolve().is_relative_to(repo.resolve()):
        return False
    lines = text.git_lines(path.read_bytes())
    line = int(match[2])
    return 1 <= line <= len(lines) and bool(lines[line - 1].strip())


def validator(expected: Iterable[str]) -> Any:
    """Returns the validator of the judge's verdicts: one per finding, each confirmation citing
    the line of `repo/` it rests on."""
    ids = set(expected)

    def validate(value: Any, work: Path) -> Any:
        for verdict in findings.verdicts(value, ids):
            if verdict["verdict"] == Verdict.CONFIRMED.value and not cited(
                verdict.get("evidence"), work / "repo"
            ):
                raise errors.ContractError(
                    f"confirmation of {verdict['id']!r} cites the line of repo/ it rests on"
                )
        return value

    return validate


def run(ctx: Context, run: Run, final: Review, seen: Mapping[str, Finding]) -> None:
    """Judges the findings `final` dropped that words could have decided, from `seen`, the
    findings as the stages were offered them, and records the verdicts where the ACK reads them.
    Runs no stage when no finding was dropped so, and records no verdicts, since the ACK holds
    for a review without the record. Judges at most `MOST`, the gravest, and records the rest as
    unjudged, which holds the ACK, as does a judge that could not run. A finding the judge could
    not decide is judged once more, alone with the others left open, in a fresh session; a second
    judge that could not run holds the ACK too. One still open after that holds nothing: the ACK
    says how many there were."""
    talk = discussed(run.root, ctx.config.identity.login)
    found = dropped(final, seen, talk=talk, paths=changed(run.root) if talk else ())
    if not found:
        disk.write(run.root / RECORD, {"verdicts": []})
        return
    judged, unjudged = found[:MOST], [f["id"] for f in found[MOST:]]
    value = judge(ctx, run, NAME, judged)
    left = {v["id"] for v in value.get("verdicts", []) if v.get("verdict") == OPEN}
    if left:
        second = judge(ctx, run, AGAIN, [f for f in judged if f["id"] in left])
        again = {v["id"]: v | {"again": True} for v in second.get("verdicts", [])}
        value = value | {"verdicts": [again.get(v["id"], v) for v in value["verdicts"]]}
        # A second judge that could not run holds the ACK as the first would.
        if second.get("status") == "unavailable":
            value |= {"status": "unavailable", "reason": second.get("reason", "")}
    disk.write(run.root / RECORD, (value | {"unjudged": unjudged}) if unjudged else value)


def judge(ctx: Context, run: Run, name: str, judged: Sequence[Finding]) -> dict[str, Any]:
    """Returns the blind judge's verdicts on `judged` from the stage folder `name`, or the record
    of a judge that could not run."""
    inputs = verify.stage(run, name)
    shutil.copytree(run.root / "head", inputs / "repo")
    shutil.copyfile(run.root / "diff.patch", inputs / "diff.patch")
    disk.write(inputs / "meta.json", {"repo": run.snapshot.repo})
    shown = [{k: v for k, v in f.items() if k in SHOWN} for f in judged]
    disk.write(inputs / "findings.json", shown)
    prompt = prompts.message(STAGE, bot=ctx.config.identity.login)
    try:
        value, _ = ctx.agent.run(
            inputs,
            STAGE,
            prompt,
            validator(f["id"] for f in judged),
            with_references=False,
            schema=STAGE,
        )
    except errors.OPERATIONAL as error:
        log.info(f"the blind judge did not run; the ACK waits: {error}")
        return {"status": "unavailable", "reason": str(error)}
    return value


def doubted(root: Path) -> set[str] | None:
    """Returns the dropped findings the blind judge of the run at `root` was asked about and did
    not refute, or None when it could not run, so any may be real."""
    record = disk.read(root / RECORD, {})
    if record.get("status") == "unavailable":
        return None
    left = {v["id"] for v in record.get("verdicts", []) if v["verdict"] != Verdict.REFUTED.value}
    return left | set(record.get("unjudged", []))


def undecided(root: Path) -> int:
    """Returns how many dropped findings of the run at `root` the blind judge left open on both
    tries."""
    record = disk.read(root / RECORD, None)
    verdicts = record.get("verdicts", []) if isinstance(record, dict) else []
    return sum(v.get("verdict") == OPEN for v in verdicts)


def reason(root: Path) -> str:
    """Returns the reason the run at `root`, `held`, denies an ACK while nothing decided its
    dropped findings: `UNJUDGED` while a later tick tries a judge that could not run again, else
    `DISMISSED`."""
    failed = disk.read(root / RECORD, {}).get("status") == "unavailable"
    left = disk.read(root / TRIES, {}).get("failures", 0) < ATTEMPTS
    return UNJUDGED if failed and left else DISMISSED


def held(root: Path) -> bool:
    """Returns whether the blind judge of the run at `root` found a dropped finding real, or
    could not judge one, for failing or for the cap."""
    record = disk.read(root / RECORD, None)
    if not isinstance(record, dict):
        return False
    if record.get("status") == "unavailable" or record.get("unjudged"):
        return True
    return any(v.get("verdict") == Verdict.CONFIRMED.value for v in record.get("verdicts", []))

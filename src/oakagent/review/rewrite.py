"""A new wording and anchor for a confirmed defect dropped only for how or where it was said, or
for a number not measured as stated, quote-checked and verified again. A rewording dropped again
only for its wording gets a second and last round that may only remove or narrow the parts the new
objection names: a sentence added to a correct claim should not silence the defect, and a
rewording is never widened."""

import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from oakagent import findings, prompts
from oakagent.basis import disk, errors, log, repository
from oakagent.basis.privacy import Visibility
from oakagent.findings import Finding, Review
from oakagent.review import crosscheck, gate, questions, quotes, recheck, verify
from oakagent.review.context import Context
from oakagent.review.run import Run

STAGE = "review-rewrite"
SUFFIX = "-rewrite"
# Each round's suffix names its records, so the first round's records keep their names.
ROUNDS = (SUFFIX, SUFFIX + "-2")
ANCHOR = ("path", "line", "side", "quote")
# The second round's rule is said in the message rather than the contract, so the review recipe
# stays as it was.
AGAIN = (
    " Each candidate here is a rewording the verifier rejected again: rewritten.from is the "
    "original body, rewritten.objection the first objection, body the rewording and objection "
    "what is still unsupported in it. Only remove or narrow what the objection names: add no "
    "sentence, claim or title, and keep the anchor unless the objection is about where it "
    "points. A rewording longer than the one it replaces is refused."
)
REQUIRED = {"id", "body"}
CHANGED = REQUIRED | {"title", "path", "line", "side", "quote"}
# The prefix marks an objection to the title alone, which the rewrite answers with a title and
# nothing else.
TITLE = "title: "


def _objection(dropped: dict[str, Any]) -> str | None:
    """Returns the objection to a finding dropped only for how or where it was said, or None for a
    finding dropped for any other reason."""
    if dropped.get("cause") == gate.Cause.UNQUOTED.value:
        return quotes.UNPLACED
    return dropped.get("wording") or None


def run(
    ctx: Context,
    run: Run,
    final: Review,
    *,
    reads: Visibility = Visibility.PRIVATE,
    holds: Visibility = Visibility.PUBLIC,
) -> Review:
    """Runs at most two rounds, the second only narrowing a rewording dropped again for its
    wording. Verification read the originals. The rewrite of a chain holding private data holds
    that data too."""
    by_id, objections, titled = _objections(ctx, run, final)
    for suffix in ROUNDS:
        if not objections:
            break
        final, by_id, objections = _round(
            ctx, run, final, by_id, objections, titled, suffix, reads=reads, holds=holds
        )
        titled = {}
    return final


def _round(
    ctx: Context,
    run: Run,
    final: Review,
    by_id: dict[str, Any],
    objections: dict[str, str],
    titled: dict[str, str],
    suffix: str,
    *,
    reads: Visibility,
    holds: Visibility,
) -> tuple[Review, dict[str, Any], dict[str, str]]:
    """Runs one round. Returns the review after it, and the rewordings dropped again only for
    their wording, with the objection to each."""
    again = suffix != ROUNDS[0]
    by_id |= _counted(run, by_id, objections, ROUNDS[0] if again else "")
    inputs, eligible = _inputs(run, by_id, objections, holds, suffix.lstrip("-"))
    validator = _validator(run, inputs, by_id, objections, titled, eligible, again)
    message = prompts.message(STAGE, bot=ctx.config.identity.login) + (AGAIN if again else "")
    try:
        value, _ = ctx.agent.run(
            inputs, STAGE, message, validator, with_references=False, holds=holds, schema=STAGE
        )
    except errors.Error as error:
        log.info(f"rewrite unavailable; misworded findings stay suppressed: {error}")
        return retitle(final, {}, titled), {}, {}
    rewritten, retitled = _offered(value["rewrites"], by_id, objections, titled)
    if not rewritten and not retitled:
        return retitle(final, {}, titled), {}, {}
    offering = cast(Review, {"post": [*rewritten, *retitled], "suppressed": []})
    quoted = quotes.check(run, offering, suffix=suffix)
    try:
        # Only a finding whose quote was not placed never had its relevance weighed.
        weighed = {i for i, why in objections.items() if why != quotes.UNPLACED}
        checked = crosscheck.verified(ctx, run, quoted, suffix=suffix, reads=reads, weighed=weighed)
    except errors.Error as error:
        log.info(f"rewrite unverified; misworded findings stay suppressed: {error}")
        return retitle(final, {}, titled), {}, {}
    # A new title that is again unclear, or a title found unclear in a rewording, is left off.
    clear = [untitle(c) if c.get("title_objection") else c for c in checked["post"]]
    checked = {**checked, "post": clear}
    final = retitle(final, {c["id"]: c for c in checked["post"] if c["id"] in titled}, titled)
    checked = {**checked, "post": [c for c in checked["post"] if c["id"] not in titled]}
    reworded = {c["id"]: c for c in rewritten}
    misworded = {
        x["id"]: objection
        for x in checked["suppressed"]
        if (objection := _objection(x)) and x.get("id") in reworded
    }
    return (
        _merged(final, checked, rewritten, again),
        {i: reworded[i] for i in misworded},
        misworded,
    )


def _counted(
    run: Run, by_id: dict[str, Any], objections: dict[str, str], suffix: str
) -> dict[str, Any]:
    """Returns the candidates to rewrite that the verification `suffix` names weighed, each with
    the numbers it measured, so a rewording states no number it found wrong."""
    verdicts = disk.read(verify.recorded(run.root, suffix), {}).get("verdicts", [])
    return {
        i: by_id[i] | {"numeric_claims": gate.corrected(by_id[i], verdict)}
        for verdict in verdicts
        if (i := verdict["id"]) in objections
    }


def _objections(
    ctx: Context, run: Run, final: Review
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    """Returns the candidates by ID, the objection to each one to rewrite, and the candidates whose
    objection is to their title alone."""
    offered = disk.read(verify.offered(run.root), [])
    # A finding whose quote was not at its line never reached verification; it is offered as given.
    unplaced = disk.read(run.root / "quotes.json", {}).get("findings", [])
    by_id = {c["id"]: c for c in [*offered, *unplaced]}
    objections = {
        x["id"]: _objection(x)
        for x in final["suppressed"]
        if _objection(x)
        and x.get("id") in by_id
        and "rewrite" not in x
        and by_id[x["id"]].get("evidence", {}).get("kind") != "history"
    }
    # A posted finding whose title the verifier found unclear gets a new title, its body kept;
    # with retitling off, the objection is only recorded.
    titled = {
        c["id"]: TITLE + objection
        for c in final["post"]
        if (objection := c.get("title_objection"))
        and "rewritten" not in c
        and ctx.config.review.retitle
    }
    by_id |= {c["id"]: c for c in final["post"] if c["id"] in titled}
    return by_id, cast(dict[str, str], objections) | titled, titled


def _inputs(
    run: Run, by_id: dict[str, Any], objections: dict[str, str], holds: Visibility, name: str
) -> tuple[Path, list[Any]]:
    """Writes the stage's inputs. Returns their folder and the people a reworded question may
    ask."""
    inputs = verify.stage(run, name)
    disk.write(inputs / "meta.json", {"repo": run.snapshot.repo})
    shutil.copytree(run.root / "head", inputs / "repo")
    shutil.copyfile(run.root / "diff.patch", inputs / "diff.patch")
    verify.share(run.root / "evidence", inputs)
    disk.write(
        inputs / "candidates.json",
        [dict(by_id[i], objection=why) for i, why in objections.items()],
    )
    # A reworded question still asks someone the curator could ask, from the same list.
    asked = "ask-trusted.json" if holds is Visibility.PRIVATE else "ask.json"
    eligible = disk.read(run.root / asked, [])
    disk.write(inputs / "ask.json", eligible)
    return inputs, eligible


def _validator(
    run: Run,
    inputs: Path,
    by_id: dict[str, Any],
    objections: dict[str, str],
    titled: dict[str, str],
    eligible: list[Any],
    again: bool = False,
) -> Callable[[Any, Path], Any]:
    """Returns a check of the stage's answer: one rewrite per objection at most, a title alone for
    a title objection, a second rewording only narrowing the first, and every rewording a valid
    finding anchored in the diff."""
    snapshot = run.snapshot
    pr = {"repo": snapshot.repo, "number": snapshot.number, "head_sha": snapshot.head}
    patch = repository.read_patch(inputs / "diff.patch")

    def validator(value: Any, work: Path) -> Any:
        rewrites = value.get("rewrites") if isinstance(value, dict) else None
        if not isinstance(rewrites, list):
            raise errors.ContractError("rewrite requires a rewrites array")
        seen: set[str] = set()
        for index, item in enumerate(rewrites):
            with errors.located(f"rewrites[{index}]"):
                if not isinstance(item, dict) or not REQUIRED <= set(item) <= CHANGED:
                    raise errors.ContractError(
                        "a rewrite names the candidate id and its new body, and may give a new "
                        "title, anchor (path, line, side) and quote"
                    )
                if item["id"] not in objections or item["id"] in seen:
                    raise errors.ContractError("unknown or repeated rewrite id")
                if not isinstance(item["body"], str) or not item["body"].strip():
                    raise errors.ContractError("a rewrite needs a nonempty body")
                if item["id"] in titled and (
                    set(item) != {"id", "body", "title"}
                    or item["body"] != by_id[item["id"]]["body"]
                ):
                    raise errors.ContractError(
                        f"{item['id']}'s objection is to its title alone: give a new title and the "
                        "body exactly as it was"
                    )
                if again and (widened := _widened(by_id[item["id"]], item, objections[item["id"]])):
                    raise errors.ContractError(
                        f"{item['id']} is a second rewording: it may only remove or narrow what "
                        f"its objection names, but {widened}"
                    )
                if findings.bare_docs(by_id[item["id"]] | item):
                    raise errors.ContractError(
                        f'{item["id"]}\'s title calls doc comments "docs"; say doc comment or '
                        "rustdoc"
                    )
                seen.add(item["id"])
        reworded = {"pr": pr, "post": [by_id[x["id"]] | x for x in rewrites], "suppressed": []}
        findings.validate(reworded, work, snapshot=snapshot)
        repository.validate_anchors(reworded, patch)
        questions.check_review(reworded["post"], eligible)
        return value

    return validator


def _sentences(text: str) -> int:
    return len([s for s in re.split(r"[.!?](?:\s|$)", text) if s.strip()])


def _widened(before: dict[str, Any], after: dict[str, Any], objection: str) -> str | None:
    """Returns how a second rewording says more than the rewording it replaces, or None."""
    if len(after["body"].split()) > len(before["body"].split()):
        return "its body is longer"
    if _sentences(after["body"]) > _sentences(before["body"]):
        return "it adds a sentence"
    if "title" in after and len(after["title"].split()) > len(before.get("title", "").split()):
        return "its title is longer"
    moved = any(k in after and after[k] != before.get(k) for k in ANCHOR)
    if moved and objection != quotes.UNPLACED:
        return "it moves the anchor"
    return None


def _offered(
    rewrites: list[dict[str, Any]],
    by_id: dict[str, Any],
    objections: dict[str, str],
    titled: dict[str, str],
) -> tuple[list[Any], list[Any]]:
    """Returns the rewordings, each recording the body it replaces (a second one under the first's
    record), and the new titles, each recording the title it replaces."""

    def record(base: dict[str, Any], objection: str) -> dict[str, Any]:
        replaced = {"from": base["body"], "objection": objection}
        return base["rewritten"] | {"again": replaced} if "rewritten" in base else replaced

    rewritten = [
        by_id[x["id"]] | x | {"rewritten": record(by_id[x["id"]], objections[x["id"]])}
        for x in rewrites
        if x["id"] not in titled
    ]
    retitled = [
        {k: v for k, v in by_id[x["id"]].items() if k != "title_objection"}
        | {"title": x["title"]}
        | {"retitled": {"from": by_id[x["id"]]["title"], "objection": titled[x["id"]]}}
        for x in rewrites
        if x["id"] in titled
    ]
    return rewritten, retitled


def _merged(final: Review, checked: dict[str, Any], rewritten: list[Any], again: bool) -> Review:
    """Returns the review with the verified rewordings posted. A suppressed finding whose rewording
    survived leaves the suppressed list; one whose rewording failed records it, why and the
    objection, a second rewording under the first's record."""
    survived = {c["id"] for c in checked["post"]}
    failed = {x["id"]: x for x in checked["suppressed"]}
    bodies = {c["id"]: c["body"] for c in rewritten}
    kept = []
    for x in final["suppressed"]:
        if x.get("id") in survived and _objection(x):
            continue
        if x.get("id") in failed and _objection(x):
            failure = failed[x["id"]]
            record = {"body": bodies[x["id"]], "reason": failure.get("reason")}
            if objection := _objection(failure):
                record["objection"] = objection
            x = dict(x, rewrite=x["rewrite"] | {"again": record} if again else record)
            # The rewrite placed the quote and the verifier then weighed the finding, so the
            # finding is dropped for the weighing's cause.
            if x.get("cause") == gate.Cause.UNQUOTED.value and failure.get("cause") != x["cause"]:
                weighed = {k: failure[k] for k in ("cause", "wording", "grounds") if k in failure}
                # A mechanical code would keep the finding from the blind judge.
                if failure.get("code") not in recheck.MECHANICAL:
                    weighed["code"] = failure.get("code")
                x = {k: v for k, v in x.items() if k != "elsewhere"} | weighed
        kept.append(x)
    return {**final, "suppressed": kept, "post": final["post"] + checked["post"]}


def untitle(finding: Finding) -> Finding:
    """Returns the finding without the title found unclear. Its verified body stands alone."""
    retitled = finding.get("retitled", {})
    untitled = {
        "from": retitled.get("from") or finding.get("title", ""),
        "objection": finding.get("title_objection") or retitled.get("objection", ""),
    }
    if retitled:
        untitled["proposed"] = finding.get("title", "")
    dropped = {"title", "title_objection", "retitled"}
    kept = {k: v for k, v in finding.items() if k not in dropped}
    return cast(Finding, kept | {"untitled": untitled})


def retitle(final: Review, verified: dict[str, Finding], titled: dict[str, str]) -> Review:
    """Gives each posted finding with an unclear title its verified new title, or no title. A new
    title the verifiers did not keep is never posted."""
    post = []
    for c in final["post"]:
        if c["id"] not in titled:
            post.append(c)
        elif c["id"] in verified:
            post.append(verified[c["id"]])
        else:
            post.append(untitle(c))
    return {**final, "post": post}

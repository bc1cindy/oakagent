"""The last step for a finding the review would otherwise hold back unsaid: one whose verification
was inconclusive, one it could not place on its line, and a confirmed defect it could not word.

The first two are verified once more, an unplaced one moved to the review body with its path and
quote. A verification still inconclusive is posted as a question with both verdicts' reasons, and a
confirmed defect left unworded is posted in a fixed form from its title, path, line and quote. A
form that breaks the review contract is not posted, so the finding stays held."""

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, cast

from oakagent import findings
from oakagent.basis import disk, errors, log
from oakagent.basis.privacy import Visibility
from oakagent.basis.text import flat
from oakagent.config import Running
from oakagent.findings import Finding, Review
from oakagent.review import crosscheck, gate, rewrite, verify
from oakagent.review.context import Context
from oakagent.review.run import Run

RECORD = "salvage.json"
SUFFIX = "-again"
OVERSAID = "its first wording said more than the code shows"
UNANCHORED = ("line", "side", "quote", "reanchored")


def unplaced(dropped: Mapping[str, Any]) -> bool:
    """Returns whether a finding was dropped only because its quote stands elsewhere in its file,
    so it was never weighed."""
    return dropped.get("cause") == gate.Cause.UNQUOTED.value and dropped.get("elsewhere", True)


def inconclusive(root: Path, *suffixes: str) -> dict[str, str]:
    """Returns the reason of each inconclusive verdict of a run's verifications, by finding ID."""
    return {
        v.get("id", ""): v.get("reason", "")
        for suffix in suffixes
        for v in (disk.read(verify.recorded(root, suffix), {}) or {}).get("verdicts", [])
        if v.get("verdict") == "inconclusive"
    }


def unsettled(root: Path) -> bool:
    """Returns whether an inconclusive verification of the run still holds a finding back unsaid.
    A finding this step verified again, or posted as a question, live, is settled. One whose
    rewording could not be verified is dropped as unverified too, and only the final review tells
    it from a new title that could not be."""
    suppressed = disk.read(root / "final.json", {}).get("suppressed", [])
    if any(
        isinstance(x, dict) and x.get("cause") == gate.Cause.UNVERIFIED.value for x in suppressed
    ):
        return True
    record = disk.read(root / RECORD, {})
    if record.get("run") != Running.LIVE.value:
        return bool(inconclusive(root, ""))
    return bool(set(inconclusive(root, "")) - set(record["settled"]) or record["held"])


def first(root: Path, finding: Finding, forms: Iterable[str]) -> Finding | None:
    """Returns `finding` with the first body of `forms` that meets the review contract, or None."""
    for body in forms:
        given = cast(Finding, {**finding, "body": body})
        try:
            findings.validate({"post": [given], "suppressed": []}, root)
        except errors.ContractError:
            continue
        return given
    return None


def quoted(finding: Mapping[str, Any]) -> str | None:
    """Returns the finding's quote on one line, or None when it has none or it cannot be a code
    span."""
    quote = flat(finding.get("quote"))
    return quote if quote and "`" not in quote else None


def placed(root: Path, finding: Finding) -> Finding | None:
    """Returns the unplaced finding as one on the whole pull request, its path and quote said in
    its body."""
    path, said = finding.get("path", ""), flat(finding["body"])
    moved = cast(Finding, {k: v for k, v in finding.items() if k not in UNANCHORED})
    moved["scope"] = "pr"
    forms = [f"In `{path}`, at `{quote}`: {said}"] if (quote := quoted(finding)) else []
    return first(root, moved, [*forms, f"In `{path}`: {said}"])


def worded(root: Path, finding: Finding, *, measured: bool = True) -> Finding | None:
    """Returns the confirmed defect in the fixed form of an unworded one: the title stays, and the
    body says where the defect is and what it reads. Returns None for one not `measured` as it
    said whose title may state the wrong number."""
    if not measured and findings.body_numbers(finding.get("title") or ""):
        return None
    path = finding.get("path", "")
    where = f"at line {finding['line']} of `{path}`" if "line" in finding else f"in `{path}`"
    quote = quoted(finding)
    forms = [f"Confirmed {where}, where it reads `{quote}`"] if quote else []
    return first(
        root, finding, [f"{f}; {OVERSAID}." for f in [*forms, f"Confirmed {where}", "Confirmed"]]
    )


def asked(root: Path, finding: Finding, reasons: Iterable[str]) -> Finding | None:
    """Returns the finding worded as a question, with the reasons of the verdicts that could not
    settle it when the contract allows them."""
    said = f"Is this right? {flat(finding['body'])}"
    why = "; then: ".join(flat(r) for r in reasons if r)
    forms = [f"{said}\nTwo verifications could not settle it: {why}"] if why else []
    return first(root, finding, [*forms, f"{said}\nTwo verifications could not settle it."])


def candidates(root: Path) -> dict[str, Finding]:
    """Returns the last text each finding was verified or quote-checked in, by ID: the unplaced
    ones, the originals, then each rewording round's."""
    found = {c["id"]: c for c in disk.read(root / "quotes.json", {}).get("findings", [])}
    for suffix in ("", *rewrite.ROUNDS):
        found |= {c["id"]: c for c in disk.read(verify.offered(root, suffix), [])}
    return {i: c for i, c in found.items() if c.get("evidence", {}).get("kind") != "history"}


def run(
    ctx: Context, run: Run, current: Review, *, reads: Visibility = Visibility.PRIVATE
) -> Review:
    """Returns the review with what it would hold back unsaid posted where it can be, live, or
    `current` unchanged with what would change recorded in `salvage.json`, dry. The step posts no
    more findings than a review may hold."""
    mode = ctx.config.ackloop.run
    if mode is Running.OFF:
        return current
    root = run.root
    by_id = candidates(root)
    doubted = inconclusive(root, "", *rewrite.ROUNDS)
    unquoted = {c["id"] for c in disk.read(root / "quotes.json", {}).get("findings", [])}
    again: list[Finding] = []
    for x in current["suppressed"]:
        if (i := x.get("id")) not in by_id:
            continue
        if x.get("cause") == gate.Cause.UNVERIFIED.value and i in doubted:
            again.append(by_id[i])
        elif unplaced(x) and i in unquoted and (moved := placed(root, by_id[i])):
            again.append(moved)
    checked: Review = {**current, "post": [], "suppressed": []}
    if again:
        try:
            given: Review = {**current, "post": again, "suppressed": []}
            checked = crosscheck.verified(ctx, run, given, suffix=SUFFIX, reads=reads)
        except errors.Error as error:
            log.info(f"verification unavailable again; held findings stay held: {error}")
            again = []
    retried = {c["id"] for c in again}
    by_id |= {c["id"]: c for c in again}
    prior = {x["id"]: x for x in current["suppressed"] if x.get("id") in retried}
    still = inconclusive(root, SUFFIX)
    post: list[Finding] = [*current["post"]]
    kinds: dict[str, str] = {}
    held: list[Any] = []

    def add(kind: str, finding: Finding | None, dropped: Mapping[str, Any]) -> None:
        if finding is None or len(post) >= findings.MAX_FINDINGS:
            held.append(dropped)
        else:
            post.append(finding)
            kinds[finding["id"]] = kind

    for c in checked["post"]:
        add("verified", c, prior[c["id"]])
    rest = [x for x in current["suppressed"] if x.get("id") not in retried]
    for x in checked["suppressed"]:
        if (i := x["id"]) in still:
            add("question", asked(root, by_id[i], [doubted.get(i, ""), still[i]]), x)
        else:
            rest.append(x)
    for x in rest:
        if x.get("wording") and (i := x.get("id")) in by_id:
            measured = x.get("cause") != gate.Cause.UNMEASURED.value
            add("worded", worded(root, by_id[i], measured=measured), x)
        else:
            held.append(x)
    unverified = {x.get("id") for x in held if x.get("cause") == gate.Cause.UNVERIFIED.value}
    disk.write(
        root / RECORD,
        {
            "run": mode.value,
            "retried": sorted(retried),
            "posted": kinds,
            "settled": sorted(retried - unverified),
            "held": sorted(retried & unverified),
        },
    )
    return {**current, "post": post, "suppressed": held} if mode is Running.LIVE else current

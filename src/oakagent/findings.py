"""Validation of the findings a review agent returns, and the merging of its samples."""

import enum
import hashlib
import re
from collections.abc import Collection, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast

from oakagent.basis import disk
from oakagent.basis.errors import ContractError, located
from oakagent.basis.text import digest, norm, similar
from oakagent.snapshot import Snapshot

# The most findings a review may keep, from all the samples' candidates together, and the most
# `review.max_findings_per_review` may ask one posted review to carry.
MAX_FINDINGS = 10
# The most findings one sample may propose, as its contract says.
SAMPLE_FINDINGS = 5
MAX_QUOTE = 300
CATEGORIES = frozenset(
    {
        "correctness",
        "api-contract",
        "concurrency",
        "build-nix",
        "ci-workflow",
        "docs-render",
        "spec-consistency",
        "test-infra",
        "question",
    }
)

EVIDENCE_KINDS = ("run", "grep", "compile", "doc", "schema", "history")

LITERAL_SUFFIX = r"(?:[iu](?:8|16|32|64|128|size)|f32|f64)"
INTEGER_SUFFIX = r"[iu](?:8|16|32|64|128|size)"


class Evidence(TypedDict):
    """The artifact a finding's claim rests on. `artifact` is a path relative to the folder the
    finding is validated in, and `sha256`, when given, must still match that file."""

    kind: str
    claim: str
    artifact: str
    sha256: NotRequired[str]


class Finding(TypedDict):
    """A validated finding with its ID; the stages add the optional fields."""

    id: str
    body: str
    category: str
    numeric_claims: list[dict[str, Any]]
    evidence: Evidence
    scope: NotRequired[str]
    path: NotRequired[str]
    line: NotRequired[int]
    side: NotRequired[str]
    quote: NotRequired[str]
    title: NotRequired[str]
    source_commit: NotRequired[str]
    sample: NotRequired[int]
    samples: NotRequired[list[int]]
    support: NotRequired[list[Evidence]]
    repro: NotRequired[dict[str, Any]]
    repro_refused: NotRequired[str]
    citations: NotRequired[list[dict[str, Any]]]
    citations_refused: NotRequired[list[str]]
    reference_refs: NotRequired[list[Any]]
    reanchored: NotRequired[dict[str, int]]
    rewritten: NotRequired[dict[str, str]]
    title_objection: NotRequired[str]
    retitled: NotRequired[dict[str, str]]
    untitled: NotRequired[dict[str, str]]
    asks: NotRequired[list[str]]


class Anchor(TypedDict):
    """The line an inline comment is posted at; `side` is `RIGHT` for the head and `LEFT` for the
    base."""

    path: str
    line: int
    side: str


def bare_docs(finding: Mapping[str, Any]) -> bool:
    """Returns whether a finding on Rust source calls its doc comments "docs", a word a reader
    here takes for the project's documents."""
    return str(finding.get("path", "")).endswith(".rs") and bool(
        re.search(r"\bdocs\b", str(finding.get("title", "")), re.IGNORECASE)
    )


def anchor(finding: Finding) -> Anchor:
    """Returns the anchor an inline finding is posted at. `validate` requires all three fields
    of an inline finding."""
    inline = cast(Mapping[str, Any], finding)
    return {"path": inline["path"], "line": inline["line"], "side": inline["side"]}


class PR(TypedDict):
    """The pull request a review result belongs to, at the head it reviewed."""

    repo: str
    number: int
    head_sha: str


class Review(TypedDict):
    """A review result: candidates, each stage's output and `final.json`."""

    post: list[Finding]
    suppressed: list[Any]
    pr: NotRequired[PR]
    commit_sha: NotRequired[str]
    samples_run: NotRequired[int]
    # One more sample reviewed only the parts the others named as not fully checked.
    gap_pass: NotRequired[bool]


class Verdict(enum.Enum):
    """A verifier's verdict on a candidate, by the value its reply carries."""

    CONFIRMED = "confirm"
    REFUTED = "dismiss"
    INCONCLUSIVE = "inconclusive"


def evidence_path(root: Path, relative: str) -> Path:
    """Resolves an evidence artifact inside `root`. Raises `ContractError` for an artifact that is
    missing, empty, outside `root` or a hard link, since a symlink, `..` or a second name for a
    file outside could otherwise cite any file."""
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or not disk.cited(path):
        raise ContractError(f"missing or external evidence artifact: {relative}")
    return path


def numeric_value(value: Any) -> Decimal:
    """Returns the quantity a numeric literal denotes, ignoring digit separators and type
    suffixes and reading explicit hexadecimal. Raises `ContractError` for a boolean, an object or a
    value that is not finite."""
    if type(value) not in (str, int, float):
        raise ContractError("numeric value must be a finite number, not a boolean or object")
    # Digit separators and type suffixes do not change the quantity.
    text = str(value).strip().replace("_", "")
    # A hex literal can only carry an integer suffix; "0x1f32" is a number, not 0x1 plus f32.
    suffix = INTEGER_SUFFIX if re.match(r"[-+]?0[xX]", text) else LITERAL_SUFFIX
    text = re.sub(suffix + "$", "", text)
    try:
        if re.fullmatch(r"[-+]?0[xX][0-9a-fA-F]+", text):
            number = Decimal(int(text, 16))
        else:
            number = Decimal(text)
    except (InvalidOperation, ValueError) as error:
        raise ContractError(
            f"invalid numeric value {text!r}: use a finite number (e.g. 32 or 0x1F); "
            "omit standard, algorithm and version identifiers from numeric_claims"
        ) from error
    if not number.is_finite():
        raise ContractError("numeric value must be finite")
    return number


# This pattern matches the number of a standard named by its series, as `RFC 9180`, `PEP-8` or
# `ISO8601`.
STANDARD = r"\b(?:RFC|PEP|BIP|EIP|ERC|ISO|IEEE)(?:[ \t]+|-)?\d+\b"


def body_numbers(body: str) -> list[str]:
    """Returns the quantities written in `body`, each of which needs a `numeric_claims` entry.
    Named references (commit IDs, numbers of standards such as RFCs and PEPs, pull request
    references, hex colours, line and section numbers, versions) are exempt. Code spans are
    not."""
    # A commit ID has at least one letter, so an all-digit code span stays a quantity.
    text = re.sub(r"`(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}`", "", body)
    text = re.sub(STANDARD, "", text, flags=re.I)
    # A pull request reference is exempt only when punctuation or the end follows it, so
    # "#3 times" stays a quantity.
    text = re.sub(r"(?<![\w&])#\d+(?=\s*[(),.;:]|\s*$)", "", text)
    # A hex colour is exempt only with six or eight digits, since a shorter "#888" may be a count.
    text = re.sub(r"(?<![\w&])#(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{6})(?!\w)", "", text)
    text = re.sub(
        r"\b(?:lines?|sections?|tables?|figures?)\s+\d+(?:\.\d+)*(?:\s*[-\u2013]\s*\d+(?:\.\d+)*)?\b",
        "",
        text,
        flags=re.I,
    )
    text = re.sub(r"\bv?\d+\.\d+\.\d+(?:[-+][\w.-]+)?\b", "", text)
    number = (
        r"(?<![\w./-])[-+]?(?:0[xX][0-9a-fA-F]+(?:_[0-9a-fA-F]+)*"
        r"|\d+(?:_\d+)*(?:\.\d+)?(?:[eE][-+]?\d+)?)"
        + "(?:"
        + LITERAL_SUFFIX
        + ")?"
        + r"(?![\w/-]|\.\d)"
    )
    return re.findall(r"(" + number + r")", text)


def verdicts(value: Any, expected: Collection[str]) -> list[dict[str, Any]]:
    """Returns a verifier's verdicts once each ID in `expected` has exactly one, with a reason.
    Raises `ContractError` otherwise."""
    if not isinstance(value, dict) or not isinstance(value.get("verdicts"), list):
        raise ContractError("verifier requires verdicts array")
    allowed = tuple(kind.value for kind in Verdict)
    seen: set[str] = set()
    for index, item in enumerate(value["verdicts"]):
        with located(f"verdicts[{index}]"):
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                raise ContractError("verdict requires an immutable string ID")
            if item["id"] not in expected:
                raise ContractError(f"unknown or repeated candidate ID {item['id']!r}: unknown")
            if item["id"] in seen:
                raise ContractError(f"unknown or repeated candidate ID {item['id']!r}: repeated")
            seen.add(item["id"])
            if item.get("verdict") not in allowed or not item.get("reason"):
                raise ContractError(
                    f"invalid verifier verdict: verdict is one of {', '.join(allowed)}, with a "
                    "reason"
                )
    if missing := sorted(set(expected) - seen):
        raise ContractError(f"verifier omitted candidates: {', '.join(missing)}")
    return value["verdicts"]


def validate(
    result: Any,
    root: Path,
    *,
    snapshot: Snapshot | None = None,
    commit: str | None = None,
    allowed: Collection[str] | None = None,
    most: int | None = MAX_FINDINGS,
) -> Review:
    """Returns `result` as a `Review` once it meets the review contract, or raises `ContractError`.
    Every evidence artifact must be a non-empty file under `root`. Given `snapshot`, the result
    names that head and its findings have unique IDs. Given `commit`, every finding is inline and
    quotes its line. Given `allowed`, no finding has an ID outside it. One error lists every
    undeclared quantity, so one repair can declare them all."""
    if not isinstance(result, dict) or not all(
        isinstance(result.get(key), list) for key in ("post", "suppressed")
    ):
        raise ContractError("review requires post and suppressed arrays")
    if most is not None and len(result["post"]) > most:
        raise ContractError(f"more than {most} findings: post has {len(result['post'])}")
    if commit and result.get("commit_sha") != commit:
        raise ContractError(
            f"candidate commit mismatch: commit_sha is {result.get('commit_sha')!r}, not {commit}"
        )
    if snapshot:
        pr = result.get("pr", {})
        if not isinstance(pr, dict):
            raise ContractError("invalid PR metadata")
        if (pr.get("head_sha"), pr.get("repo"), pr.get("number")) != (
            snapshot.head,
            snapshot.repo,
            snapshot.number,
        ):
            raise ContractError(
                f"review snapshot mismatch: pr is {pr!r:.200}, not repo {snapshot.repo}, number "
                f"{snapshot.number}, head_sha {snapshot.head}"
            )
    seen: set[str] = set()
    undeclared: list[str] = []
    for index, finding in enumerate(result["post"]):
        where = place(index, finding)
        with located(where):
            _validate_finding(finding, root, seen, undeclared, snapshot, commit, allowed, where)
    # Every undeclared quantity at once, so one repair can declare them all.
    if undeclared:
        raise ContractError(
            "each quantity needs a numeric_claims entry with claimed value and description "
            "(reference identifiers are not measurements); undeclared: " + "; ".join(undeclared)
        )
    return cast(Review, result)


def place(index: int, finding: Any) -> str:
    """Returns the finding's position in `post` for error messages, with its ID when it has one."""
    named = isinstance(finding, dict) and isinstance(finding.get("id"), str)
    return f"post[{index}]" + (f" (id {finding['id']!r})" if named else "")


def _validate_finding(
    finding: Any,
    root: Path,
    seen: set[str],
    undeclared: list[str],
    snapshot: Snapshot | None,
    commit: str | None,
    allowed: Collection[str] | None,
    where: str,
) -> None:
    if not isinstance(finding, dict):
        raise ContractError("invalid finding: expected an object")
    _validate_anchor(finding, commit)
    if snapshot or allowed is not None:
        if not isinstance(finding.get("id"), str):
            raise ContractError("missing finding ID")
        if finding["id"] in seen:
            raise ContractError("duplicate finding ID")
        seen.add(finding["id"])
    claims = finding.get("numeric_claims")
    if not isinstance(claims, list):
        raise ContractError("numeric_claims must be a list, empty when the text states no quantity")
    for index, claim in enumerate(claims):
        if not isinstance(claim, dict) or not claim.get("id") or "claimed" not in claim:
            given = ", ".join(map(repr, claim)) if isinstance(claim, dict) else repr(claim)
            raise ContractError(
                f'numeric_claims[{index}]: needs a nonempty "id" and "claimed"; got {given:.200}'
            )
    body, title = _validate_text(finding)
    _validate_claims(claims, body, title, undeclared, where)
    if finding.get("category") not in CATEGORIES:
        raise ContractError(
            f"missing or invalid category {finding.get('category')!r:.60}: one of "
            + ", ".join(sorted(CATEGORIES))
        )
    _validate_evidence(finding, root)
    if allowed is not None and finding.get("id") not in allowed:
        raise ContractError("stage introduced an unknown finding")


def _validate_anchor(finding: dict[str, Any], commit: str | None) -> None:
    """Raises `ContractError` unless the finding's anchor fits its scope.

    A finding on the whole pull request has no anchor, and a commit sample has no such findings.
    An inline finding names a relative path, a line and a side. It quotes its line when it has a
    quote at all, and always when it comes from a commit sample."""
    if finding.get("scope", "inline") not in ("inline", "pr"):
        raise ContractError(f"invalid finding scope {finding.get('scope')!r:.60}: inline or pr")
    if finding.get("scope") == "pr":
        if commit:
            raise ContractError("commit samples must use inline anchors")
        return
    path = finding.get("path")
    if (
        not isinstance(path, str)
        or not path
        or Path(path).is_absolute()
        or ".." in Path(path).parts
    ):
        raise ContractError(f"invalid anchor path {path!r:.200}: a relative path in the repository")
    line = finding.get("line")
    if type(line) is not int or line < 1 or finding.get("side") not in ("RIGHT", "LEFT"):
        raise ContractError(
            f"invalid anchor: line {line!r:.30} is a positive integer and side "
            f"{finding.get('side')!r:.30} is RIGHT or LEFT"
        )
    quote = finding.get("quote")
    if (quote is not None or commit) and (
        not isinstance(quote, str) or not quote.strip() or len(quote) > MAX_QUOTE
    ):
        raise ContractError(
            f"an inline finding quotes, in at most {MAX_QUOTE} characters, "
            "the code or text at its line word for word"
        )


def _validate_text(finding: dict[str, Any]) -> tuple[str, str | None]:
    """Returns the body and title once the body has at most two lines and the title is one line
    of at most 72 characters."""
    body = finding.get("body")
    if not isinstance(body, str) or not body.strip() or len(body.splitlines()) > 2:
        raise ContractError("invalid comment body: a nonempty string of at most two lines")
    title = finding.get("title")
    if title is not None and (
        not isinstance(title, str) or not title.strip() or "\n" in title or len(title) > 72
    ):
        raise ContractError("a title is one line of at most 72 characters")
    return body, title


def _validate_claims(
    claims: list[dict[str, Any]],
    body: str,
    title: str | None,
    undeclared: list[str],
    where: str,
) -> None:
    """Raises `ContractError` unless each claim has a unique ID that the text never cites.

    A number in the text that no claim declares is appended to `undeclared` instead of raising,
    so one error can list them all."""
    ids = [claim["id"] for claim in claims]
    if any(not isinstance(i, str) or not i.strip() for i in ids) or len(set(ids)) != len(ids):
        raise ContractError("numeric_claims require unique nonempty string IDs")
    if cited := [i for i in ids if f"`{i}`" in body + (title or "")]:
        raise ContractError(
            f"write the claimed value, not the numeric_claims ID: {', '.join(map(repr, cited))}"
        )
    claimed = {numeric_value(claim["claimed"]) for claim in claims}
    said = body + "\n" + (title or "")
    missing = list(dict.fromkeys(n for n in body_numbers(said) if numeric_value(n) not in claimed))
    if missing:
        undeclared.append(f"{', '.join(map(repr, missing))} in {where}")


def _validate_evidence(finding: dict[str, Any], root: Path) -> None:
    """Raises `ContractError` unless the evidence states a claim, has a known kind and names an
    artifact under `root` that has not changed since its digest was taken."""
    evidence = finding.get("evidence")
    if (
        not isinstance(evidence, dict)
        or not evidence.get("claim")
        or not isinstance(evidence.get("artifact"), str)
    ):
        raise ContractError('missing evidence: needs "kind", "claim" and "artifact"')
    if evidence.get("kind") not in EVIDENCE_KINDS:
        raise ContractError(
            f"invalid evidence kind {evidence.get('kind')!r:.60}: one of "
            + ", ".join(EVIDENCE_KINDS)
        )
    artifact = evidence_path(root, evidence["artifact"])
    if (
        evidence.get("sha256")
        and hashlib.sha256(artifact.read_bytes()).hexdigest() != evidence["sha256"]
    ):
        raise ContractError("evidence changed after capture")


def identity(finding: Mapping[str, Any]) -> str:
    """Returns a merged finding's ID, a digest of its commit, its path and its claim. One claim
    at one place in one commit keeps its ID across the reviews that make it."""
    return digest(
        [finding.get("source_commit"), finding["path"], norm(finding["evidence"]["claim"])]
    )


def rehomed(review: Mapping[str, Any], sha: str) -> None:
    """Moves the findings of a commit reviewed at another sha to `sha`, the same change at a new
    place in history, giving a merged finding the ID it would have had there."""
    for item in review["post"]:
        if item.get("source_commit", sha) == sha:
            continue
        item["source_commit"] = sha
        if "id" in item:
            item["id"] = identity(item)


def merge(samples: Sequence[Mapping[str, Any]]) -> Review:
    """Merges the findings of several samples into one review, one finding per claim. Two
    findings on the same path are one claim when their evidence claims match, or when they come
    from different samples, lie within two lines and read alike. An anchor alone never identifies a
    claim. Each merged finding gets an ID, its sample numbers and every sample's evidence."""
    merged: list[dict[str, Any]] = []
    suppressed: list[Any] = []
    for number, result in enumerate(samples, 1):
        for item in result["post"]:
            for field in ("path", "evidence"):
                if field not in item:
                    raise ContractError(f"sample {number} finding lacks {field}")
            finding, claim = dict(item), item["evidence"]["claim"]

            def same(other: dict[str, Any], finding=finding, claim=claim, number=number) -> bool:
                if other["path"] != finding["path"]:
                    return False
                if norm(other["evidence"]["claim"]) == norm(claim):
                    return True
                return (
                    number not in other["samples"]
                    and abs((other.get("line") or 0) - (finding.get("line") or 0)) <= 2
                    and similar(other["evidence"]["claim"], claim)
                )

            match = next((m for m in merged if same(m)), None)
            if match:
                match["samples"] = sorted(set(match["samples"]) | {number})
                match["support"].append(finding["evidence"])
            else:
                finding.update(
                    id=identity(finding),
                    samples=[number],
                    support=[finding["evidence"]],
                )
                merged.append(finding)
        suppressed.extend(result["suppressed"])
    # Each sample was validated without IDs, and the loop above gives each merged finding one.
    return {
        "post": cast(list[Finding], merged),
        "suppressed": suppressed,
        "samples_run": len(samples),
    }

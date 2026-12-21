"""The request contract: acceptance criteria a stage writes, and the check of a second stage
that they are the whole request and nothing more."""

import re
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Literal, NotRequired, TypedDict

from oakagent.basis import errors, process
from oakagent.basis.text import flat
from oakagent.checks import claims
from oakagent.fix import draft

MOST = 12
OUTCOMES = ("criteria", "question", "done")
KINDS = ("test", "command", "diff")
# A criterion proven by the change's own commit message or description, which the change does
# not write and no judge reads. A criterion about commit messages themselves stays allowed.
UNWRITTEN = re.compile(
    r"\b(?:recorded|shown|stated|noted|documented|explained) in the (?:second )?"
    r"(?:commit(?:'s)? message|commit|description)\b"
    r"|\b(?:commit(?:'s)? message|description) (?:shows|records|states|notes|documents)\b",
    re.I,
)
# What an ask wants: a change to the code, an answer to a question the request asks, the
# answer to why no project check stopped what the request reports, a commit of the change's
# own, or a new message for the last commit; the harness makes those two and nothing proves or
# answers them.
ASKS = ("change", "question", "gap", "commit", "message")
HARNESS = ("commit", "message")
# The most pieces of evidence an answer cites, each a line of the tree or a command's output.
EVIDENCE = 4
SHELLS = process.SHELLS


# How a criterion is checked: `{"kind": "test", "test": name}`, `{"kind": "command", "argv":
# words}` or `{"kind": "diff"}`.
type Verify = dict[str, Any]


class Criterion(TypedDict):
    """One checkable criterion of a fix. `paths` bounds the files a change may touch for it, and
    the scope barrier holds the change to them. `asks` names the asks it serves, and `guard`
    marks the check that must fail without the rest of the change; a record from before asks
    has neither."""

    id: str
    says: str
    verify: Verify
    paths: list[str]
    asks: NotRequired[list[str]]
    guard: NotRequired[bool]


class Ask(TypedDict):
    """One thing a request or its subject asks, with the words that ask it. A `gap` ask, why no
    check caught what the request reports, has no quote of its own. A `commit` ask, the change in
    a commit of its own, and a `message` ask, a new message for the last commit, are the
    harness's to do."""

    id: str
    kind: Literal["change", "question", "gap", "commit", "message"]
    quote: str | None


class Answer(TypedDict):
    """The answer to a question or gap ask. Each piece of evidence is a line of the tree as
    `{"evidence": "path:line", "quote"}`, or a command whose output holds the quote, as
    `{"argv", "quote"}`, which the harness runs again itself."""

    ask: str
    says: str
    evidence: list[dict[str, Any]]


class Contract(TypedDict):
    """The request stage's validated answer, as `contract` builds it. `criteria` is empty unless
    `outcome` is `criteria`; `question` and `done` are set only for their own outcome."""

    outcome: Literal["criteria", "question", "done"]
    criteria: list[Criterion]
    question: str | None
    reproduce: Verify | None
    done: NotRequired[list[dict[str, str]]]
    branch: NotRequired[str | None]
    dropped: NotRequired[list[str]]
    asks: NotRequired[list[Ask]]
    answers: NotRequired[list[Answer]]
    open_question: NotRequired[str | None]


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def argv(value: Any) -> list[str]:
    """Returns `value` when it is a command line of words whose program is not in `SHELLS`."""
    if not isinstance(value, list) or not value or not all(_text(w) for w in value):
        raise errors.ContractError("a command is a list of words")
    if PurePosixPath(value[0]).name in SHELLS:
        raise errors.ContractError("a command runs a program, not a shell")
    return value


def pattern(value: Any) -> str:
    """Returns `value` when it is a path or pattern relative to the tree that cannot leave it."""
    if not _text(value):
        raise errors.ContractError("a path is a relative path or pattern")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or "\\" in value:
        raise errors.ContractError(f"a path stays inside the tree: {value!r}")
    return value


def verify(value: Any) -> Verify:
    """Returns `value` validated as a criterion's check: a named test, a command line that `argv`
    accepts, or a check of the diff alone."""
    if not isinstance(value, Mapping) or value.get("kind") not in KINDS:
        raise errors.ContractError(f"verify.kind is one of {', '.join(KINDS)}")
    match value["kind"]:
        case "test":
            if not _text(value.get("test")):
                raise errors.ContractError("a test criterion names its test")
            return {"kind": "test", "test": value["test"].strip()}
        case "command":
            return {"kind": "command", "argv": argv(value.get("argv"))}
        case _:
            return {"kind": "diff"}


def reproduce(value: Any) -> Verify | None:
    """Returns the failing check the request names, as a test or a command, or None."""
    if value is None:
        return None
    if isinstance(value, Mapping) and _text(value.get("test")):
        return {"kind": "test", "test": value["test"].strip()}
    if isinstance(value, Mapping) and "argv" in value:
        return {"kind": "command", "argv": argv(value["argv"])}
    raise errors.ContractError("reproduce is null, a test or an argv")


def words(body: str, subject: Mapping[str, Any] | None) -> str:
    """Returns the words an ask may quote: the request's body, and its subject's title,
    description and the comments of trusted people that `run.subject` kept."""
    subject = subject or {}
    said = [subject.get("title"), subject.get("description")]
    said += [c.get("body") for c in subject.get("comments", [])]
    return "\n".join([body, *(s for s in said if isinstance(s, str))])


def quotable(quote: str) -> bool:
    """Returns whether `quote` holds at least `claims.MIN_QUOTE` characters besides spaces."""
    return len(flat(quote).replace(" ", "")) >= claims.MIN_QUOTE


def spoken(quote: str, said: str) -> bool:
    """Returns whether `quote`, long enough for `quotable`, appears in `said`, whitespace
    aside."""
    return quotable(quote) and flat(quote) in flat(said)


def ask(value: Any, number: int, said: str) -> Ask:
    """Returns `value` validated as the ask numbered `number`, `A<number>`. A change or question
    ask quotes the words that ask it from `said`."""
    expected = f"A{number}"
    if not isinstance(value, Mapping) or value.get("id") != expected:
        raise errors.ContractError(f"asks are numbered in order: expected {expected}")
    if value.get("kind") not in ASKS:
        raise errors.ContractError(f"{expected}.kind is one of {', '.join(ASKS)}")
    quote = value.get("quote")
    if value["kind"] == "gap":
        kept = quote.strip() if isinstance(quote, str) else ""
        return {"id": expected, "kind": "gap", "quote": kept or None}
    if not isinstance(quote, str) or not spoken(quote, said):
        raise errors.ContractError(f"{expected} quotes the request or its subject exactly")
    return {"id": expected, "kind": value["kind"], "quote": quote.strip()}


def criterion(value: Any, number: int, asks: Collection[str] | None = None) -> Criterion:
    """Returns `value` validated as the criterion numbered `number`. Its id must be `C<number>`,
    so the list stays numbered in order, and each path must pass `pattern`. With `asks`, it names
    the asks it serves among them, and a guard is checked by a test or a command."""
    expected = f"C{number}"
    if not isinstance(value, Mapping) or value.get("id") != expected:
        raise errors.ContractError(f"criteria are numbered in order: expected {expected}")
    if not _text(value.get("says")):
        raise errors.ContractError(f"{expected} says what must hold")
    if UNWRITTEN.search(value["says"]):
        raise errors.ContractError(
            f"{expected} rests on a commit message or the description, which the change does not "
            "write: a check that must fail without the fix is a guard the harness proves"
        )
    paths = value.get("paths")
    if not isinstance(paths, list) or not paths:
        raise errors.ContractError(f"{expected} names the paths it may touch")
    found: Criterion = {
        "id": expected,
        "says": value["says"].strip(),
        "verify": verify(value.get("verify")),
        "paths": [pattern(p) for p in paths],
    }
    if asks is None:
        return found
    served = value.get("asks")
    if (
        not isinstance(served, list)
        or not served
        or not all(isinstance(a, str) for a in served)
        or not set(served) <= set(asks)
    ):
        raise errors.ContractError(f"{expected} names the asks it serves")
    found["asks"] = list(dict.fromkeys(served))
    if value.get("guard") is True:
        if found["verify"]["kind"] == "diff":
            raise errors.ContractError(f"{expected} is a guard, checked by a test or a command")
        found["guard"] = True
    return found


def answer(value: Any, asks: Mapping[str, Ask], work: Path) -> Answer:
    """Returns `value` validated as the answer to a question or gap ask of `asks`. A line it cites
    must hold its quote in `repo/`; a command must be one `argv` accepts, and the harness checks
    its quote against the command's output."""
    if not isinstance(value, Mapping) or str(value.get("ask")) not in asks:
        raise errors.ContractError("each answer names the ask it answers")
    name = value["ask"]
    if asks[name]["kind"] in ("change", *HARNESS):
        raise errors.ContractError(f"{name} asks for what no answer serves")
    if not _text(value.get("says")):
        raise errors.ContractError(f"the answer to {name} says what it finds")
    given = value.get("evidence")
    if not isinstance(given, list) or not 1 <= len(given) <= EVIDENCE:
        raise errors.ContractError(f"the answer to {name} cites 1 to {EVIDENCE} pieces of evidence")
    evidence: list[dict[str, Any]] = []
    for item in given:
        quote = item.get("quote") if isinstance(item, Mapping) else None
        if not isinstance(quote, str) or not quotable(quote):
            raise errors.ContractError(f"the answer to {name} quotes what each piece shows")
        if "argv" in item:
            evidence.append({"argv": argv(item["argv"]), "quote": quote})
        elif isinstance(item.get("evidence"), str) and claims.quoted(
            item["evidence"], quote, work / "repo"
        ):
            evidence.append({"evidence": item["evidence"], "quote": quote})
        else:
            raise errors.ContractError(
                f"the answer to {name} cites path:line of repo/ with its words quoted, or a command"
            )
    return {"ask": name, "says": value["says"].strip(), "evidence": evidence}


def served(asks: Sequence[Ask], listed: Sequence[Criterion], answers: Sequence[Answer]) -> None:
    """Raises `ContractError` unless every change ask has a criterion serving it, every question
    and gap ask exactly one answer, no criterion a commit or message ask, and at most one
    criterion, serving a gap ask, is a guard."""
    for item in asks:
        serving = any(item["id"] in c.get("asks", []) for c in listed)
        if item["kind"] == "change" and not serving:
            raise errors.ContractError(f"no criterion serves {item['id']}")
        if item["kind"] in HARNESS and serving:
            raise errors.ContractError(f"{item['id']} asks for what the harness makes")
        given = sum(a["ask"] == item["id"] for a in answers)
        if item["kind"] in ("question", "gap") and given != 1:
            raise errors.ContractError(f"{item['id']} has one answer")
    gaps = {a["id"] for a in asks if a["kind"] == "gap"}
    guards = [c for c in listed if c.get("guard")]
    if len(guards) > 1 or any(not gaps & set(c.get("asks", [])) for c in guards):
        raise errors.ContractError("at most one criterion is a guard, serving a gap ask")


def separate(contract: Mapping[str, Any]) -> bool:
    """Returns whether the request asks for the change in a commit of its own, not folded into
    the last commit of the bot's own pull request."""
    return any(a["kind"] == "commit" for a in contract.get("asks", []))


def reworded(contract: Mapping[str, Any]) -> bool:
    """Returns whether the request asks for a new message for the last commit of the bot's own
    pull request."""
    return any(a["kind"] == "message" for a in contract.get("asks", []))


def done(value: Any, work: Path) -> list[dict[str, str]]:
    """Returns the lines of `repo/` that already do the requested change. Each line's quote must
    match the words at the line it cites."""
    if not isinstance(value, list) or not value:
        raise errors.ContractError("a done outcome cites the lines that already do it")
    for item in value:
        if not (
            isinstance(item, Mapping)
            and isinstance(item.get("evidence"), str)
            and isinstance(item.get("quote"), str)
            and claims.quoted(item["evidence"], item["quote"], work / "repo")
        ):
            raise errors.ContractError("each line is path:line of repo/ with its words quoted")
    return [{"evidence": i["evidence"], "quote": i["quote"]} for i in value]


def contract(value: Any, work: Path, said: str = "") -> Contract:
    """Returns the request stage's answer, validated. The answer is one of three outcomes: a
    question that settles an ambiguous request, the quoted lines of a tree that already does the
    requested change, or numbered, checkable criteria. A criteria outcome first lists the asks of
    the request, each quoted from `said`, which `words` gives; each criterion names the asks it
    serves, how it is checked and the paths it may touch, and each question the request asks has
    an answer; a request for a new commit message and no change has no criteria. It also carries
    the branch the change is pushed under, a name `draft.slug` refuses becoming None so the
    harness chooses one, and at most one question left open."""
    if not isinstance(value, Mapping) or value.get("outcome") not in OUTCOMES:
        raise errors.ContractError(f"outcome is one of {', '.join(OUTCOMES)}")
    if value["outcome"] == "question":
        if not _text(value.get("question")):
            raise errors.ContractError("a question outcome asks one question")
        return {
            "outcome": "question",
            "criteria": [],
            "question": value["question"].strip(),
            "reproduce": None,
        }
    if value["outcome"] == "done":
        return {
            "outcome": "done",
            "criteria": [],
            "question": None,
            "reproduce": None,
            "done": done(value.get("done"), work),
        }
    given = value.get("asks")
    if not isinstance(given, list) or not 1 <= len(given) <= MOST:
        raise errors.ContractError(f"asks are a list of 1 to {MOST}")
    asks = [ask(a, n, said) for n, a in enumerate(given, 1)]
    named = {a["id"]: a for a in asks}
    listed = value.get("criteria", [])
    # A request for a new message and no change to the code has no criteria.
    kinds = {a["kind"] for a in asks}
    least = 0 if "message" in kinds and not kinds & {"change", "commit"} else 1
    if not isinstance(listed, list) or not least <= len(listed) <= MOST:
        raise errors.ContractError(f"criteria are a list of {least} to {MOST}")
    criteria = [criterion(c, n, named) for n, c in enumerate(listed, 1)]
    answered = value.get("answers", [])
    if not isinstance(answered, list):
        raise errors.ContractError("answers is a list")
    answers = [answer(a, named, work) for a in answered]
    served(asks, criteria, answers)
    left = value.get("open_question")
    if left is not None and not _text(left):
        raise errors.ContractError("open_question is null or one question")
    return {
        "outcome": "criteria",
        "criteria": criteria,
        "question": None,
        "reproduce": reproduce(value.get("reproduce")),
        "branch": draft.slug(value.get("branch")),
        "asks": asks,
        "answers": answers,
        "open_question": left.strip() if left else None,
    }


class Check(TypedDict):
    """The checker's validated answer on whether the criteria are exactly the request, as `check`
    builds it."""

    covers: bool
    missing: list[str]
    extra: list[str]
    reason: str


def check(value: Any, ids: Collection[str], asked: Collection[str] = ()) -> Check:
    """Returns the checker's answer, validated: the parts of the request no criterion covers, the
    criteria that ask for more than the request did, and whether the list is exactly the request.
    A criterion of `asked`, serving something the request asks in its own words, is never
    extra."""
    if not isinstance(value, Mapping) or type(value.get("covers")) is not bool:
        raise errors.ContractError("covers is true or false")
    missing, extra = value.get("missing", []), value.get("extra", [])
    if not isinstance(missing, list) or not all(_text(m) for m in missing):
        raise errors.ContractError("missing lists what no criterion covers")
    if not isinstance(extra, list) or not set(extra) <= set(ids):
        raise errors.ContractError("extra lists ids of the criteria")
    if kept := sorted(set(extra) & set(asked)):
        raise errors.ContractError(f"{', '.join(kept)} serve an explicit ask, never extra")
    if not _text(value.get("reason")):
        raise errors.ContractError("the check gives its reason")
    return {
        "covers": value["covers"],
        "missing": missing,
        "extra": extra,
        "reason": value["reason"].strip(),
    }


def agreed(found: Check) -> bool:
    """Returns whether the checker found the criteria cover the request, miss no part of it and
    ask for nothing more."""
    return found["covers"] and not found["missing"] and not found["extra"]

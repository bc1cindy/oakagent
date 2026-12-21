"""Objective problems in the doc comments a diff adds, recorded beside a run and posted nowhere.

Rules are kept per language; only Rust's `///` and `//!` blocks are read so far.
"""

import functools
import re
from collections.abc import Callable, Iterator, Mapping, Sequence, Set
from pathlib import Path

from oakagent.basis import disk

type Line = tuple[str, bool]
type Finding = dict[str, str]
type Rules = Callable[[str, Sequence[Line]], Iterator[Finding]]

DOCUMENT = "doc-comments.json"

DOC = re.compile(r"^\s*//([/!])\s?(.*)$")
FN = re.compile(r"\bfn\s+(\w+)")
TYPE = re.compile(r"^\s*(pub(\([\w:]+\))?\s+)?(struct|enum|trait)\s+(\w+)")
TEST_ATTR = re.compile(r"#\[(test|tokio::test|proptest)|proptest!")
# "No longer" is left out: a doc that states a condition after a call ("no longer modifiable")
# describes state, not a change.
NARRATION = re.compile(
    r"(?<!for )(?<!right )\b(now|previously|anymore|as requested|this (change|PR|commit))\b",
    re.I,
)
# A sentence that opens with "What" or "Where" names its subject only by a riddle. One that
# answers itself after a colon, or a "Where" clause with a comma ("Where possible, ..."), does not.
RIDDLES = (
    re.compile(r"(?:^|[.;]\s+)(?:What|That much)\b[^.:]*+(?P<answered>:)?"),
    re.compile(r"(?:^|[.;]\s+)Where\b[^.:,]*+(?P<answered>[:,])?"),
)
FUSED_WHAT = re.compile(r"(?<=\w )what\b")
NOUN_START = {"A", "An", "The", "Each", "Every", "What", "Where", "Whatever", "Its", "This", "That"}
FAILURE = re.compile(
    r"\b(fail|fails|error|errors|err|invalid|reject|refuse|panics?|returns `?none)"
    r"|returns \[?`[A-Z]\w*`|`Err",
    re.I,
)
# A summary that opens with one of these verbs already says the call can fail on bad input.
FALLIBLE = {"Parse", "Parses", "Validate", "Validates", "Check", "Checks", "Decode", "Decodes"}
FALLIBLE |= {"Verify", "Verifies", "Try", "Tries"}
LEMMA = re.compile(r"\b(proof|spec)\s+fn\b|\bfn\s+(lemma|axiom)_")
# A word outside backticks, a word as spaces bound it, and the word "role" after a mention or the
# first character of another one, the punctuation before it left out.
WORD = re.compile(r"(?<![\w`])\w++(?!`)")
SPACED = re.compile(r"\S++")
AFTER = re.compile(r"\s*+[.,;:]*+(role[.,;:]*+(?!\S)|\S?)")
# A getter takes no parameter but the receiver, and its summary names the value it returns.
GETTER = re.compile(r"\bfn\s+\w+(<[^<>]*>)?\(\s*&?(mut\s+)?self\s*\)")


def _identifiers(lines: Sequence[Line]) -> set[str]:
    """Returns the type names and snake_case function names defined in the visible code. A
    single-word function name is left out, since it reads as an ordinary word in prose."""
    found: set[str] = set()
    for text, _ in lines:
        if m := TYPE.match(text):
            found.add(m.group(4))
        if (m := FN.search(text)) and "_" in m.group(1):
            found.add(m.group(1))
    return found


def _unquoted(prose: str) -> str:
    # The bounds keep a line of unclosed brackets from being read again at each of them.
    return re.sub(r"`[^`]*`|\[[^\]]{0,300}\](?:\([^)]{0,1000}\))?", " ", prose)


def _blocks(lines: Sequence[Line]) -> Iterator[tuple[str, list[str], str, bool]]:
    """Yields each doc block with an added line, as (kind, doc lines, item line, is test)."""
    i = 0
    named = (n for n, (t, _) in enumerate(lines) if re.search(r"\bmod tests\b", t))
    tests = next(named, len(lines))
    while i < len(lines):
        if not DOC.match(lines[i][0]):
            i += 1
            continue
        start, docs, added, kind = i, [], False, ""
        while i < len(lines) and (m := DOC.match(lines[i][0])):
            docs.append(m.group(2))
            added |= lines[i][1]
            kind = m.group(1)
            i += 1
        j, attrs = i, ""
        while j < len(lines) and lines[j][0].strip().startswith("#"):
            attrs += lines[j][0]
            j += 1
        item = lines[j][0] if j < len(lines) else ""
        before = " ".join(t for t, _ in lines[max(0, start - 3) : start])
        if added:
            yield kind, docs, item, tests < start or bool(TEST_ATTR.search(attrs + before))


def _proper(sentences: str, mention: re.Match[str], before: str) -> bool:
    """Returns whether a capitalized mention is part of a name in prose, as in "the Sorter role"
    or "an Oblivious Gateway Resource", rather than the type itself. `before` is the first
    character of the word before it."""
    if not mention.group(0)[0].isupper():
        return False
    after = AFTER.match(sentences, mention.end())
    follows = after.group(1) if after else ""
    named = any(c.isupper() or c.isdigit() for c in (before, follows[:1]))
    return named or follows.startswith("role")


def _mentioned(names: Set[str], sentences: str) -> list[str]:
    """Returns the `names` that `sentences` mentions bare, in order. Every word is read once,
    since a block may be long and a file may define many names."""
    found: set[str] = set()
    starts = [m.start() for m in SPACED.finditer(sentences)]
    at = 0
    for mention in WORD.finditer(sentences):
        if (name := mention.group()) not in names or name in found:
            continue
        while at < len(starts) and starts[at] < mention.start():
            at += 1
        before = sentences[starts[at - 1]] if at else ""
        if not _proper(sentences, mention, before):
            found.add(name)
    return sorted(found)


def _riddle(prose: str) -> int | None:
    """Returns where the first riddle of `prose` starts. A sentence that answers itself is passed
    over whole, since every riddle word in it leads to the same answer."""
    firsts = (
        next((m.start() for m in riddle.finditer(prose) if not m["answered"]), None)
        for riddle in RIDDLES
    )
    return min((at for at in firsts if at is not None), default=None)


def _finding(file: str, item: str, rule: str, detail: str) -> Finding:
    where = f"{file} :: {item[:60] or '(module)'}"
    return {"file": file, "item": item[:80], "rule": rule, "detail": detail, "where": where}


def _rust(file: str, lines: Sequence[Line]) -> Iterator[Finding]:
    names = _identifiers(lines)
    for kind, docs, item, is_test in _blocks(lines):
        summary = docs[0].strip() if docs else ""
        first = summary.split(" ", 1)[0].rstrip(",.")
        found = functools.partial(_finding, file, item.strip())
        if kind == "/" and FN.search(item) and not is_test:
            prose = " ".join(d for d in docs if not d.startswith(("```", "    ")))
            public = re.search(r"\bpub\b", item)
            # A predicate's doc states the proposition it decides.
            exempt = LEMMA.search(item) or GETTER.search(item) or re.search(r"->\s*bool\b", item)
            if first in NOUN_START and public and not exempt:
                yield found("summary-noun-phrase", summary)
            if (
                re.search(r"->\s*Result<", item)
                and public
                and first not in FALLIBLE
                and not FAILURE.search(prose)
            ):
                yield found(
                    "failure-undocumented", "returns `Result` but the doc never says when it fails"
                )
        prose = " ".join(d for d in docs if not d.startswith(("```", "    ", "//")))
        bare = _unquoted(prose)
        sentences = re.sub(r"(^|[.;:]\s+)[A-Z]\w*", r"\1", bare)
        for name in _mentioned(names, sentences):
            yield found("backtick-identifier", name)
        if m := NARRATION.search(bare):
            yield found("change-narration", m.group(0))
        if (at := _riddle(prose)) is not None:
            yield found("riddle-phrasing", prose[at : at + 70].strip(" .;"))
        elif not is_test and (m := FUSED_WHAT.search(bare)):
            yield found("fused-what", bare[max(0, m.start() - 30) : m.start() + 40].strip())


RULES: Mapping[str, Rules] = {".rs": _rust}


def _rules(path: str) -> Rules | None:
    return next((rules for suffix, rules in RULES.items() if path.endswith(suffix)), None)


def _new_side(diff: str) -> Iterator[tuple[str, Rules, list[Line]]]:
    """Yields each file with rules for its language, and the new side of its hunks as (text,
    added)."""
    file: tuple[str, Rules] | None = None
    lines: list[Line] = []
    for raw in diff.splitlines():
        if raw.startswith("diff --git"):
            if file:
                yield *file, lines
            file, lines = None, []
        elif raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else None
            rules = _rules(path) if path else None
            file = (path, rules) if path and rules else None
        elif file is None or raw.startswith(("---", "@@")):
            if raw.startswith("@@") and file:
                lines.append(("", False))  # A hunk gap never joins two blocks.
        elif raw.startswith("+"):
            lines.append((raw[1:], True))
        elif raw.startswith(" "):
            lines.append((raw[1:], False))
    if file:
        yield *file, lines


def analyze(diff: str) -> list[Finding]:
    """Returns the findings for the doc comments `diff` adds, in the languages with rules."""
    return [finding for file, rules, lines in _new_side(diff) for finding in rules(file, lines)]


def record(run: Path, patch: str) -> list[Finding]:
    """Writes the findings for `patch` to the run's `doc-comments.json` and returns them. A check
    that breaks records its error there instead of failing the review."""
    try:
        findings = analyze(patch)
    except Exception as error:  # The review never depends on this check.
        findings = [{"rule": "check-error", "detail": repr(error)}]
    disk.write(run / DOCUMENT, findings)
    return findings


def report(findings: Sequence[Finding]) -> str:
    """Formats the findings one per line, for the command line."""
    return "\n".join(f"{f['rule']:22} {f['where']}  |  {f['detail']}" for f in findings)

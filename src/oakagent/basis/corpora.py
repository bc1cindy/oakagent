"""Pinned local corpora, given read-only to the stages that declare them."""

import copy
import enum
import hashlib
import os
import re
import shutil
import stat
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict, overload

from oakagent.basis import disk, errors, schema, store, text
from oakagent.basis.config import Corpus
from oakagent.basis.errors import AuditError, CitationError
from oakagent.basis.privacy import Visibility

__all__ = [
    "AuditError",
    "Entry",
    "Pinned",
    "Status",
    "assert_intact",
    "audit",
    "bind",
    "catalog",
    "check",
    "check_refs",
    "files",
    "freeze",
    "instructions",
    "prepare",
    "private_files",
    "select",
    "visible",
]

NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
# The corpora are linked under this workspace folder, and the agent sees no other path to them.
LINKS = "references"
UNREADABLE = "source or skill cannot be read"
USAGE_SCHEMA = "reference-usage.schema.json"
# The shape `GUIDE` asks of `reference-usage.json`. The audit checks more than this shape.
USAGE: schema.Schema = {
    "type": "object",
    "required": ["references"],
    "properties": {
        "references": {
            "type": "array",
            "description": "Exactly the corpora in reference-manifest.json, once each.",
            "items": {
                "type": "object",
                "required": ["corpus", "status", "reason", "ranges"],
                "properties": {
                    "corpus": {"type": "string"},
                    "status": {"enum": ["consulted", "not-needed", "unavailable"]},
                    "reason": {"type": "string", "minLength": 1},
                    "ranges": {
                        "type": "array",
                        "description": "Context actually read; empty unless consulted.",
                        "items": {
                            "type": "object",
                            "required": ["file", "lines"],
                            "additionalProperties": False,
                            "properties": {
                                "file": {
                                    "type": "string",
                                    "description": "A path under source/, without the "
                                    "source/ prefix, or skill.md.",
                                },
                                "lines": {
                                    "type": "array",
                                    "description": "[first_line, last_line], inclusive.",
                                    "items": {"type": "integer", "minimum": 1},
                                    "minItems": 2,
                                    "maxItems": 2,
                                },
                            },
                        },
                    },
                },
            },
        }
    },
}


class Status(enum.StrEnum):
    """The readability of a corpus when it was catalogued, stored as its plain value."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


class Fingerprint(TypedDict):
    """A file's SHA-256 and line count."""

    sha256: str
    lines: int


class Planted(TypedDict):
    """An entry of a pinned copy that is not a plain file of its own."""

    planted: bool


class Located(TypedDict):
    """The location of a corpus's source or skill. A pinned copy keeps the live path as `origin`."""

    path: str
    origin: NotRequired[str]


class Tree(TypedDict):
    """Each file of a source by its path inside it, and the digest of them all."""

    files: dict[str, Fingerprint]
    sha256: str


class Source(Located, Tree):
    """A corpus's source folder or file, read."""


class Skill(Located, Fingerprint):
    """A corpus's skill file, read."""


class Declared(TypedDict):
    """The fields a corpus's configuration declares."""

    description: str
    public: bool
    stages: list[str]
    repos: list[str]
    when_files: list[str]


class Available(Declared):
    """A corpus whose source, and skill if it has one, were read."""

    status: Literal[Status.AVAILABLE]
    source: Source
    skill: NotRequired[Skill]


class Unavailable(Declared):
    """A corpus whose source or skill could not be read, with the reason."""

    status: Literal[Status.UNAVAILABLE]
    source: Located
    skill: NotRequired[Located]
    reason: str


Entry = Available | Unavailable


def check(
    declared: Mapping[str, Corpus],
    stages: Collection[str] | None = None,
    private_stages: Collection[str] | None = None,
) -> None:
    """Raises `errors.ConfigError` for a corpus definition that cannot be read as written.

    `stages` are the stages that read corpora. `private_stages` are those whose output is checked
    against private corpora, the only stages a private corpus may reach.
    """
    for name, corpus in declared.items():
        at = f"corpora.{name}"
        if not NAME.fullmatch(name):
            raise errors.ConfigError(f"{at}: a corpus name is lowercase letters, digits, - and _")
        if not corpus.source.strip():
            raise errors.ConfigError(f"{at}.source must name a file or folder")
        if corpus.skill is not None and not corpus.skill.strip():
            raise errors.ConfigError(f"{at}.skill must name a file")
        if not corpus.description.strip() or "\n" in corpus.description:
            raise errors.ConfigError(f"{at}.description must be one line")
        if corpus.stages is None:
            raise errors.ConfigError(f"{at}.stages must name the stages that read it")
        if not corpus.stages:
            raise errors.ConfigError(f"{at}.stages: name at least one stage, or leave stages out")
        if not corpus.repos or not all(corpus.repos):
            raise errors.ConfigError(f"{at}.repos must name repository patterns")
        if not all(corpus.when_files):
            raise errors.ConfigError(f"{at}.when_files has an empty pattern")
        if stages is not None and (unknown := sorted(set(corpus.stages) - set(stages))):
            raise errors.ConfigError(f"{at}.stages names no stage that reads corpora: {unknown[0]}")
        if (
            private_stages is not None
            and not corpus.public
            and (exposed := sorted(set(corpus.stages) - set(private_stages)))
        ):
            raise errors.ConfigError(
                f"{at}.stages: a private corpus cannot reach {exposed[0]}, whose output is not "
                "checked against private corpora; make the corpus public or leave the stage out"
            )


def _fingerprint(path: Path) -> Fingerprint:
    data = path.read_bytes()
    return {"sha256": hashlib.sha256(data).hexdigest(), "lines": len(data.splitlines())}


@overload
def files(path: Path, *, strict: Literal[False] = False) -> dict[str, Fingerprint]: ...
@overload
def files(path: Path, *, strict: bool) -> dict[str, Fingerprint | Planted]: ...
def files(
    path: Path, *, strict: bool = False
) -> dict[str, Fingerprint] | dict[str, Fingerprint | Planted]:
    """Returns the fingerprint of each regular file of a source, keyed by its path inside it.

    Hidden entries and links are left out, and a single file counts as a folder of one. `strict`,
    used for a pinned copy, keeps every entry, so an entry planted there no longer matches the
    manifest.
    """
    if path.is_file():
        return {path.name: _fingerprint(path)}
    if not path.is_dir():
        raise FileNotFoundError(path)
    found: dict[str, Fingerprint | Planted] = {}
    for current, folders, names in os.walk(path):
        links = [f for f in folders if (Path(current) / f).is_symlink()]
        folders[:] = [f for f in folders if strict or not f.startswith(".")]
        for name in [*names, *links]:
            item = Path(current) / name
            regular = not item.is_symlink() and item.is_file()
            if regular and (strict or not name.startswith(".")):
                found[item.relative_to(path).as_posix()] = _fingerprint(item)
            elif strict:
                found[item.relative_to(path).as_posix()] = {"planted": True}
    return dict(sorted(found.items()))


def _source(path: Path) -> Tree:
    found = files(path)
    if not found:
        raise FileNotFoundError(path)
    return {"files": found, "sha256": text.digest(found)}


def catalog(declared: Mapping[str, Corpus]) -> dict[str, Entry]:
    """Reads each enabled corpus in `declared` and fingerprints its files. A corpus that cannot be
    read is kept as `Unavailable`, so a stage still learns it was configured. Raises
    `errors.ConfigError` as `check` does."""
    check(declared)
    result: dict[str, Entry] = {}
    for name, corpus in declared.items():
        if not corpus.enabled:
            continue
        given: Declared = {
            "description": corpus.description,
            "public": corpus.public,
            "stages": list(corpus.stages or ()),
            "repos": list(corpus.repos),
            "when_files": list(corpus.when_files),
        }
        located: Located = {"path": str(Path(corpus.source).expanduser().resolve())}
        source: Source | Located = located
        skill: Skill | Located | None = (
            {"path": str(Path(corpus.skill).expanduser().resolve())} if corpus.skill else None
        )
        try:
            source = {**located, **_source(Path(located["path"]))}
            if skill is not None:
                skill = {**skill, **_fingerprint(Path(skill["path"]))}
        except OSError:
            unread = Status.UNAVAILABLE
            result[name] = (
                {**given, "status": unread, "source": source, "reason": UNREADABLE}
                if skill is None
                else {
                    **given,
                    "status": unread,
                    "source": source,
                    "skill": skill,
                    "reason": UNREADABLE,
                }
            )
            continue
        entry: Available = {**given, "status": Status.AVAILABLE, "source": source}
        if skill is not None:
            entry["skill"] = skill
        result[name] = entry
    return result


def _seal(tree: Path, mode: int) -> None:
    for current, _, _ in os.walk(tree, topdown=False):
        os.chmod(current, mode)


def _discard(tree: Path) -> None:
    _seal(tree, stat.S_IRWXU)
    shutil.rmtree(tree)


def _pin_source(directory: Path, name: str, item: Source) -> Source:
    origin, target = Path(item["path"]), directory / item["sha256"]
    try:
        unchanged = files(origin) == item["files"]
    except OSError:
        unchanged = False
    if not unchanged:
        raise errors.Error(f"{name} source changed while it was being pinned")
    if not target.is_dir():
        temporary = directory / (".tmp-" + store.uuid7())
        for relative in item["files"]:
            copy = temporary / relative
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(origin if origin.is_file() else origin / relative, copy)
            os.chmod(copy, 0o444)
        try:
            os.replace(temporary, target)
        except OSError:
            _discard(temporary)
            if not target.is_dir():
                raise
        _seal(target, 0o555)
    if files(target, strict=True) != item["files"]:
        _discard(target)
        raise errors.Error(f"{name} source changed while it was being pinned")
    return {**item, "path": str(target), "origin": item["path"]}


def _pin_skill(directory: Path, name: str, item: Skill) -> Skill:
    target = directory / (item["sha256"] + ".md")
    if not target.is_file():
        temporary = directory / (".tmp-" + store.uuid7())
        shutil.copyfile(item["path"], temporary)
        os.chmod(temporary, 0o444)
        os.replace(temporary, target)
    if _fingerprint(target)["sha256"] != item["sha256"]:
        target.unlink(missing_ok=True)
        raise errors.Error(f"{name} skill changed while it was being pinned")
    return {**item, "path": str(target), "origin": item["path"]}


def freeze(directory: Path, pinned: Mapping[str, Entry]) -> "Pinned":
    """Copies each available corpus under `directory`, addressed by content, so editing a live
    corpus never alters a running review."""
    frozen: dict[str, Entry] = {}
    if pinned:
        directory.mkdir(parents=True, exist_ok=True)
    for name, original in pinned.items():
        entry = original.copy()
        if entry["status"] == Status.AVAILABLE:
            entry["source"] = _pin_source(directory, name, entry["source"])
            if "skill" in entry:
                entry["skill"] = _pin_skill(directory, name, entry["skill"])
        frozen[name] = entry
    return Pinned(frozen)


def _same_source(path: Path, item: Source) -> bool:
    return files(path, strict="origin" in item) == item["files"]


def _same_skill(path: Path, item: Skill) -> bool:
    return _fingerprint(path)["sha256"] == item["sha256"]


def _intact[T: Located](name: str, part: str, item: T, same: Callable[[Path, T], bool]) -> None:
    try:
        held = same(Path(item["path"]), item)
    except OSError as error:
        raise errors.Error(f"pinned corpus changed: {name} {part} is unavailable") from error
    if not held:
        raise errors.Error(
            f"pinned corpus changed: {name} {part}; capture a new review before continuing"
        )


def assert_intact(pinned: Mapping[str, Entry]) -> None:
    """Raises `errors.Error` when a file of an available corpus no longer matches its fingerprint,
    or an entry was planted in a pinned copy, so a run never reads a corpus other than the one it
    recorded."""
    for name, entry in pinned.items():
        if entry["status"] != Status.AVAILABLE:
            continue
        _intact(name, "source", entry["source"], _same_source)
        if "skill" in entry:
            _intact(name, "skill", entry["skill"], _same_skill)


def _tree(root: Path) -> Iterator[str]:
    for current, folders, names in os.walk(root):
        folders[:] = [f for f in folders if f != ".git"]
        for name in names:
            yield (Path(current) / name).relative_to(root).as_posix()


def _matches(path: str, pattern: str) -> bool:
    """Returns whether `path` matches `pattern`.

    A pattern with a slash matches the path from the root segment by segment, so `*` never crosses
    a `/`. A pattern without a slash matches a file name at any depth.
    """
    if "/" not in pattern:
        return fnmatchcase(path.rpartition("/")[2], pattern)
    parts, wanted = path.split("/"), pattern.split("/")
    return len(parts) == len(wanted) and all(map(fnmatchcase, parts, wanted))


def _holds(present: Sequence[str], patterns: Sequence[str]) -> bool:
    return any(_matches(path, pattern) for pattern in patterns for path in present)


def select(
    pinned: Mapping[str, Entry],
    stage: str,
    inputs: Path,
    repo: str,
    *,
    reads: Visibility = Visibility.PRIVATE,
) -> dict[str, Entry]:
    """Returns the corpora `stage` reads for `repo` and the tree under `inputs`. With `reads`
    public, only the public ones are returned."""
    present: list[str] | None = None
    chosen: dict[str, Entry] = {}
    for name, entry in pinned.items():
        if (
            stage not in entry["stages"]
            or not (reads is Visibility.PRIVATE or entry["public"])
            or not any(fnmatchcase(repo, pattern) for pattern in entry["repos"])
        ):
            continue
        if entry["when_files"]:
            present = list(_tree(inputs / "repo")) if present is None else present
            if not _holds(present, entry["when_files"]):
                continue
        chosen[name] = entry
    return chosen


def visible(selected: Mapping[str, Entry]) -> dict[str, dict[str, Any]]:
    """Returns the manifest as the agent sees it, with workspace-relative links only.

    The agent must never see absolute paths for the pinned copies or their origins. Both sit
    outside the agent's workspace, where a first read fails with a permission error, and an honest
    agent then reports the corpus as unavailable.
    """
    result: dict[str, dict[str, Any]] = {}
    for name, entry in selected.items():
        shown = ("description", "public", "status", "reason")
        item: dict[str, Any] = {k: entry.get(k) for k in shown if k in entry}
        if entry["status"] == Status.AVAILABLE:
            item["source"] = {"path": f"{LINKS}/{name}/source", "files": entry["source"]["files"]}
            if "skill" in entry:
                skill = entry["skill"]
                item["skill"] = {
                    "path": f"{LINKS}/{name}/skill.md",
                    "sha256": skill["sha256"],
                    "lines": skill["lines"],
                }
        result[name] = item
    return result


def prepare(inputs: Path, selected: Mapping[str, Entry]) -> None:
    """Writes the manifest a stage reads and, when it may consult a corpus, the schema of its
    usage report."""
    disk.write(inputs / "reference-manifest.json", visible(selected))
    if any(x["status"] == Status.AVAILABLE for x in selected.values()):
        disk.write(inputs / USAGE_SCHEMA, USAGE)
    else:
        (inputs / USAGE_SCHEMA).unlink(missing_ok=True)


def bind(work: Path, selected: Mapping[str, Entry]) -> list[Path]:
    """Links each available corpus under `work` and returns the linked paths.

    Only links are created, so inputs and retries never contain corpus copies.
    """
    if (work / LINKS).exists() or (work / LINKS).is_symlink():
        raise errors.Error("reserved reference directory exists in inputs")
    bound: list[Path] = []
    for name, entry in selected.items():
        if entry["status"] != Status.AVAILABLE:
            continue
        folder = work / LINKS / name
        folder.mkdir(parents=True)
        source = Path(entry["source"]["path"])
        if source.is_dir():
            (folder / "source").symlink_to(source)
        else:
            (folder / "source").mkdir()
            (folder / "source" / source.name).symlink_to(source)
        bound.append(source)
        if "skill" in entry:
            skill = Path(entry["skill"]["path"])
            (folder / "skill.md").symlink_to(skill)
            bound.append(skill)
    return bound


UNAVAILABLE = (
    "\nConfigured local corpora are unavailable; see reference-manifest.json. Do not claim "
    "to have consulted them. The harness records their absence automatically.\n"
)

GUIDE = """
Read reference-manifest.json. It lists the corpora given to this stage. Each is a
read-only folder of files at references/<name>/source/, some with a skill at
references/<name>/skill.md that says how to read it:
@CORPORA@
Use shell commands from this workspace to read them; do not access other personal
files. Follow each applicable skill's procedure and put the report it asks for in
reference-analysis.md, separately from the output. Do not infer from isolated
search hits or superseded passages.
A public corpus may be quoted in a finding that names the corpus, the file and the
line range it quotes. A private corpus informs judgement only: keep its text, its
name and any citation of it out of findings and source code, never paraphrase it
there, and never paste it into an external search query. Every finding still
needs independently reproducible repository or public evidence. Do not copy
whole corpora.
Write reference-usage.json as {"references": [{"corpus": "<name>", "status":
"consulted or not-needed or unavailable", "reason": "specific reason", "ranges":
[{"file": "<path under source/, or skill.md>", "lines": [first_line, last_line]}]}]}. Include
exactly the corpora in the manifest, once each. Do not list others, even as
unavailable. Ranges use positive inclusive line numbers and must record context
actually read, not just search hits. Consulted entries need ranges and
reference-analysis.md; not-needed/unavailable entries need an explanation and
empty ranges. This is an agent-reported audit, not proof of exhaustive reading.
"""


def instructions(selected: Mapping[str, Entry]) -> str:
    """Returns the contract section that tells the stage how to read and report the `selected`
    corpora, or an empty string when none was selected."""
    if not selected:
        return ""
    if not any(x["status"] == Status.AVAILABLE for x in selected.values()):
        return UNAVAILABLE
    listed = "\n".join(
        f"- `{name}` ({'public' if entry['public'] else 'private'}): {entry['description']}"
        + ("" if entry["status"] == Status.AVAILABLE else " (unavailable)")
        for name, entry in selected.items()
    )
    return GUIDE.replace("@CORPORA@", listed)


def check_refs(selected: Mapping[str, Entry], refs: Any, *, posted: bool = False) -> None:
    """Raises `errors.ContractError` unless `refs` names only corpora given to the stage, and
    only public ones on a posted finding."""
    if (
        not isinstance(refs, list)
        or not all(isinstance(name, str) for name in refs)
        or not set(refs) <= set(selected)
    ):
        raise errors.ContractError("reference_refs must name references delivered to this stage")
    if posted and (hidden := [name for name in refs if not selected[name]["public"]]):
        raise errors.ContractError(f"a posted finding cites a private corpus: {hidden[0]}")


def _unprefixed(span: Any, source: Mapping[str, Fingerprint]) -> Any:
    """Returns `span` with a leading `source/` dropped from its file, which names the same
    file."""
    if isinstance(span, dict) and isinstance(name := span.get("file"), str):
        bare = name.removeprefix("source/")
        if name not in source and bare in source:
            return span | {"file": bare}
    return span


def _clamped(span: Any, source: Mapping[str, Fingerprint]) -> Any:
    """Returns `span` cut at its file's end when it begins inside the file and runs past it.

    Reading past the end reads the whole rest of the file, so the cut span records the same read.
    A span that begins past the end stays as it is, for `_range_problem` to refuse.
    """
    if not isinstance(span, dict) or not isinstance(name := span.get("file"), str):
        return span
    lines, size = span.get("lines"), (source.get(name) or {}).get("lines")
    if (
        isinstance(lines, list)
        and len(lines) == 2
        and all(type(n) is int for n in lines)
        and type(size) is int
        and 1 <= lines[0] <= size < lines[1]
    ):
        return span | {"lines": [lines[0], size]}
    return span


def _range_problem(span: Any, source: Mapping[str, Fingerprint]) -> str | None:
    """Returns the problem with a cited line range of a corpus, or None when the range holds."""
    if not isinstance(span, dict) or set(span) != {"file", "lines"}:
        return f'needs exactly "file" and "lines"; got {span!r:.200}'
    name, lines = span["file"], span["lines"]
    if not isinstance(name, str) or name not in source:
        return (
            f"{name!r:.200} is not a file of the corpus: name a file under source/ (without the "
            "source/ prefix) or skill.md"
        )
    if not isinstance(lines, list) or len(lines) != 2 or any(type(n) is not int for n in lines):
        return f"lines is [first_line, last_line]; got {lines!r:.100}"
    if not 1 <= lines[0] <= lines[1] <= source[name]["lines"]:
        return f"lines {lines} are not within {name}, which has {source[name]['lines']} lines"
    return None


def audit(work: Path, selected: Mapping[str, Entry], known: Collection[str] = ()) -> dict[str, Any]:
    """Checks the agent's usage report against the corpora it was given and returns the report
    as recorded.

    An entry reporting another `known` corpus as unavailable is set aside, not refused. Raises
    `CitationError` when only cited ranges are wrong, which a new attempt may fix, and
    `AuditError` for any other problem.
    """
    available = any(x["status"] == Status.AVAILABLE for x in selected.values())
    if not available:
        value: Any = {
            "references": [
                {"corpus": name, "status": "unavailable", "ranges": [], "reason": item["reason"]}
                for name, item in selected.items()
                if item["status"] == Status.UNAVAILABLE
            ]
        }
    else:
        value = disk.read(_evidence(work, "reference-usage.json"))
    if not isinstance(value, dict) or not isinstance(value.get("references"), list):
        raise AuditError("missing reference usage audit")
    if found := schema.errors(value, USAGE):
        # When every error lies in a cited range, only the citation is wrong, and a new attempt
        # may fix it.
        cited = all(".ranges" in error.partition(":")[0] for error in found)
        raise (CitationError if cited else AuditError)("; ".join(found[: schema.MOST_ERRORS]))
    original = copy.deepcopy(value)
    ignored = _unselected(value["references"], selected, known)
    changes = [
        f"references[{index}]: set aside, an unavailable corpus not selected for this stage"
        for index, item in enumerate(value["references"])
        if item in ignored
    ]
    seen: set[str] = set()
    for index, item in enumerate(value["references"]):
        if item not in ignored:
            with errors.located(f"references[{index}]"):
                read = _audit_entry(work, item, selected, seen)
            changes += [f"references[{index}].{change}" for change in read]
    if missing := len(set(selected) - seen):
        raise AuditError(
            f"reference usage audit omitted {missing} of the corpora in reference-manifest.json"
        )
    if ignored:
        value = dict(value, references=[i for i in value["references"] if i not in ignored])
    if changes:
        disk.write(
            work / "reference-usage-normalization.json",
            {"changes": changes, "original": original, "ignored": ignored},
        )
    value["provenance"] = "agent-reported; structure and pinned source hashes checked by harness"
    value["manifest"] = selected
    disk.write(work / "reference-usage.json", value)
    return value


def _unselected(
    references: list[Any], selected: Mapping[str, Entry], known: Collection[str]
) -> list[Any]:
    """Returns the entries that report another `known` corpus as unavailable, with a reason and
    no ranges. The audit sets these aside rather than refuse them."""
    return [
        item
        for item in references
        if isinstance(item, dict)
        and isinstance(item.get("corpus"), str)
        and item["corpus"] in known
        and item["corpus"] not in selected
        and item.get("status") == "unavailable"
        and item.get("ranges") == []
        and isinstance(item.get("reason"), str)
        and item["reason"].strip()
    ]


def _audit_entry(work: Path, item: Any, selected: Mapping[str, Entry], seen: set[str]) -> list[str]:
    """Checks one entry of the usage report, adds its corpus to `seen` and returns the file names
    it read in place of those given. A consulted corpus names line ranges within its pinned files
    and leaves an analysis."""
    if not isinstance(item, dict) or not isinstance(item.get("corpus"), str):
        raise AuditError("invalid reference usage entry")
    name = item["corpus"]
    if name not in selected:
        raise AuditError("not a corpus of reference-manifest.json")
    if name in seen:
        raise AuditError("the corpus is listed twice")
    seen.add(name)
    given = selected[name]
    status = item.get("status")
    if status not in ("consulted", "not-needed", "unavailable"):
        raise AuditError("invalid reference usage status")
    if (status == "unavailable") != (given["status"] == Status.UNAVAILABLE):
        raise AuditError(
            f"corpus availability does not match captured manifest, where it is {given['status']}"
        )
    if not isinstance(item.get("reason"), str) or not item["reason"].strip():
        raise AuditError("reference usage needs a reason")
    ranges = item.get("ranges")
    if not isinstance(ranges, list) or bool(ranges) != (status == "consulted"):
        raise AuditError(
            "consulted corpora need source line ranges; a corpus not consulted lists none"
        )
    if status == "consulted" and given["status"] == Status.AVAILABLE:
        skill: dict[str, Fingerprint] = {"skill.md": given["skill"]} if "skill" in given else {}
        readable = skill | given["source"]["files"]
        named = [_unprefixed(span, readable) for span in ranges]
        renamed = [
            f'ranges[{index}].file: read "{before["file"]}" as "{after["file"]}"'
            for index, (before, after) in enumerate(zip(ranges, named, strict=True))
            if after is not before
        ]
        read = [_clamped(span, readable) for span in named]
        renamed += [
            f"ranges[{index}].lines: cut {before['lines']} to {after['lines']}, the file's end"
            for index, (before, after) in enumerate(zip(named, read, strict=True))
            if after is not before
        ]
        item["ranges"] = read
        for index, span in enumerate(read):
            if problem := _range_problem(span, readable):
                raise CitationError(f"ranges[{index}]: {problem}")
        _evidence(work, "reference-analysis.md")
        return renamed
    return []


def _evidence(work: Path, relative: str) -> Path:
    path = (work / relative).resolve()
    if not path.is_relative_to(work.resolve()) or not disk.cited(path):
        raise AuditError(f"missing or external evidence artifact: {relative}")
    return path


def private_files(manifest: Mapping[str, Entry]) -> list[Path]:
    """Returns every file of the available private corpora, which may inform a review but must
    never appear in it."""
    paths: list[Path] = []
    for entry in manifest.values():
        if entry["status"] != Status.AVAILABLE or entry["public"]:
            continue
        source = Path(entry["source"]["path"])
        paths += [source / f for f in entry["source"]["files"]] if source.is_dir() else [source]
        if "skill" in entry:
            paths.append(Path(entry["skill"]["path"]))
    return paths


class Pinned:
    """The frozen corpora of one run; with none configured every method does nothing."""

    def __init__(self, entries: Mapping[str, Entry] | None = None) -> None:
        self.entries: dict[str, Entry] = dict(entries or {})

    def assert_intact(self) -> None:
        assert_intact(self.entries)

    def manifest(self) -> dict[str, Entry]:
        """Returns a copy of the entries, so a caller that changes it leaves the run's unchanged."""
        return dict(self.entries)

    def pinned(self) -> list[Path]:
        """Returns the pinned copies and the live files they were taken from."""
        paths: list[Path] = []
        for entry in self.entries.values():
            if entry["status"] != Status.AVAILABLE:
                continue
            for part in (entry["source"], *([entry["skill"]] if "skill" in entry else [])):
                for found in (part["path"], part.get("origin")):
                    if found is not None and Path(found) not in paths:
                        paths.append(Path(found))
        return paths

    def private(self) -> list[Path]:
        """Returns the files of the available private corpora. Their text may inform a review but
        must never appear in it."""
        return private_files(self.entries)

    def select(
        self, stage: str, inputs: Path, repo: str, *, reads: Visibility = Visibility.PRIVATE
    ) -> dict[str, Entry]:
        return select(self.entries, stage, inputs, repo, reads=reads)

    def prepare(self, inputs: Path, selected: Mapping[str, Entry]) -> None:
        """Runs `prepare` when any corpus is configured, and writes nothing otherwise."""
        if self.entries:
            prepare(inputs, selected)

    def bind(self, work: Path, selected: Mapping[str, Entry]) -> list[Path]:
        return bind(work, selected)

    def instructions(self, selected: Mapping[str, Entry]) -> str:
        return instructions(selected)

    def audit(self, work: Path, selected: Mapping[str, Entry]) -> dict[str, Any]:
        """Runs `audit` with every pinned corpus as `known`. With no corpus configured, it reads
        nothing and returns an empty report."""
        return audit(work, selected, known=self.entries) if self.entries else {}

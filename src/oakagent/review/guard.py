"""The deterministic rules a pull request passes before the harness runs its code.

The harness runs no reproducing test of a pull request that changes an entry point, a file that runs
when the code is built, tested or reviewed, since the test would run whatever the change put there.
A review agent has a shell in its sandbox and may still run code. Added lines that may hide code
stop the runs too, as does a change of identity between reviewed heads, such as a compromised
account rewriting a reviewed branch, or a lockfile that moves a package to another source. No rule
that only fired holds the ACK, which says instead that no reproducing test was run. With
`ackloop.run` live, a recorded proof can release a rule or turn it into another reason, and what it
proves out of policy (`PROVEN`) holds the ACK. A pull request whose code runs in the VM of the
harness's commands then runs even when it changes an entry point or its commits changed identity. A
change of identity outside that VM stops the run whatever was proven.
"""

import dataclasses
import posixpath
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any

from oakagent.basis import diff, disk, repository

RECORD = "guard.json"
# The reasons an ACK is held, as the dashboard maps them to the person who must act.
ENTRY = "the pull request changes an entry point a reviewer must read"
HIDDEN = "the pull request adds possible hidden code"
IDENTITY = "the pull request's commits changed identity since the last review"
SOURCE = "the pull request changes where a dependency comes from"
# How a wait recorded before every session ran in a VM says that none ran the code. Recorded waits
# hold these texts and the ones below, so they never change.
ENTRY_UNCONTAINED = "the pull request changes an entry point and no VM runs its code"
ENTRY_UNCONTAINED_BEFORE = "the pull request changes an entry point and no microVM runs its code"
# The reasons a live ACK loop turns the first four into: the entry review found an effect out of
# policy, or a moved dependency fails the source rule.
ENTRY_EFFECT = "an entry point the pull request changes has an effect out of policy"
ENTRY_POLICY = "an entry point the pull request changes does what the bot runs only when watched"
SOURCE_UNPROVEN = "a dependency moved to a source the rule does not accept"
# What a proof found out of policy, which holds the ACK.
PROVEN = frozenset({ENTRY_EFFECT, ENTRY_POLICY, SOURCE_UNPROVEN})
# Every reason above. Only `PROVEN` holds an ACK, but a wait recorded before may name any.
REASONS = frozenset(
    {
        *(ENTRY, HIDDEN, IDENTITY, SOURCE),
        *(ENTRY_UNCONTAINED, ENTRY_UNCONTAINED_BEFORE, ENTRY_EFFECT, ENTRY_POLICY, SOURCE_UNPROVEN),
    }
)
NAMED = 5
# What a review says when the guard kept the harness from running its tests, before why. A review
# agent may still have run code in its sandbox.
UNRUN = "The bot ran no reproducing test on this pull request's code"
# What would let the code run again, by the rule that stops it.
UNBLOCK = {
    ENTRY: "Setting that machine up would let it run",
    HIDDEN: "Removing those lines would let it run",
    IDENTITY: "Accepting the new commits (`oakagent identity accept`) would let it run",
    SOURCE: "Keeping the dependency where it was would let it run",
}
# A vendored crate's checksums decide which of its files cargo accepts.
CHECKSUMS = "**/.cargo-checksum.json"
# A run of whitespace this long between two visible characters pushes what follows out of sight.
GAP = 40
# A line that is only whitespace before its code looks blank in an editor that does not wrap.
INDENT = 120
LONG = 500
BLOB = 200
EXCERPT = 120
SCRIPTS = frozenset({".js", ".cjs", ".mjs", ".ts", ".json", ".toml", ".yml", ".yaml", ".py", ".sh"})
SCRIPT_NAMES = frozenset({"build.rs"})
# The binary files that hold data, never code a build or a test runs. Git shows no lines of a
# binary file, so any other is possible hidden code.
IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico", ".bmp", ".tif", ".tiff"}
FONTS = {".woff", ".woff2", ".ttf", ".otf", ".eot"}
MEDIA = {".mp3", ".mp4", ".m4a", ".ogg", ".oga", ".wav", ".flac", ".webm", ".mov", ".pdf"}
DATA = frozenset(IMAGES | FONTS | MEDIA)
# Whitespace within a line: any a string calls whitespace but the line's end, Unicode spaces and
# form feeds included, since an editor shows each as blank.
BLANK = r"[^\S\n]"
# Bidirectional controls reorder what an editor shows, and zero-width characters show nothing, so
# code reads otherwise than it runs. A byte order mark may open a file.
INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
BOM = "\ufeff"
# Prose, where right-to-left text and joined emoji use these characters.
PROSE = frozenset({".md", ".markdown", ".rst", ".txt", ".adoc"})
HIDING_GAP = re.compile(rf"\S({BLANK}{{{GAP},}})(\S)")
WORD = re.compile(r"\w")
HIDING_INDENT = re.compile(rf"^({BLANK}{{{INDENT},}})\S")
ENCODED = re.compile(rf"[A-Za-z0-9+/]{{{BLOB},}}={{0,2}}|[A-Za-z0-9_-]{{{BLOB},}}")
DECODERS = re.compile(
    r"\batob\s*\(|['\"](?:base64|base64url|hex)['\"]|\bb64decode\b|\bfromhex\b|\bunhexlify\b"
    r"|\bfromCharCode\b|\bcodecs\.decode\b|\bdecodeURIComponent\s*\(|\bzlib\.\w*decompress"
)
SINKS = re.compile(
    r"\beval\s*\(|\bnew\s+Function\s*\(|(?<![.\w])Function\s*\(|(?<![.\w])exec\s*\("
    r"|\bexecSync\s*\(|\bspawn(?:Sync)?\s*\(|\bchild_process\b|\bvm\.run\w*\s*\("
    r"|\brequire\s*\(\s*[^'\"`\s)]|\bimport\s*\(\s*[^'\"`\s)]"
)
SHELLS = r"(?:sudo\s+)?(?:ba|z|da|k)?sh\b"
DECODES = r"\bbase64\s+(?:-d|-D|--decode)\b"
FETCHES = r"\b(?:curl|wget)\b"
# Only the last such command before a pipe is followed to it, so a line that repeats one is read
# once.
RUNS = re.compile(
    r"\bnode\s+(?:-e|--eval|-p|--print)\b"
    rf"|{DECODES}(?:(?!{DECODES})[^\n|])*+\|\s*(?:{SHELLS}|python\d?\b|node\b|perl\b)"
    rf"|{FETCHES}(?:(?!{FETCHES})[^\n|])*+\|\s*{SHELLS}"
    r"|\beval\s+\"?\$\(\s*(?:curl|wget)\b"
)


@dataclasses.dataclass(frozen=True)
class Hit:
    """An added line that may hide code: where it is, the kind of rule it broke, and what it reads
    where a reader would not look. A binary file's hit is on line 0."""

    path: str
    line: int
    kind: str
    excerpt: str


@dataclasses.dataclass(frozen=True)
class Guard:
    """What the rules found in a pull request: the entry points it changes, its lines that may
    hide code, how its commits changed identity since the last review, and the lockfiles in which
    it moves a package to another source. `contained` says the pull request's code runs only in
    the VM of the harness's commands, and `moved` maps a hold to the reason a recorded proof
    turned it into, empty for one released."""

    entry_points: tuple[str, ...] = ()
    hidden: tuple[Hit, ...] = ()
    identity: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    contained: bool = False
    moved: Mapping[str, str] = dataclasses.field(default_factory=dict)

    def fired(self) -> list[str]:
        """Returns the reasons of the rules that fired, before any proof."""
        held = [ENTRY] if self.entry_points else []
        held += [HIDDEN] if self.hidden else []
        held += [IDENTITY] if self.identity else []
        return held + ([SOURCE] if self.sources else [])

    @property
    def runs(self) -> bool:
        """Whether a stage may run the pull request's code: only when no rule stops it."""
        return not self.stopping()

    def stopping(self) -> list[str]:
        """Returns the rules that keep the pull request's code from running: every one that fired
        but those a proof released, and an entry point or a change of identity when the code
        runs contained. A change of identity a fresh review released from the ACK still stops
        the run outside the VM."""
        free = {ENTRY, IDENTITY} if self.contained else set()
        return [
            r for r in self.fired() if r not in free and (r == IDENTITY or self.moved.get(r, r))
        ]

    def unadoptable(self) -> bool:
        """Returns whether the review read commits whose changed identity no signature vouched
        for, released only for this review, so no later recipe may adopt it."""
        return bool(self.identity) and self.moved.get(IDENTITY) == ""

    def holds(self) -> list[str]:
        """Returns the reasons in `PROVEN` a proof turned the rules that fired into, which hold the
        ACK."""
        return [moved for r in self.fired() if (moved := self.moved.get(r)) in PROVEN]

    def unrun(self) -> str:
        """Returns why a reproducing test was not run, for a pull request that does not run."""
        return f"not run: {'; '.join(self.stopping())}"

    def line(self) -> str:
        """Returns the sentences that say that no reproducing test was run on the pull request's
        code, why and what would let it run, or an empty string when nothing stops one."""
        return f"{UNRUN}: {why}. {self.unblock()}." if (why := self.why()) else ""

    def why(self) -> str:
        """Returns the rules that keep the pull request's code from running, each in plain words
        naming what it found, or an empty string when it runs."""
        why, stopping = [], self.stopping()
        if ENTRY in stopping:
            named = list(self.entry_points[:NAMED]) + (
                ["others"] if len(self.entry_points) > NAMED else []
            )
            files = " and ".join([", ".join(named[:-1]), named[-1]] if named[1:] else named)
            kind = "files whose code runs" if named[1:] else "a file whose code runs"
            why.append(
                f"it changes {files}, {kind} when the project is built or tested, as in CI,"
                " and the bot runs such code only in an isolated virtual machine, which is not"
                " set up"
            )
        if HIDDEN in stopping:
            why.append("it adds lines that may hide code")
        if IDENTITY in stopping:
            why.extend(self.identity[:NAMED])
            if (rest := len(self.identity) - NAMED) > 0:
                why.append(f"{rest} more of its commits changed identity")
        if SOURCE in stopping:
            why.append(
                f"it changes where a dependency is downloaded from ({', '.join(self.sources)})"
            )
        return "; ".join(why)

    def unblock(self, *, theirs: bool = False) -> str:
        """Returns what would let the pull request's code run, a sentence per rule that stops it,
        without the last full stop. With `theirs`, only what the pull request's people can change:
        what waits on the bot's own setup is not theirs to read."""
        return ". ".join(UNBLOCK[r] for r in self.stopping() if not theirs or r in (HIDDEN, SOURCE))

    def as_dict(self) -> dict[str, Any]:
        """Returns the guard as `RECORD` holds it."""
        return dataclasses.asdict(self)

    @classmethod
    def of(cls, found: Mapping[str, Any]) -> "Guard":
        """Returns the guard `found`, as `RECORD` holds it, describes."""
        hidden = tuple(Hit(**hit) for hit in found.get("hidden", ()))
        return cls(
            tuple(found.get("entry_points", ())),
            hidden,
            tuple(found.get("identity", ())),
            tuple(found.get("sources", ())),
            found.get("contained") is True,
            dict(found.get("moved") or {}),
        )


def load(root: Path) -> Guard:
    """Returns the guard the run at `root` recorded, or one that found nothing."""
    return Guard.of(disk.read(root / RECORD, {}))


def record(root: Path, guard: Guard) -> None:
    """Writes `guard` to the run at `root`, where its stages and the ACK read it."""
    disk.write(root / RECORD, guard.as_dict())


@cache
def _compiled(pattern: str) -> re.Pattern[str]:
    """Returns the regular expression of a path pattern. A `*` never crosses a `/`, `**/` matches
    any folders or none, and a trailing `/**` everything below. Case is ignored, since a build
    tool may read `makefile` as `Makefile` and a checkout on macOS or Windows folds case."""
    out, at = [], 0
    while at < len(pattern):
        if pattern.startswith("**/", at):
            out.append("(?:[^/]+/)*")
            at += 3
        elif pattern.startswith("/**", at) and at + 3 == len(pattern):
            out.append("/.*")
            at += 3
        elif pattern.startswith("**", at):
            out.append(".*")
            at += 2
        else:
            out.append({"*": "[^/]*", "?": "[^/]"}.get(pattern[at], re.escape(pattern[at])))
            at += 1
    return re.compile("".join(out), re.IGNORECASE)


def matches(path: str, patterns: Iterable[str]) -> bool:
    """Returns whether `path`, relative to the repository's root, matches one of `patterns`."""
    return any(_compiled(pattern).fullmatch(path) for pattern in patterns)


def changed(patch: str) -> list[str]:
    """Returns every path a patch touches, under each name it goes by, both sides of a rename
    included."""
    return list(dict.fromkeys(name for file in diff.files(patch) for name in sorted(file.names)))


def _script(path: str) -> bool:
    name = PurePosixPath(path)
    return name.suffix in SCRIPTS or name.name in SCRIPT_NAMES


def _shown(excerpt: str) -> str:
    excerpt = " ".join(excerpt.split())
    return excerpt if len(excerpt) <= EXCERPT else excerpt[: EXCERPT - 3] + "..."


def _hit(path: str, number: int, line: str, *, dense: bool = False) -> Hit | None:
    """Returns the first rule one added line breaks, or None. The rules on encoded text and long
    lines read only scripts and configuration files, where they are rare in code people write, and
    never a `dense` file, whose long lines and blobs are what it holds. The rule on invisible
    characters reads every file but prose."""
    shown = line.removeprefix(BOM) if number == 1 else line
    if PurePosixPath(path).suffix.lower() not in PROSE and INVISIBLE.search(shown):
        marked = INVISIBLE.sub(lambda c: f"<U+{ord(c.group()):04X}>", shown)
        return Hit(path, number, "invisible", _shown(marked))
    # Code needs a name or a number, so a gap before only punctuation, as a boxed comment's closing
    # `*)` padded to its frame, hides nothing.
    if (found := HIDING_GAP.search(line)) and WORD.search(line[found.start(2) :]):
        return Hit(path, number, "gap", _shown(line[found.start(2) :]))
    if found := HIDING_INDENT.match(line):
        return Hit(path, number, "indent", _shown(line[found.end(1) :]))
    if RUNS.search(line):
        return Hit(path, number, "run", _shown(line))
    if dense or not _script(path):
        return None
    if found := ENCODED.search(line):
        return Hit(path, number, "blob", _shown(found.group()[:40]) + "...")
    if len(line) >= LONG:
        return Hit(path, number, "long", _shown(line[EXCERPT:]))
    return None


def scan(patch: str, exclude: Sequence[str] = ()) -> list[Hit]:
    """Returns the added lines of `patch` that may hide code, and the binary files it adds or
    changes that hold no known kind of data. The files `exclude` names, such as lockfiles,
    vendored code and test data, are read by every rule but those on blobs, long lines and binary
    files. Decoded text counts as run when the added lines of one file both decode text and hand
    text to something that runs it; the hit is the line that runs it."""
    hits: list[Hit] = []
    for file in diff.files(patch):
        if file.binary and file.path and not matches(file.path, exclude):
            if PurePosixPath(file.path).suffix.lower() not in DATA:
                hits.append(Hit(file.path, 0, "binary", file.path))
            continue
        if (path := file.new) is None:
            continue
        dense = matches(path, exclude)
        added = [(line.new, line.text) for line in file.lines() if line.kind is diff.Kind.ADDED]
        found = [
            hit
            for number, line in added
            if number and (hit := _hit(path, number, line, dense=dense))
        ]
        decodes = any(DECODERS.search(line) for _, line in added)
        seen = {hit.line for hit in found}
        found += [
            Hit(path, number, "decode", _shown(line))
            for number, line in added
            if decodes and number and number not in seen and SINKS.search(line)
        ]
        hits += sorted(found, key=lambda hit: hit.line)
    return hits


def _tables(value: Mapping[str, Any], kind: str) -> list[Mapping[str, Any]]:
    """Returns a manifest's dependency tables of `kind`, its target-specific ones included."""
    targets = value.get("target")
    found = [value.get(kind)] + (
        [t.get(kind) for t in targets.values() if isinstance(t, dict)]
        if isinstance(targets, dict)
        else []
    )
    return [table for table in found if isinstance(table, dict)]


def _local(
    folder: str, value: Mapping[str, Any], kinds: Sequence[str], shared: Mapping[str, str]
) -> list[str]:
    """Returns the folders of the crates the manifest in `folder` depends on by path in tables of
    `kinds`, through the workspace's `shared` paths for a dependency it inherits."""
    found = []
    for kind in kinds:
        for name, spec in (item for t in _tables(value, kind) for item in t.items()):
            if not isinstance(spec, dict):
                continue
            if isinstance(path := spec.get("path"), str):
                found.append(posixpath.normpath(posixpath.join(folder, path)))
            elif spec.get("workspace") is True and name in shared:
                found.append(shared[name])
    return found


def _toml(path: Path) -> dict[str, Any] | None:
    """Returns the TOML file at `path`, or None when it is no readable TOML."""
    if not path.is_file():
        return None
    try:
        return tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None


def _paths(folder: str, specs: Iterable[Any]) -> list[str]:
    """Returns the folders the `path` of each dependency spec names, from `folder`."""
    return [
        posixpath.normpath(posixpath.join(folder, spec["path"]))
        for spec in specs
        if isinstance(spec, dict) and isinstance(spec.get("path"), str)
    ]


def _replaced(folder: str, value: Mapping[str, Any]) -> list[str]:
    """Returns the folders the `[patch.*]` and `[replace]` tables of a manifest or cargo config in
    `folder` put in place of a crate."""
    patch, replace = value.get("patch"), value.get("replace")
    tables = [t for t in patch.values() if isinstance(t, dict)] if isinstance(patch, dict) else []
    if isinstance(replace, dict):
        tables.append(replace)
    return _paths(folder, (spec for table in tables for spec in table.values()))


def _configured(tree: Path) -> list[str]:
    """Returns the folders the cargo configs under `tree` put in place of crates: the patches and
    the vendored or local registry sources a source replacement reads."""
    found = []
    for path in sorted({*tree.rglob(".cargo/config"), *tree.rglob(".cargo/config.toml")}):
        if (value := _toml(path)) is None:
            continue
        folder = path.parent.parent.relative_to(tree).as_posix()
        found += _replaced(folder, value)
        sources = value.get("source")
        for source in sources.values() if isinstance(sources, dict) else ():
            if not isinstance(source, dict):
                continue
            for key in ("directory", "local-registry"):
                if isinstance(where := source.get(key), str):
                    found.append(posixpath.normpath(posixpath.join(folder, where)))
    return found


def cargo_entry_points(tree: Path) -> tuple[str, ...]:
    """Returns the patterns of what the crates under `tree` run when built that no name shows: the
    script a `build` key names, every file of a procedural macro crate and of its library's
    folder wherever its `path` puts it, every file of a crate a build script or a procedural
    macro uses by path, and of the crates those use in turn, and every file of a crate a patch, a
    replacement or a vendored source puts in place of another, which may be either, with the
    checksums of vendored crates. A crate under a workspace's own `target` folder runs only when
    another uses it so."""
    crates: dict[str, Mapping[str, Any]] = {}
    for manifest in sorted(tree.rglob("Cargo.toml")):
        if (value := _toml(manifest)) is not None:
            crates[manifest.parent.relative_to(tree).as_posix()] = value
    roots = [f for f, v in crates.items() if "workspace" in v or f == "."]
    built = {f"{root}/target" if root != "." else "target" for root in roots}
    shared = {
        name: path
        for folder, value in crates.items()
        if isinstance(workspace := value.get("workspace"), dict)
        for name, spec in (workspace.get("dependencies") or {}).items()
        for path in _paths(folder, [spec])
    }
    every = ("dependencies", "build-dependencies")

    def macro(value: Mapping[str, Any]) -> bool:
        lib = value.get("lib")
        return isinstance(lib, dict) and True in (lib.get("proc-macro"), lib.get("proc_macro"))

    def runs(folder: str, value: Mapping[str, Any]) -> list[str]:
        prefix = "" if folder == "." else f"{folder}/"
        package, lib = value.get("package"), value.get("lib")
        build = package.get("build") if isinstance(package, dict) else None
        found = [posixpath.normpath(prefix + build)] if isinstance(build, str) else []
        if macro(value):
            found.append(f"{prefix}**")
            path = lib.get("path") if isinstance(lib, dict) else None
            place = posixpath.normpath(prefix + posixpath.dirname(path or "."))
            if isinstance(path, str) and not f"{place}/".startswith(prefix):
                found.append(f"{place}/**")
        return found

    found: list[str] = []
    reached: list[str] = _configured(tree)
    for folder, value in crates.items():
        if any(folder == b or folder.startswith(f"{b}/") for b in built):
            continue
        found += runs(folder, value)
        reached += _local(folder, value, every if macro(value) else every[1:], shared)
        reached += [f for f in _local(folder, value, every, shared) if macro(crates.get(f, {}))]
        reached += _replaced(folder, value)
    seen: set[str] = set()
    while reached:
        if (folder := reached.pop(0)) in seen:
            continue
        seen.add(folder)
        found.append("**" if folder == "." else f"{folder}/**")
        if value := crates.get(folder):
            found += runs(folder, value)
            reached += _local(folder, value, every, shared)
    return tuple(dict.fromkeys([*found, CHECKSUMS]))


def check(
    patch: str,
    *,
    entry: Sequence[str],
    exclude: Sequence[str] = (),
    identity: Sequence[str] = (),
    tree: Path | None = None,
) -> Guard:
    """Returns what the rules find in `patch`: the paths it touches that `entry` names as entry
    points, with what the crates of the head `tree` build, and any path it does not name the way
    git writes one, the lines it adds that may hide code, outside the files `exclude` names, and
    the lockfiles that move a package to another source, as `repository.lock_sources` reads them
    with `tree`, with the `identity` changes the caller found."""
    entry = (*entry, *cargo_entry_points(tree)) if tree else entry
    # A path the patch does not name the way git writes one may be any file, an entry point too.
    garbled = [file.path or "" for file in diff.files(patch) if file.garbled]
    touched = tuple(dict.fromkeys([*(p for p in changed(patch) if matches(p, entry)), *garbled]))
    hidden = tuple(scan(patch, exclude))
    return Guard(touched, hidden, tuple(identity), repository.lock_sources(patch, tree))

"""The checks a ground a confirmed finding was dropped on must pass before the finding may leave
the ACK alone. A stage proposes the ground and its citations; these decide it from the compiler,
cargo metadata and quoted comments, so words in the pull request can at most start a check that
fails, and a failed check posts the finding."""

import dataclasses
import json
import re
import shutil
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from oakagent.basis import disk, errors, process, text
from oakagent.basis.store import Store
from oakagent.review import quotes, recheck

Execute = Callable[..., process.Completed]
FOLDER = "grounds"
EXPECT = re.compile(r"#!?\[\s*(?:cfg_attr\(\s*not\(\s*test\s*\)\s*,\s*)?expect\(\s*dead_code\b")
TESTS = re.compile(r"#!?\[\s*cfg\(\s*test\s*\)\s*\]")
FEATURE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*")
MODULE = re.compile(r"\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+(\w+)\s*;")
# What a scan of an item's extent leaves out: string and character literals, and line comments.
LITERALS = re.compile(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])'|//.*")
UNFULFILLED = "unfulfilled_lint_expectations"
RAW = re.compile(r'b?r(#*)"')
CHAR = re.compile(r"b?'(?:\\(?:x[0-9a-fA-F]{2}|u\{[0-9a-fA-F_]+\}|.)|[^'\\\n])'")
# The lint itself, the group that holds it, and the flags that cap or allow every lint.
SILENCE = re.compile(
    r"unfulfilled_lint_expectations|allow\(\s*warnings\b|\bwarnings\s*=[^\n]*allow|cap-lints|-A\s*warnings"
)
CHECK = ("cargo", "check", "--workspace", "--message-format=json")
METADATA = ("cargo", "metadata", "--format-version", "1", "--no-deps")
ROOTS = ("lib.rs", "main.rs", "mod.rs")


@dataclasses.dataclass(frozen=True)
class Proof:
    """Whether a ground holds, and what the harness checked to say so."""

    holds: bool
    said: str


def code(lines: Sequence[str]) -> set[int]:
    """Returns the numbers of the lines that begin as Rust code: outside every block comment,
    nested ones included, and every string literal, raw ones included. An attribute on any other
    line is text, and proves nothing of the item under it."""
    source = "\n".join(lines)
    begun, number, at, size = {1}, 1, 0, len(source)
    while at < size:
        char = source[at]
        if char == "\n":
            number += 1
            begun.add(number)
            at += 1
        elif source.startswith("//", at):
            end = source.find("\n", at)
            at = size if end < 0 else end
        elif source.startswith("/*", at):
            depth, at = 1, at + 2
            while at < size and depth:
                if source.startswith("/*", at):
                    depth, at = depth + 1, at + 2
                elif source.startswith("*/", at):
                    depth, at = depth - 1, at + 2
                else:
                    number += source[at] == "\n"
                    at += 1
        elif raw := RAW.match(source, at):
            end = source.find('"' + raw.group(1), raw.end())
            end = size if end < 0 else end + 1 + len(raw.group(1))
            number += source.count("\n", at, end)
            at = end
        elif char == '"':
            at += 1
            while at < size and source[at] != '"':
                # An escape may end the line, as a string continued on the next one does.
                step = 2 if source[at] == "\\" else 1
                number += source.count("\n", at, at + step)
                at += step
            at += 1
        elif quoted := CHAR.match(source, at):
            at = quoted.end()
        else:
            at += 1
    return begun


def silenced(head: Path) -> str | None:
    """Returns the file of the head that names a way to keep rustc from warning of an unfulfilled
    expectation, or None. With one, the absence of the warning proves nothing."""
    names = ("*.rs", "Cargo.toml", "config.toml", "config", "clippy.toml", "*.cfg")
    for pattern in names:
        for file in sorted(head.rglob(pattern)):
            plain = file.is_file() and not file.is_symlink()
            if plain and SILENCE.search(file.read_text(errors="replace")):
                return str(file.relative_to(head))
    return None


def gate(feature: str) -> re.Pattern[str]:
    """Returns the pattern of an attribute that compiles its item only with `feature` on."""
    return re.compile(rf'#!?\[\s*cfg\(\s*feature\s*=\s*"{re.escape(feature)}"\s*\)\s*\]')


def located(evidence: str, tree: Path) -> tuple[str, int, list[str]] | None:
    """Returns the path, line and lines of the file `evidence` names as path:line in `tree`, or
    None when it names no line there."""
    if not recheck.cited(evidence, tree):
        return None
    path, line = evidence.rsplit(":", 1)
    return path, int(line), text.git_lines((tree / path).read_bytes())


def closing(lines: Sequence[str], at: int) -> int:
    """Returns the line where the attribute opening at line `at` closes."""
    depth = 0
    for number in range(at, len(lines) + 1):
        for char in LITERALS.sub("", lines[number - 1]):
            depth += {"[": 1, "]": -1}.get(char, 0)
        if depth <= 0:
            return number
    return len(lines)


def extent(lines: Sequence[str], at: int) -> tuple[int, int] | None:
    """Returns the first and last line of the item the attribute at line `at` stands on, or None
    when its end cannot be found."""
    nest = braces = 0
    opened = False
    for number in range(at, len(lines) + 1):
        for char in LITERALS.sub("", lines[number - 1]):
            if char in "([":
                nest += 1
            elif char in ")]":
                nest -= 1
            elif nest:
                continue
            elif char == ";" and not opened:
                return at, number
            elif char == "{":
                opened, braces = True, braces + 1
            elif char == "}" and opened:
                braces -= 1
                if not braces:
                    return at, number
    return None


def below(file: str) -> str:
    """Returns the folder that holds the files of the modules `file` declares."""
    found = PurePosixPath(file)
    return str(found.parent if found.name in ROOTS else found.with_suffix(""))


def covers(lines: Sequence[str], file: str, at: int, path: str, line: int) -> bool:
    """Returns whether the attribute at line `at` of `file` covers line `line` of `path`: the
    item it stands on, or the whole module for an inner attribute, the files of a module it
    declares included. An inner attribute of a crate root covers that file alone."""
    inner = lines[at - 1].lstrip().startswith("#![")
    if inner:
        nested = PurePosixPath(file).name not in ("lib.rs", "main.rs")
        return path == file or (nested and path.startswith(below(file) + "/"))
    span = extent(lines, at)
    if span is None:
        return False
    declared = MODULE.match(lines[span[1] - 1])
    if declared:
        module = f"{below(file)}/{declared[1]}"
        return path == f"{module}.rs" or path.startswith(module + "/")
    return path == file and closing(lines, at) < line <= span[1]


def messages(out: str) -> Iterator[Mapping[str, Any]]:
    """Yields the compiler messages of cargo's JSON output, skipping any other line."""
    for line in out.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("reason") == "compiler-message":
            yield record.get("message") or {}


@dataclasses.dataclass
class Bench:
    """Runs the head's cargo commands, each once, over a fresh copy of its tree, where the
    harness's own commands run. `prepare` readies a tree first, such as fetching its crates."""

    execute: Execute
    store: Store
    seconds: float
    prepare: Callable[[Path], None] = lambda tree: None
    done: dict[tuple[str, ...], process.Completed | str] = dataclasses.field(default_factory=dict)

    def ran(self, head: Path, argv: tuple[str, ...]) -> process.Completed | str:
        """Returns what `argv` printed over `head`, or why it could not run."""
        if argv not in self.done:
            work = self.store.workdir(FOLDER)
            try:
                tree = work / "repo"
                shutil.copytree(head, tree, symlinks=True)
                self.prepare(tree)
                self.done[argv] = self.execute(
                    list(argv),
                    work=work,
                    cwd=tree,
                    extra={},
                    timeout=self.seconds,
                )
            except errors.Error as error:
                self.done[argv] = str(error) or type(error).__name__
            finally:
                disk.remove_tree(work)
        return self.done[argv]

    def succeeded(self, head: Path, argv: tuple[str, ...]) -> process.Completed | Proof:
        """Returns what `argv` printed over `head`, or the failed proof when it did not exit 0."""
        command = f"`{' '.join(argv[:2])}`"
        if not (head / "Cargo.toml").is_file():
            return Proof(False, "the tree has no Cargo.toml at its top")
        done = self.ran(head, argv)
        if isinstance(done, str):
            return Proof(False, f"{command} did not run: {done}")
        if done.code != 0:
            return Proof(False, f"{command} of the head failed with exit {done.code}")
        return done


def placed(head: Path, evidence: str, pattern: re.Pattern[str], path: str, line: int) -> str | None:
    """Returns why the attribute `evidence` cites does not stand where the ground needs it: a line
    matching `pattern` whose item or module holds line `line` of `path`. None when it does."""
    found = located(evidence, head)
    if found is None:
        return f"{evidence} is no line of the head"
    file, at, lines = found
    if not pattern.match(lines[at - 1].strip()):
        return f"{evidence} is not the attribute the ground names"
    if at not in code(lines):
        return f"{evidence} is inside a comment or a string"
    if not covers(lines, file, at, path, line):
        return f"the item at {evidence} does not hold {path}:{line}"
    return None


def dead(bench: Bench, head: Path, evidence: str, path: str, line: int) -> Proof:
    """Checks that `expect(dead_code)` at `evidence` covers `path:line` and that `cargo check` of
    the head, which compiles no test, finds the expectation fulfilled: rustc warns of an
    unfulfilled one when the item is used."""
    if why := placed(head, evidence, EXPECT, path, line):
        return Proof(False, why)
    if (where := silenced(head)) is not None:
        return Proof(False, f"{where} can silence the warning this proof reads")
    done = bench.succeeded(head, CHECK)
    if isinstance(done, Proof):
        return done
    file, at = evidence.rsplit(":", 1)
    end = closing(text.git_lines((head / file).read_bytes()), int(at))
    for message in messages(done.out):
        if (message.get("code") or {}).get("code") == UNFULFILLED and any(
            span.get("file_name") == file and int(at) <= span.get("line_start", 0) <= end
            for span in message.get("spans") or []
        ):
            return Proof(False, f"rustc finds the expectation at {evidence} unfulfilled")
    return Proof(True, f"`cargo check` of the head finds the expectation at {evidence} fulfilled")


def enabled(features: Mapping[str, Sequence[str]], name: str) -> set[str]:
    """Returns the features of one package that `name` turns on, itself included."""
    on, left = set(), [name]
    while left:
        current = left.pop()
        if current in features and current not in on:
            on.add(current)
            left += features[current]
    return on


def owner(metadata: Mapping[str, Any], path: str) -> Mapping[str, Any] | None:
    """Returns the workspace package whose folder holds `path` most closely, or None."""
    root = PurePosixPath(metadata.get("workspace_root") or "/")
    best, depth = None, -1
    for package in metadata.get("packages") or []:
        try:
            folder = PurePosixPath(package["manifest_path"]).relative_to(root).parent
        except (KeyError, ValueError):
            continue
        inside = folder == PurePosixPath(".") or PurePosixPath(path).is_relative_to(folder)
        if inside and len(folder.parts) > depth:
            best, depth = package, len(folder.parts)
    return best


def off(metadata: Mapping[str, Any], package: Mapping[str, Any], feature: str) -> str | None:
    """Returns why `feature` of `package` may be on in a default build of the workspace: on by
    default, asked for by a dependent, or named by any feature of another package. None when it
    is off."""
    features = package.get("features") or {}
    if feature not in features:
        return f"{package['name']} has no feature {feature}"
    if feature in enabled(features, "default"):
        return f"{feature} is on by default"
    for other in metadata.get("packages") or []:
        names = {package["name"]}
        for dependency in other.get("dependencies") or []:
            if dependency.get("name") != package["name"]:
                continue
            names.add(dependency.get("rename") or package["name"])
            if feature in (dependency.get("features") or []):
                return f"{other['name']} turns {feature} on"
        wanted = {f"{name}{mark}/{feature}" for name in names for mark in ("", "?")}
        if other is not package and any(
            set(values) & wanted for values in (other.get("features") or {}).values()
        ):
            return f"a feature of {other['name']} turns {feature} on"
    return None


def gated(bench: Bench, head: Path, evidence: str, feature: str, path: str, line: int) -> Proof:
    """Checks that a `cfg(feature)` attribute at `evidence` covers `path:line`, and that cargo
    metadata shows the feature off in a default build of every crate of the workspace."""
    if not FEATURE.fullmatch(feature):
        return Proof(False, f"{feature!r} is no feature name")
    if why := placed(head, evidence, gate(feature), path, line):
        return Proof(False, why)
    done = bench.succeeded(head, METADATA)
    if isinstance(done, Proof):
        return done
    try:
        metadata = json.loads(done.out)
    except ValueError:
        return Proof(False, "`cargo metadata` printed no JSON")
    package = owner(metadata, path) if isinstance(metadata, dict) else None
    if package is None:
        return Proof(False, f"no package of the workspace holds {path}")
    if why := off(metadata, package, feature):
        return Proof(False, why)
    return Proof(True, f"cargo metadata shows {feature} off by default, enabled by no crate")


def tested(head: Path, evidence: str, path: str, line: int) -> Proof:
    """Checks that a `#[cfg(test)]` attribute at `evidence` covers `path:line`."""
    if why := placed(head, evidence, TESTS, path, line):
        return Proof(False, why)
    return Proof(True, f"the `#[cfg(test)]` at {evidence} compiles it only into tests")


def quoted(comment: Mapping[str, Any], quote: Any) -> bool:
    """Returns whether `quote`, at least `quotes.MIN_QUOTE` characters besides spaces, is in the
    comment's body."""
    if not isinstance(quote, str):
        return False
    wanted = text.flat(quote)
    return len(wanted.replace(" ", "")) >= quotes.MIN_QUOTE and wanted in text.flat(
        comment.get("body") or ""
    )


def said(
    inline: Sequence[Mapping[str, Any]], id: Any, quote: Any, path: str
) -> tuple[Proof, int | None]:
    """Checks that the review comment `id` of `inline`, on `path`, holds `quote`, and that its
    thread holds the words of a trusted person or of the harness itself: a thread only strangers
    wrote in would let anyone keep a finding from being posted. The thread must also be on the
    head's lines still, or hold a trusted person's words: a push moves every thread of a file it
    rewrites off the head's lines, and a thread someone trusted spoke in still raised the defect.
    Returns the proof and the id of the thread's first comment."""
    by = {c.get("id"): c for c in inline}
    comment = by.get(id)
    if comment is None:
        return Proof(False, f"no review comment {id}"), None
    if comment.get("path") != path:
        return Proof(False, f"comment {id} is on {comment.get('path')}, not {path}"), None
    if not quoted(comment, quote):
        return Proof(False, f"comment {id} does not hold the quote"), None
    root = by.get(comment.get("in_reply_to_id")) or comment
    thread = [c for c in inline if root["id"] in (c.get("id"), c.get("in_reply_to_id"))]
    heard = any(c.get("trusted") for c in thread)
    if not heard and not any(c.get("own") for c in thread):
        return Proof(False, f"nobody trusted wrote in the thread of comment {id}"), None
    if root.get("line") is not None:
        return Proof(True, f"comment {id} on {path} raises it"), root["id"]
    if not heard:
        return Proof(False, f"the thread of comment {id} is on lines the head changed"), None
    return Proof(
        True, f"comment {id} on {path} raises it, in a thread a trusted person spoke in"
    ), root["id"]

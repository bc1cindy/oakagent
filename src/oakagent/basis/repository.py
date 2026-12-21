"""Immutable git snapshots and complete diffs for agent workspaces."""

import contextlib
import os
import re
import shutil
import tarfile
import tempfile
import time
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from oakagent.basis import clock, diff, disk, errors, process, text
from oakagent.basis.identity import Identity

_GIT_SECONDS = 180
# The longest a fetch waits for another in the same cache: a first clone, then the heads.
_LOCK_SECONDS = 3 * _GIT_SECONDS
_PROXY = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy")
# Over the tree's own `.gitattributes`, so an archive holds every file as committed: none left out,
# none with a commit's details written into it, and none with its line ends, its encoding or an
# `$Id$` in it converted, which would give a session other bytes than the ones `blob` returns.
_ATTRIBUTES = b"* -export-ignore -export-subst -text -eol -ident -filter -working-tree-encoding\n"
# The largest tree a snapshot writes, in files and bytes. Every stage copies it again, so a commit
# past these could fill the disk.
SNAPSHOT_FILES = 400_000
SNAPSHOT_BYTES = 4 * 1024**3
# The most a git command may print, and the largest diff read. A pull request sizes both: a small
# pack can hold one large file under many names. A diff is held in memory and read line by line.
OUTPUT_BYTES = 256 * 1024**2
DIFF_BYTES = 64 * 1024**2
# The token goes to the host of the remote alone, not to one that a redirect or a stale clone names.
_ASKPASS = """#!/bin/sh
case "$1" in
"Username for '$OAKAGENT_GIT_ORIGIN': ") echo x-access-token ;;
"Password for '${OAKAGENT_GIT_ORIGIN%%//*}//x-access-token@${OAKAGENT_GIT_ORIGIN#*//}': ")
  cat "$OAKAGENT_GIT_TOKEN_FILE" ;;
*) exit 1 ;;
esac
"""


def _member(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
    """Returns the member of a commit's archive as the `data` filter admits it, or None to leave
    out one it refuses: a link that is absolute or leaves the tree. A committed link like that
    names nothing a review reads, and refusing the whole tree for it would fail every stage."""
    try:
        return tarfile.data_filter(member, path)
    except tarfile.FilterError:
        return None


def _within(link: Path, root: Path) -> bool:
    """Returns whether `link` names a file inside `root`."""
    try:
        target = link.resolve()
    except (OSError, RuntimeError):
        return False
    return target.is_file() and target.is_relative_to(root)


_SECRET = re.compile(r"[Pp]ush cannot contain secrets|GITHUB PUSH PROTECTION")
# What a remote says when it refuses a push for good, each with the reason told in its place: the
# remote's words name accounts and paths.
_DENIALS = (
    (_SECRET, "GitHub found a secret in it"),
    (
        re.compile(r"refusing to allow an? [\w ]+ to create or update workflow"),
        "it changes a workflow file and the bot's token lacks the `workflow` scope",
    ),
    (re.compile(r"Permission to \S+ denied"), "the bot's token may not write to the fork"),
    (re.compile(r"The requested URL returned error: 403"), "GitHub refused the bot's token"),
    (re.compile(r"\bGH006\b"), "its branch is protected"),
    (re.compile(r"\bGH013\b"), "a repository rule refuses it"),
    # Any other refusal, but for the ones that say the remote failed or was busy.
    (
        re.compile(
            r"\[remote rejected\](?![^\n]*\((?:cannot lock ref|failed to|unable to|unpacker error"
            r"|reference already exists|incorrect old value"
            r"|Internal Server Error|internal))"
        ),
        "GitHub refused the push",
    ),
)


class Denied(errors.Error):
    """A push the remote refused for good, which no later try changes. Its message is the reason, in
    words that name no account or path."""


class Secret(Denied):
    """A push the remote refused for a secret in it, which nothing may show either."""


def denied(message: str) -> str | None:
    """Returns why a failed push was refused for good, or None for any other failure."""
    return next((reason for pattern, reason in _DENIALS if pattern.search(message)), None)


@dataclass(frozen=True)
class Commit:
    """A non-merge commit with the paths it touches, renames counted as a removal and an add."""

    sha: str
    subject: str
    files: frozenset[str]


def named(repo: str) -> str:
    """Returns `repo` when it has the form `owner/name` with no `.` or `..` part. Raises
    `errors.Error` otherwise."""
    parts = repo.split("/")
    if (
        len(parts) != 2
        or ".." in parts
        or "." in parts
        or not all(re.fullmatch(r"[\w.-]+", part) for part in parts)
    ):
        raise errors.Error("invalid repository name")
    return repo


class Repository:
    """A bare clone of one GitHub repository, kept under `cache` and reused across runs. Every
    network command authenticates as `identity`, and its token is redacted from errors."""

    def __init__(
        self,
        cache: Path,
        repo: str,
        identity: Identity,
        deadline: clock.Deadline | None = None,
        *,
        remote: str = "https://github.com",
    ) -> None:
        self.name, self.identity, self.deadline = named(repo), identity, deadline
        self.remote = remote
        self.repo = repo
        self.url = f"{remote}/{repo}"
        self.cache = cache
        self.path = cache / repo.replace("/", "-")

    def _redact(self, text: str) -> str:
        secret = self.identity.token()
        return text.replace(secret, "***") if secret else text

    def _askpass(self) -> Path:
        script = self.cache / ".askpass"
        if not script.exists() or script.read_text() != _ASKPASS:
            disk.replace(script, _ASKPASS.encode(), mode=0o700)
        return script

    def _env(self, **extra: str) -> dict[str, str]:
        """Returns the environment of a git command. Fetches and pushes act as the bot, never as a
        credential stored for whoever runs oakagent. The token is never in it, where
        another process of the same user could read it."""
        return process.git_env(
            *_PROXY, GIT_ASKPASS=str(self._askpass()), GIT_TERMINAL_PROMPT="0", **extra
        )

    def _run(
        self,
        argv: list[str],
        *,
        stdin: str | None = None,
        strip: bool = True,
        env: Mapping[str, str] | None = None,
        remote: bool = False,
        most: int = OUTPUT_BYTES,
    ) -> str:
        """Runs a git command, whose output past `most` bytes raises `errors.TooLarge`. One that
        reaches the remote answers its prompt from a file that holds the token while the command
        runs. The file is in the cache, which is in the home every session is denied, so the token
        is in no process's environment or arguments."""
        held: str | None = None
        try:
            if remote:
                self.cache.mkdir(parents=True, exist_ok=True)
                # A command killed with its process leaves its file; none lives this long.
                for left in self.cache.glob(".token-*"):
                    with contextlib.suppress(OSError):
                        if time.time() - left.stat().st_mtime > _GIT_SECONDS + 60:
                            left.unlink()
                fd, held = tempfile.mkstemp(prefix=".token-", dir=self.cache)
                with os.fdopen(fd, "w") as file:
                    file.write(self.identity.token() or "")
            parts = urllib.parse.urlsplit(self.remote)
            asked = {
                "OAKAGENT_GIT_TOKEN_FILE": held,
                "OAKAGENT_GIT_ORIGIN": f"{parts.scheme}://{parts.netloc}",
            }
            given = {**(env or {}), **(asked if held else {})}
            done = process.run(
                argv,
                env=self._env(**given),
                timeout=_GIT_SECONDS,
                deadline=self.deadline,
                stdin=stdin,
                most=most,
            )
        finally:
            if held:
                Path(held).unlink(missing_ok=True)
        if done.code != 0:
            detail = self._redact(done.err).strip()
            raise errors.Error(detail or f"git exited {done.code}")
        return done.out.strip() if strip else done.out

    def git(
        self,
        *args: str,
        strip: bool = True,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        most: int = OUTPUT_BYTES,
    ) -> str:
        """Returns the output of a git command in the bare clone, stripped unless `strip` is
        false. A nonzero exit raises `errors.Error` with git's redacted stderr, and output past
        `most` bytes `errors.TooLarge`."""
        return self._run(
            ["git", "-c", "core.quotePath=false", f"--git-dir={self.path}", *args],
            strip=strip,
            stdin=stdin,
            env=env,
            most=most,
        )

    def blob(self, sha: str, path: str) -> str:
        """Returns the file at `sha` as committed, so its line numbers are the file's."""
        return self.git("show", f"{sha}:{path}", strip=False)

    def fetch(
        self, number: int | None = None, refs: tuple[str, ...] = (), *, pulls: Sequence[int] = ()
    ) -> None:
        """Clones the repository when the cache has none, then fetches the head of pull request
        `number` to `refs/review/<number>`, the heads of the pull requests `pulls` the same way in
        one fetch, and each refspec in `refs`. A fetch waits for another in the same cache, as long
        as a first clone and a fetch may take, within the deadline."""
        wait = _LOCK_SECONDS if self.deadline is None else self.deadline.remaining()
        with disk.lock(self.cache / f"{self.path.name}.lock", timeout=min(_LOCK_SECONDS, wait)):
            if not self.path.exists():
                self.cache.mkdir(parents=True, exist_ok=True)
                # An empty helper list keeps stored credentials out of the clone.
                self._clone()
            else:
                self._own()
            heads = [*pulls, *([] if number is None else [number])]
            if heads:
                self._fetch(*(f"+refs/pull/{n}/head:refs/review/{n}" for n in dict.fromkeys(heads)))
            for ref in refs:
                self._fetch(ref)

    def _own(self) -> None:
        """Raises `errors.Error` unless the clone in the cache is this repository's. The folder is
        named `owner-name`, which `foo-bar/baz` and `foo/bar-baz` share, and a review of one must
        never read the other's code, nor that of a repository of the same name on another host."""
        origin = self.git("config", "remote.origin.url").removesuffix(".git").rstrip("/")
        if "/".join(origin.split("/")[-2:]).lower() != self.repo.lower():
            raise errors.Error(
                f"the clone at {self.path} is of another repository, not {self.repo}: the two "
                "names give the same folder, so one home cannot review both"
            )
        if origin.lower() != self.url.lower():
            raise errors.Error(
                f"the clone at {self.path} is of {origin}, not {self.url}: delete it to clone again"
            )

    def _clone(self) -> None:
        """Clones beside the target and renames, so a killed clone leaves no partial directory."""
        partial = Path(tempfile.mkdtemp(prefix=".clone-", dir=self.cache))
        try:
            self._run(
                ["git", "-c", "credential.helper=", "clone", "--bare", self.url, str(partial)],
                remote=True,
            )
            partial.rename(self.path)
        finally:
            shutil.rmtree(partial, ignore_errors=True)

    def _fetch(self, *specs: str) -> None:
        self._run(
            [
                "git",
                "-c",
                "credential.helper=",
                f"--git-dir={self.path}",
                "fetch",
                "origin",
                *specs,
            ],
            remote=True,
        )

    def measure(self, sha: str) -> None:
        """Raises `errors.TooLarge` when the tree of `sha` is past `SNAPSHOT_FILES` or
        `SNAPSHOT_BYTES`. It reads the sizes git records and no file."""
        listed = self.git("ls-tree", "-r", "-l", "-z", sha, strip=False).split("\0")
        sizes = [entry.split(None, 4)[3] for entry in listed if entry]
        total = sum(int(size) for size in sizes if size.isdigit())
        if len(sizes) > SNAPSHOT_FILES or total > SNAPSHOT_BYTES:
            raise errors.TooLarge(
                f"the tree of {sha} holds {len(sizes)} files and {total // 1024**2} MB, past the"
                f" snapshot's {SNAPSHOT_FILES} files or {SNAPSHOT_BYTES // 1024**2} MB"
            )

    def snapshot(self, sha: str, destination: Path) -> None:
        """Writes the tree of `sha` to the new directory `destination`, every file as committed,
        with no `.git` and no link but one to a file of the tree. A tree `measure` refuses writes
        nothing."""
        self.measure(sha)
        destination.mkdir(parents=True, exist_ok=False)
        # `git archive` writes only the selected tree, so the snapshot shares no writable `.git`.
        archive = destination.parent / (destination.name + ".tar")
        attributes = self.path / "info" / "attributes"
        if disk.peek(attributes) != _ATTRIBUTES.decode():
            disk.replace(attributes, _ATTRIBUTES, mode=0o644)
        self.git("archive", "--format=tar", "-o", str(archive), sha)
        try:
            with tarfile.open(archive) as data:
                data.extractall(destination, filter=_member)
        finally:
            archive.unlink(missing_ok=True)
        # Each stage copies the tree following its links. A link to a folder of the tree
        # (`loop -> .`) would copy the tree into itself until the disk fills, and one that names
        # nothing fails the copy. What a link names stays in the tree; only the link goes. Taking
        # one link out can leave another naming nothing, so the tree is walked until none goes.
        root = destination.resolve()
        while True:
            gone = 0
            for folder, names, files in os.walk(destination):
                for name in [*names, *files]:
                    path = Path(folder, name)
                    if path.is_symlink() and not _within(path, root):
                        path.unlink()
                        gone += 1
            if not gone:
                break

    def diff(self, before: str, after: str) -> str:
        """Returns the patch from `before` to `after` as GitHub shows a pull request's diff. One
        past `DIFF_BYTES` raises `errors.TooLarge`."""
        # Rename detection matches GitHub's PR diff, so only lines GitHub shows become anchors.
        args = ["diff", "--no-ext-diff", "--find-renames", "--unified=3", before, after, "--"]
        try:
            return self.git(*args, strip=False, most=DIFF_BYTES)
        except errors.TooLarge as error:
            raise errors.TooLarge(
                f"the diff from {before} to {after} is over {DIFF_BYTES // 1024**2} MB"
            ) from error

    def commit(
        self, onto: str, patch: str, parents: Sequence[str], message: str, author: str, when: str
    ) -> str:
        """Returns a commit of the tree of `onto` with `patch` applied, on `parents`, by `author` at
        `when`; an empty `patch` keeps the tree as it is. The same inputs make the same commit."""
        name = author.partition("@")[0]
        signed = {"NAME": name, "EMAIL": author, "DATE": when}
        stamp = {f"GIT_{who}_{k}": v for who in ("AUTHOR", "COMMITTER") for k, v in signed.items()}
        with tempfile.TemporaryDirectory(dir=self.cache) as scratch:
            index = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
            self.git("read-tree", onto, env=index)
            if patch:
                self.git("apply", "--cached", "--whitespace=nowarn", "-", stdin=patch, env=index)
            tree = self.git("write-tree", env=index)
        sides = [arg for sha in parents for arg in ("-p", sha)]
        return self.git("commit-tree", tree, *sides, stdin=message, env=stamp)

    def parents(self, sha: str) -> list[str]:
        """Returns the parents of `sha` in order, the first parent first."""
        return self.git("rev-parse", sha + "^@").split()

    def message(self, sha: str) -> str:
        """Returns the full commit message of `sha`, subject and body."""
        return self.git("log", "-1", "--format=%B", sha)

    def url_of(self, repo: str) -> str:
        """Returns the address of `repo` on the same host."""
        return f"{self.remote}/{named(repo)}"

    def remote_head(self, url: str, branch: str) -> str | None:
        """Returns the commit `branch` points at in the repository at `url`, or `None` when the
        branch is absent."""
        found = self._run(
            ["git", "-c", "credential.helper=", "ls-remote", url, f"refs/heads/{branch}"],
            remote=True,
        )
        return found.split()[0] if found else None

    def push(self, url: str, sha: str, branch: str, was: str | None) -> None:
        """Sets `branch` at `url` to `sha`, only while it still points at `was`, or while it is
        absent when `was` is `None`. A refusal for good raises `Denied`, or `Secret`."""
        ref = f"refs/heads/{branch}"
        lease = f"--force-with-lease={ref}:{was or ''}"
        try:
            self._run(
                [
                    "git",
                    "-c",
                    "credential.helper=",
                    f"--git-dir={self.path}",
                    "push",
                    lease,
                    url,
                    f"{sha}:{ref}",
                ],
                remote=True,
            )
        except errors.Error as error:
            if reason := denied(str(error)):
                refused = Secret if _SECRET.search(str(error)) else Denied
                raise refused(reason) from error
            raise

    def parent(self, sha: str) -> str:
        """Returns the first parent of `sha`. A root commit raises `errors.Error`."""
        return self.git("rev-parse", sha + "^")

    def before(self, sha: str, tip: str) -> str:
        """Returns the parent of `sha` its change is read against: for a merge, the one that landed
        on `tip`, so the diff shows what the branch makes of the base, a change it undoes included,
        and not what the base gained. Else it is the first parent."""
        parents = self.parents(sha)
        for parent in parents if parents[1:] else ():
            if not self.git("rev-list", "-n1", parent, f"^{tip}"):
                return parent
        return self.parent(sha)

    def merge_base(self, base: str, head: str) -> str:
        """Returns the best common ancestor of `base` and `head`. Two unrelated histories raise
        `errors.Error`."""
        return self.git("merge-base", base, head)

    def patch_ids(self, base: str, head: str) -> dict[str, str]:
        """Returns the stable patch ID of every non-merge commit in `base..head`, by commit, in one
        pass."""
        log = self.git(
            "log",
            "--no-merges",
            "-p",
            "--format=commit %H",
            "--no-ext-diff",
            "--no-renames",
            f"{base}..{head}",
        )
        if not log.strip():
            return {}
        pairs = self._run(["git", "patch-id", "--stable"], stdin=log + "\n")
        return {
            sha: ident
            for ident, sha in (line.split() for line in pairs.splitlines() if line.strip())
        }

    def subject(self, sha: str) -> str:
        """Returns the first line of the commit message of `sha`."""
        return self.git("log", "-1", "--format=%s", sha)

    def commits(self, base: str, head: str, *, merges: bool = False) -> list[Commit]:
        """Returns the non-merge commits in `base..head`, newest first, with subject and touched
        paths. With `merges`, merge commits as well, once for each parent, with the paths it left
        unlike that parent."""
        # With `-z` git ends the subject and each path with a NUL and quotes no path, so one with
        # a tab or a newline comes as it is named. The first path follows a newline, and the
        # format's own NUL leaves an empty piece before each commit, which no path is.
        log = self.git(
            "log",
            "-m" if merges else "--no-merges",
            "--no-renames",
            "--name-only",
            "-z",
            "--format=%x00%H%x1f%s",
            f"{base}..{head}",
            strip=False,
        )
        records: list[tuple[str, list[str]]] = []
        pieces = iter(log.split("\0"))
        for piece in pieces:
            if not piece:
                records.append((next(pieces, ""), []))
            elif records:
                paths = records[-1][1]
                paths.append(piece if paths else piece.removeprefix("\n"))
        found = []
        for line, paths in records:
            sha, _, subject = line.partition("\x1f")
            if sha:
                found.append(Commit(sha, subject, frozenset(paths)))
        return found

    def changed(self, before: str, after: str) -> list[str]:
        """Returns the paths that differ between `before` and `after`. A rename lists both its old
        and its new path."""
        listed = self.git("diff", "--name-only", "--no-renames", "-z", before, after, strip=False)
        return [path for path in listed.split("\0") if path]


def read_patch(path: Path) -> str:
    """Reads a patch file as written, a lone carriage return kept. Reading it as text would make
    one a newline and shift every line number after it."""
    return path.read_bytes().decode("utf-8", "replace")


def lines(patch: str) -> dict[tuple[str, int, str], str]:
    """Returns the text at each line coordinate the inline-review contract accepts."""
    result: dict[tuple[str, int, str], str] = {}
    for file in diff.files(patch):
        for line in file.lines():
            if file.new and line.new is not None:
                result[(file.new, line.new, "RIGHT")] = line.text
            if file.old and line.old is not None:
                result[(file.old, line.old, "LEFT")] = line.text
    return result


def anchors(patch: str) -> set[tuple[str, int, str]]:
    """Returns the line coordinates the inline-review contract accepts."""
    return set(lines(patch))


def validate_anchors(result: Mapping[str, Any], patch: str) -> None:
    """Raises `errors.ContractError` when an inline comment in `result["post"]` names a line
    `patch` does not show, since GitHub rejects such a comment. A comment with scope `pr` has no
    line and passes."""
    valid = anchors(patch)
    for c in result["post"]:
        if c.get("scope") == "pr":
            continue
        if (c["path"], c["line"], c["side"]) not in valid:
            raise errors.ContractError(
                f"anchor is outside the reviewed diff: {c['path']}:{c['line']}"
            )


_LOCKFILES = {
    "Cargo.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "flake.lock",
    "uv.lock",
    "poetry.lock",
    "composer.lock",
    "Gemfile.lock",
}
# Where a locked package comes from: a key whose whole value names its source or the revision
# of one, or any address.
_SOURCE_KEY = re.compile(
    r'\s*+(?:-\s*+)?["\']?(?:source|registry|remote|index|type|owner|repo|git|url|revision'
    r'|resolved_reference|reference)["\']?\s*[:=]\s*(.*)'
)
# A scheme is looked for once in each run of the characters it may hold: starting again at every
# word of a long run would take time quadratic in its length.
_ADDRESS = re.compile(
    r"(?<![a-z0-9+.-])(?:(?!\b[a-z])[a-z0-9+.-])*+([a-z][a-z0-9+.-]*+://[^\s\"',}\]]+)"
    r"|\b((?:file|link|patch|portal|exec):)"
)
# A git source in full, its revision included: another commit of the same repository, perhaps
# one only a fork carries, is another source.
_GIT = re.compile(r"\b(?:git(?:\+[a-z]+)?://|(?:github|gitlab|bitbucket):)[^\s\"',}\]]+")
# An archive of a repository at a commit, whose path names the commit.
_ARCHIVE = re.compile(r"^codeload\.|/(?:archive|tarball|zipball|tar\.gz|zip)/")
_CREDENTIALS = re.compile(r"(://)[^/@\s]*@")
# The lockfiles whose entries a registry's tarball resolves, by the package each entry names.
_RESOLVED = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml"}
_JSON_ENTRY = re.compile(r'\s*"([^"]+)"\s*:\s*\{\s*')
_JSON_CLOSE = re.compile(r"\s*\},?\s*")
_MANIFESTS = {"Cargo.toml", "pyproject.toml"}
_VERSIONED = {"Cargo.toml", "package.json", "pyproject.toml"}
_OWN_SECTIONS = {"package", "workspace.package", "project", "tool.poetry"}
_VERSION = r'(\s*["\']?version["\']?\s*[:=]\s*["\']?)\d+\.\d+\.\d+(?:[-+][\w.-]+)?(["\']?,?\s*)'
_CRON = r'(\s*+(?:-\s*+)?cron:\s*["\'])[^"\']+(["\']\s*)'


def _own_version(hunk: list[diff.Line]) -> bool:
    """Returns whether every changed line of `hunk` sits in the package's own section, by a section
    header the hunk shows. A version line counts only there."""
    section = None
    for line in hunk:
        header = re.fullmatch(r"\s*\[([^\]]+)\]\s*", line.text)
        if header:
            section = header.group(1).strip()
        elif line.kind is not diff.Kind.CONTEXT and section not in _OWN_SECTIONS:
            return False
    return True


def _origin(address: str) -> str:
    """Returns the source an address names, its credentials left out: the whole address of a git
    repository or an archive of one, the server and package of a registry's tarball, and the
    server of anything else."""
    address = _CREDENTIALS.sub(r"\1", address)
    scheme, _, rest = address.partition("://")
    host, _, path = rest.partition("/")
    if not rest or scheme.startswith("git") or _ARCHIVE.search(f"{host}/{path}"):
        return address
    if package := _package(address):
        return f"{scheme}://{host}/{package}"
    return f"{scheme}://{host}"


def _package(address: str) -> str | None:
    """Returns the package a registry's tarball, `<server>/<package>/-/<file>`, belongs to."""
    path = address.partition("://")[2].partition("/")[2]
    package, tarball, _ = path.partition("/-/")
    return urllib.parse.unquote(package) if tarball and package else None


def _addresses(text: str) -> list[str]:
    return [address or protocol for address, protocol in _ADDRESS.findall(text)]


def _origins(text: str) -> set[str]:
    if keyed := _SOURCE_KEY.fullmatch(text):
        return {_CREDENTIALS.sub(r"\1", keyed.group(1).rstrip(", "))}
    return {_origin(a) for a in _addresses(text)} | {
        _CREDENTIALS.sub(r"\1", g) for g in _GIT.findall(text)
    }


def _named(header: str) -> str:
    """Returns the package a yarn or pnpm entry's header names, an alias's target for an alias."""
    spec = header.strip().removesuffix(":").split(",")[0].strip().strip("\"'").lstrip("/")
    spec = spec.split("@npm:", 1)[-1]
    at = spec.find("@", 1)
    return spec[:at] if at > 0 else spec.rpartition("/")[0] or spec


def _misresolved(file: diff.File) -> bool:
    """Returns whether an added line resolves an entry of a npm, yarn or pnpm lockfile to a
    registry's tarball of another package, or one whose entry the patch does not show."""
    json = Path(file.new or "").name == "package-lock.json"
    for hunk in file.hunks:
        shown = [line for line in hunk if line.kind is not diff.Kind.REMOVED]
        entries: list[str] = []
        # The lines the current one is nested under, each with its indent, the nearest last.
        above: list[tuple[int, str]] = []
        for line in shown:
            depth = len(line.text) - len(line.text.lstrip())
            if line.text.strip():
                while above and above[-1][0] >= depth:
                    above.pop()
                above.append((depth, line.text))
            if json and (entry := _JSON_ENTRY.fullmatch(line.text)):
                entries.append(entry.group(1).rpartition("node_modules/")[2])
            elif json and _JSON_CLOSE.fullmatch(line.text) and entries:
                entries.pop()
            if line.kind is not diff.Kind.ADDED:
                continue
            for address in _addresses(line.text):
                if (package := _package(address)) is None:
                    continue
                if json:
                    owner = entries[-1] if entries else None
                else:
                    header = above[-2][1] if len(above) > 1 else ""
                    owner = _named(header) if header.rstrip().endswith(":") else None
                if owner != package:
                    return True
    return False


def _unshown(tree: Path, file: diff.File) -> set[str]:
    """Returns what the lines of `file` that the patch does not show name, read from the head
    `tree`: the patch left each of them as it was."""
    path = tree / (file.new or "")
    if not path.is_file() or not path.resolve().is_relative_to(tree.resolve()):
        return set()
    shown = {line.new for line in file.lines()}
    lines = text.git_lines(path.read_bytes())
    return {o for at, line in enumerate(lines, 1) if at not in shown for o in _origins(line)}


def lock_sources(patch: str, tree: Path | None = None) -> tuple[str, ...]:
    """Returns the lockfiles `patch` changes whose added lines name a source, registry, server,
    registry package or revision no removed or unchanged line of the same file names, such as a
    crate moved from its registry to a git repository, a git dependency or an archive of a
    repository moved to another revision, or a npm, yarn or pnpm entry resolved to a registry's
    tarball of another package. A version or checksum within the same registry changes none.

    A patch shows only the unchanged lines beside its changes. Given the head `tree`, the rest of
    the file counts too, so a package added from the registry the others come from is no move."""
    found = []
    for file in diff.files(patch):
        if file.new is None or file.old is None or Path(file.new).name not in _LOCKFILES:
            continue
        added, known = set(), set()
        for line in file.lines():
            (added if line.kind is diff.Kind.ADDED else known).update(_origins(line.text))
        if tree is not None and added - known:
            known |= _unshown(tree, file)
        name = Path(file.new).name
        # Cargo escapes nothing it writes, so an escape spells a source to keep it from being read.
        escaped = name == "Cargo.lock" and any(
            "\\" in line.text for line in file.lines() if line.kind is diff.Kind.ADDED
        )
        if added - known or escaped or (name in _RESOLVED and _misresolved(file)):
            found.append(file.new)
    return tuple(found)


def trivial_diff(patch: str) -> bool:
    """Returns whether `patch` changes only lockfiles within their sources, the package's own
    version and CI cron values, which skip review.

    Whitespace, dependency versions, an uncertain parse or any mixed change get a deep review.
    """
    files = list(diff.files(patch))
    if not files or lock_sources(patch):
        return False
    for file in files:
        opaque = ("GIT binary patch", "Binary files", "new file mode", "deleted file mode")
        if file.new is None or any(marker in file.text for marker in opaque):
            return False
        path = file.new
        name = Path(path).name
        if name in _LOCKFILES:
            continue
        if not file.hunks or "old mode" in file.text:
            return False
        for hunk in file.hunks:
            if name in _MANIFESTS and not _own_version(hunk):
                return False
            old = [x.text for x in hunk if x.kind is diff.Kind.REMOVED]
            new = [x.text for x in hunk if x.kind is diff.Kind.ADDED]
            if path.startswith(".github/workflows/"):
                pattern = _CRON
            else:
                pattern = _VERSION if name in _VERSIONED else None
            if not pattern or not old or len(old) != len(new):
                return False
            pairs = [
                (re.fullmatch(pattern, a), re.fullmatch(pattern, b))
                for a, b in zip(old, new, strict=True)
            ]
            if not all(a and b and a.groups() == b.groups() for a, b in pairs):
                return False
    return True

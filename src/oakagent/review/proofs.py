"""The proofs that release a guard's hold with no person: possible hidden code the harness shows
inert, and a moved dependency that passes a mechanical source rule.

A blob is inert when it decodes to bytes that are neither text nor a known packed or executable
format, so it cannot hold code a reader would miss. A long line is never proven inert: telling that
no build reads a file would mean running cargo metadata or evaluating the flake over the pull
request's own configuration, outside the VM, so that hit always stands.

A dependency passes when its new source is the default registry with the registry's checksum, or
a git repository that is the crate's `repository` on crates.io at a revision that is a tag or lies
on the repository's default branch. Any other move holds the ACK.
"""

import base64
import binascii
import http.client
import json
import re
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from oakagent.basis import diff, disk, errors, github, text
from oakagent.review import guard

RECORD = "proofs.json"
DEFAULT = frozenset(
    {"registry+https://github.com/rust-lang/crates.io-index", "sparse+https://index.crates.io/"}
)
INDEX = "https://index.crates.io"
API = "https://crates.io/api/v1/crates"
SECONDS = 30
# The names crates.io accepts.
CRATE = re.compile(r"[A-Za-z0-9_-]+")
# Decoded bytes this printable are text, which may be code.
PRINTABLE = 0.8
# The leading bytes of compressed archives and executables, which may unpack to code.
PACKED = (
    b"\x1f\x8b",
    b"\x78\x01",
    b"\x78\x5e",
    b"\x78\x9c",
    b"\x78\xda",
    b"BZh",
    b"\xfd7zXZ\x00",
    b"\x28\xb5\x2f\xfd",
    b"PK\x03\x04",
    b"7z\xbc\xaf\x27\x1c",
    b"\x7fELF",
    b"\x00asm",
    b"MZ",
    b"\xca\xfe\xba\xbe",
    b"\xcf\xfa\xed\xfe",
    b"\xce\xfa\xed\xfe",
)

Fetch = Callable[[str], bytes | None]


def read_as_data(root: Path) -> int:
    """Returns how many encoded blobs the live proofs of the run at `root` read as data: bytes
    that are neither text nor packed. Such a blob holds nothing and is posted nowhere, though
    code elsewhere could still decode it into something that runs, so the ACK counts it."""
    record = disk.read(root / RECORD, None)
    live = isinstance(record, dict) and record.get("live")
    return len(record.get("inert") or []) if live and isinstance(record, dict) else 0


def decoded(blob: str) -> bytes | None:
    """Returns the bytes a hex, base64 or base64url blob decodes to, or None when it is none."""
    if len(blob) % 2 == 0 and all(c in "0123456789abcdefABCDEF" for c in blob):
        return bytes.fromhex(blob)
    padded = blob + "=" * (-len(blob) % 4)
    for alphabet in (None, b"-_"):
        try:
            return base64.b64decode(padded, altchars=alphabet, validate=True)
        except (binascii.Error, ValueError):
            continue
    return None


def readable(data: bytes) -> bool:
    """Returns whether `data` reads as text: mostly printable ASCII, or UTF-16 whose every other
    byte is zero."""

    def printable(part: bytes) -> bool:
        shown = sum(32 <= b < 127 or b in (9, 10, 13) for b in part)
        return bool(part) and shown >= PRINTABLE * len(part)

    wide = any(data[i::2].count(0) >= PRINTABLE * len(data[i::2]) for i in (0, 1))
    return printable(data) or (wide and (printable(data[::2]) or printable(data[1::2])))


def inert(hit: guard.Hit, tree: Path) -> bool:
    """Returns whether a hit is proven inert: an encoded blob each of whose blobs on that line of
    `tree` decodes to bytes neither text nor packed."""
    if hit.kind != "blob":
        return False
    path = tree / hit.path
    if not path.is_file() or not path.resolve().is_relative_to(tree.resolve()):
        return False
    lines = text.git_lines(path.read_bytes())
    if not 1 <= hit.line <= len(lines):
        return False
    blobs = [found.group() for found in guard.ENCODED.finditer(lines[hit.line - 1])]
    found = [decoded(blob.rstrip("=")) for blob in blobs]
    return bool(found) and all(
        data is not None and not readable(data) and not data.startswith(PACKED) for data in found
    )


def fetch(url: str) -> bytes | None:
    """Returns the body at `url`, or None when it is not found. Any other failure raises
    `errors.Unavailable`, so the pull request waits for a later tick."""
    request = urllib.request.Request(url, headers={"User-Agent": "oakagent"})
    try:
        with urllib.request.urlopen(request, timeout=SECONDS) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise errors.Unavailable(f"{url}: {error}") from error
    except (OSError, http.client.HTTPException) as error:
        raise errors.Unavailable(f"{url}: {error}") from error


def answered(body: bytes, url: str) -> Any:
    """Returns the JSON value `url` answered with. An answer that is no JSON raises
    `errors.Unavailable`, as a registry that did not answer does."""
    try:
        return json.loads(body)
    except ValueError as error:
        raise errors.Unavailable(f"{url}: {error}") from error


def indexed(name: str) -> str:
    """Returns the path of a crate in the sparse index."""
    name = name.lower()
    if len(name) <= 2:
        return f"{len(name)}/{name}"
    if len(name) == 3:
        return f"3/{name[0]}/{name}"
    return f"{name[:2]}/{name[2:4]}/{name}"


def address(url: str) -> str:
    """Returns a repository's address as compared, in lowercase as GitHub reads it: no scheme,
    query, `.git` or trailing slash."""
    parts = urllib.parse.urlsplit(url.strip().lower())
    return f"{parts.netloc}{parts.path.rstrip('/').removesuffix('.git')}"


def registered(name: str, version: str, checksum: str, get: Fetch) -> str:
    """Returns why a crate from the default registry fails the rule, or an empty string."""
    url = f"{INDEX}/{indexed(name)}"
    lines = [line for line in (get(url) or b"").splitlines() if line.strip()]
    entries = [e for e in (answered(line, url) for line in lines) if isinstance(e, dict)]
    listed = next((e for e in entries if e.get("vers") == version), None)
    if listed is None:
        return "is not in the default registry"
    return "" if listed.get("cksum") == checksum else "has a checksum the registry does not list"


def landed(owner: str, repo: str, rev: str, forge: github.Client) -> bool:
    """Returns whether `rev` lies on the default branch of a GitHub repository or is a tag."""
    branch = forge.get(f"/repos/{owner}/{repo}").get("default_branch")
    try:
        compared = forge.get(f"/repos/{owner}/{repo}/compare/{branch}...{rev}")
    except github.APIError:
        compared = {}
    if compared.get("status") in ("behind", "identical"):
        return True
    tags = forge.pages(f"/repos/{owner}/{repo}/tags")
    return any((tag.get("commit") or {}).get("sha") == rev for tag in tags)


def fetched(name: str, rev: str, url: str, get: Fetch, forge: github.Client) -> str:
    """Returns why a crate from a git source fails the rule, or an empty string."""
    listing = f"{API}/{name}"
    told = answered(body, listing) if (body := get(listing)) else None
    crate = told.get("crate") if isinstance(told, dict) else None
    repository = crate.get("repository") if isinstance(crate, dict) else None
    if not isinstance(repository, str) or not repository:
        return "names no repository on crates.io to compare its git source with"
    if address(url) != address(repository):
        return f"comes from {url}, not the repository crates.io names ({repository})"
    host, _, path = address(url).partition("/")
    owner, _, repo = path.partition("/")
    if host != "github.com" or not repo or "/" in repo:
        return "comes from a git host whose branches the rule cannot read"
    if not rev or not landed(owner, repo, rev, forge):
        return f"is at {rev[:12] or 'no revision'}, neither a tag nor on the default branch"
    return ""


def _text(value: Any) -> str:
    """Returns a lockfile's value when it is text, else none: TOML gives any type."""
    return value if isinstance(value, str) else ""


def before(file: diff.File, head: str) -> str:
    """Returns the text of `file` before the patch, from `head`, its text after it."""
    added: set[int] = set()
    removed: dict[int, list[str]] = {}
    for hunk in file.hunks:
        at = next((line.new for line in hunk if line.new is not None), 1) - 1
        for line in hunk:
            if line.new is None:
                removed.setdefault(at, []).append(line.text)
                continue
            at = line.new
            if line.kind is diff.Kind.ADDED:
                added.add(at)
    lines = list(removed.get(0, []))
    for number, line in enumerate(head.split("\n"), 1):
        lines += [] if number in added else [line]
        lines += removed.get(number, [])
    return "\n".join(lines)


def locked(lock: str) -> list[dict[str, Any]]:
    """Returns the packages of a `Cargo.lock` that name a source, those of a patch no package uses
    included."""
    read = tomllib.loads(lock)
    patch = read.get("patch")
    unused = patch.get("unused") if isinstance(patch, dict) else None
    listed = [
        *(found if isinstance(found := read.get("package"), list) else []),
        *(unused if isinstance(unused, list) else []),
    ]
    return [p for p in listed if isinstance(p, dict) and "source" in p]


def moved(patch: str, sources: Iterable[str], tree: Path) -> list[dict[str, Any]]:
    """Returns each package a lockfile in `sources` moves, from the lockfile at the head `tree`: its
    lockfile, line, name, version, source and checksum. A package moved when the lockfile before
    the patch held none of its name from its source, however either spells it. A lockfile other
    than `Cargo.lock`, or one whose moved packages cannot be read, is one entry with no name."""
    found: list[dict[str, Any]] = []
    for file in diff.files(patch):
        if file.new is None or file.new not in sources:
            continue
        added = {
            line.text.strip(): line.new for line in file.lines() if line.kind is diff.Kind.ADDED
        }
        packages: list[dict[str, Any]] = []
        known: set[str] = set()
        if PurePosixPath(file.new).name == "Cargo.lock":
            try:
                head = (tree / file.new).read_bytes().decode()
                packages = locked(head)
                known = {repr((p.get("name"), p["source"])) for p in locked(before(file, head))}
            except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
                packages = []
        listed = [
            {
                "lock": file.new,
                "line": added.get(f'source = "{p["source"]}"') or 0,
                "name": _text(p.get("name")),
                "version": _text(p.get("version")),
                "source": _text(p["source"]),
                "checksum": _text(p.get("checksum")),
            }
            for p in packages
            if repr((p.get("name"), p["source"])) not in known
        ]
        found += listed or [{"lock": file.new, "line": 0, "name": ""}]
    return found


def checked(package: Mapping[str, Any], get: Fetch, forge: github.Client) -> str:
    """Returns why a moved package fails the source rule, or an empty string."""
    if not package.get("name"):
        return "moves a package to another source the rule cannot read"
    # The name is the lockfile's and goes into the registry's addresses.
    if not CRATE.fullmatch(package["name"]):
        return "has a name no crate of the default registry has"
    source = package["source"]
    if source in DEFAULT:
        return registered(package["name"], package["version"], package["checksum"], get)
    if source.startswith("git+"):
        url, _, rev = source.removeprefix("git+").partition("#")
        return fetched(package["name"], rev, url.split("?")[0], get, forge)
    return "comes from neither the default registry nor a git repository"


def sources(
    patch: str, held: Sequence[str], tree: Path, forge: github.Client, get: Fetch = fetch
) -> list[dict[str, Any]]:
    """Returns every package the lockfiles in `held` move, each with `problem`, why it fails the
    source rule, empty when it passes."""
    return [p | {"problem": checked(p, get, forge)} for p in moved(patch, held, tree)]

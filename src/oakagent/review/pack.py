"""Everything a review reads, captured once for one snapshot and pinned to its SHAs."""

import dataclasses
import json
import re
import urllib.parse
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from oakagent import config
from oakagent.basis import corpora, disk, errors, identity, log, stage
from oakagent.basis.config import Corpus
from oakagent.basis.corpora import Entry
from oakagent.basis.privacy import Visibility
from oakagent.basis.repository import Repository
from oakagent.review import doc_comments, questions
from oakagent.review.context import Context, clone, visibility
from oakagent.review.run import Run
from oakagent.snapshot import Record, Snapshot

INSTRUCTIONS = frozenset(
    {"AGENTS.md", "REVIEW.md", "CONTRIBUTING.md", ".github/copilot-instructions.md"}
)
# A repository's own corpora, one folder each: `corpus.json`, `source/` and an optional `SKILL.md`.
CORPORA = ".oakagent/corpora"
CORPUS_BYTES = 20 * 2**20
CORPUS_FILES = 2000
# GitHub lists at most this many commits of a pull request, the oldest ones.
LISTED = 250
STACK_DEPTH = 4
BELOW_DEPTH = 12


@dataclasses.dataclass
class Pack:
    """A pull request captured at one snapshot: its GitHub records, its fetched repository, and the
    folders each sample copies. `instructions` come from the base commit, so the pull request cannot
    change the instructions it is reviewed by."""

    commits: list[dict[str, Any]]
    comments: dict[str, list[Any]]
    git: Repository
    tip: str
    patch: str
    instructions: Path
    context: Path
    pool: Path
    corpora: dict[str, Entry] = dataclasses.field(default_factory=dict)


def local(pr: Mapping[str, Any]) -> bool:
    """Returns whether the pull request's branch lives in the repository it targets, not in a
    fork."""
    target = ((pr.get("base") or {}).get("repo") or {}).get("full_name")
    head = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
    return target is not None and head == target


def below(initial: Mapping[str, Any], open_prs: list[dict[str, Any]]) -> list[int]:
    """Returns the numbers of the open pull requests this one is stacked on, nearest first, at any
    depth."""
    found: list[int] = []
    current = initial
    for _ in range(BELOW_DEPTH):
        matches = [
            p
            for p in open_prs
            if p["number"] not in [*found, initial["number"]]
            and p.get("head", {}).get("ref") == current["base"]["ref"]
            and local(p)
        ]
        if len(matches) != 1:
            break
        current = matches[0]
        found.append(current["number"])
    return found


def sharing(
    ctx: Context,
    repo: str,
    number: int,
    commits: list[dict[str, Any]],
    open_prs: list[dict[str, Any]],
) -> list[int]:
    """Returns the numbers of the other open pull requests that carry one of this one's commits.
    A pull request based on the default branch can hold another's commits without being stacked
    on it, and a comment on those commits there is one the bot already made here."""
    mine = {c["sha"] for c in commits}
    others = [p for p in open_prs if p["number"] != number and local(p)]
    folder = ctx.store.root / "pr-commits" / repo.replace("/", "-")
    found = [p["number"] for p in others if mine & _commits(ctx, repo, p, folder)]
    # Only the open pull requests' lists are read again, so the others are deleted rather than
    # left to grow the folder.
    keep = {f"{_cache_key(p)}.json" for p in open_prs}
    for path in folder.glob("*.json") if folder.is_dir() else ():
        if path.name not in keep:
            path.unlink(missing_ok=True)
    return found


def _cache_key(pr: Mapping[str, Any]) -> str:
    return f"{pr['head']['sha']}-{(pr.get('base') or {}).get('sha', '')}"


def _commits(ctx: Context, repo: str, pr: Mapping[str, Any], folder: Path) -> set[str]:
    """Returns the pull request's commits, cached by head and base. The cached list holds while
    neither moves."""
    path = folder / f"{_cache_key(pr)}.json"
    cached = disk.read(path, None)
    if cached is None:
        cached = [c["sha"] for c in ctx.github.pages(f"/repos/{repo}/pulls/{pr['number']}/commits")]
        disk.write(path, cached)
    return set(cached)


def trusted_comment(ctx: Context, item: Mapping[str, Any]) -> bool:
    """Returns whether a comment is the bot's own or by a trusted person."""
    return ctx.config.github.heard(
        identity.author(item), item.get("author_association"), ctx.identity.login
    )


def _reply(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": item["id"],
        "author": identity.author(item),
        "body": item.get("body", ""),
    }


def stack_comments(
    ctx: Context, repo: str, numbers: list[int]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Returns the bot's comments on the given pull requests twice: once with every reply each
    got, and once with only the trusted people's replies."""
    said, kept = [], []
    for number in numbers:
        inline = ctx.github.pages(f"/repos/{repo}/pulls/{number}/comments")
        for root in (
            c for c in inline if identity.is_self(c, ctx.identity) and not c.get("in_reply_to_id")
        ):
            replies = [
                c
                for c in inline
                if c.get("in_reply_to_id") == root["id"] and not identity.is_self(c, ctx.identity)
            ]
            entry = {
                "id": root["id"],
                "pull": number,
                "path": root.get("path"),
                "line": root.get("line") or root.get("original_line"),
                "body": root.get("body", ""),
                "url": root.get("html_url"),
            }
            said.append(entry | {"replies": [_reply(c) for c in replies]})
            kept.append(
                entry | {"replies": [_reply(c) for c in replies if trusted_comment(ctx, c)]}
            )
    return said, kept


def _replies(said: list[dict[str, Any]]) -> int:
    return sum(len(c["replies"]) for c in said)


def stack(
    ctx: Context, repo: str, initial: Mapping[str, Any], open_prs: list[dict[str, Any]]
) -> list[Record]:
    """Returns the snapshots of the open pull requests this one is stacked on, nearest first, up to
    `STACK_DEPTH`. The walk stops where no single open pull request of the repository heads the base
    branch."""
    lineage: list[Record] = []
    seen = {initial["number"]}
    current = initial
    for _ in range(STACK_DEPTH):
        matches = [
            p
            for p in open_prs
            if p["number"] not in seen
            and p.get("head", {}).get("ref") == current["base"]["ref"]
            and (p.get("head", {}).get("repo") or {}).get("full_name") == repo
        ]
        if len(matches) != 1:
            break
        current = ctx.github.get(f"/repos/{repo}/pulls/{matches[0]['number']}")
        seen.add(current["number"])
        lineage.append(Snapshot.from_pr(current).as_dict())
    return lineage


def base_tip(ctx: Context, snapshot: Snapshot) -> str:
    """Returns the base branch's current tip, since a newer version of a commit may have landed
    after the push."""
    try:
        value = ctx.github.get(
            f"/repos/{snapshot.repo}/commits/{urllib.parse.quote(snapshot.base_ref, safe='')}"
        )
    except errors.Error:
        return snapshot.base
    sha = value.get("sha") if isinstance(value, dict) else None
    return sha if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) else snapshot.base


def _context_repos(ctx: Context, target: Path, reviewed: Visibility) -> list[dict[str, Any]]:
    """Snapshots the context repositories into `target`. A private one is left out of a public
    repository's review, because every stage reads the context, including stages given untrusted
    comments and a route out. In a private repository's review, a private context repository
    informs the review but is never cited."""
    result = []
    for repo in ctx.config.github.context_repos:
        about = ctx.github.get(f"/repos/{repo}")
        private = Visibility.of(about.get("private")) is Visibility.PRIVATE
        if private and reviewed is Visibility.PUBLIC:
            log.info(f"private context {repo} left out of a public review")
            continue
        ref = ctx.config.github.context_refs.get(repo) or about["default_branch"]
        sha = ctx.github.get(f"/repos/{repo}/commits/{ref}")["sha"]
        git = clone(ctx, repo)
        git.fetch(refs=(sha,))
        try:
            git.snapshot(sha, target / repo.replace("/", "-"))
        except errors.TooLarge as error:
            # The operator's setting to change, so it is not final for the pull request.
            raise errors.Error(f"context repository {repo}: {error}") from error
        result.append({"repo": repo, "ref": ref, "sha": sha, "private": private})
    return result


def _corpus(folder: Path, repo: str) -> Corpus:
    manifest = json.loads((folder / "corpus.json").read_text())
    public = manifest.get("public", True)
    skill = folder / "SKILL.md"
    return Corpus(
        source=str(folder / "source"),
        skill=str(skill) if skill.is_file() else None,
        description=manifest.get("description", ""),
        repos=(repo,),
        stages=tuple(manifest.get("stages", config.GUARDED if public else config.PRIVATE_DEFAULT)),
        public=public,
        when_files=tuple(manifest.get("when_files", ())),
    )


def repo_corpora(git: Repository, base: str, repo: str, target: Path) -> dict[str, Entry]:
    """Returns the corpora the repository keeps at the base, as `repo-<name>`, checked by the rules
    an operator's corpus follows. They are read from the base like the instructions, so an author
    cannot steer the review of their own pull request. A corpus that cannot be read is left out,
    and so is a file in a corpus that is not text."""
    found: dict[str, list[tuple[PurePosixPath, str, int]]] = {}
    listing = git.git("ls-tree", "-r", "-l", "-z", base, "--", CORPORA, strip=False)
    for row in filter(None, listing.split("\0")):
        meta, _, path = row.partition("\t")
        fields = meta.split()
        if len(fields) != 4 or fields[0] not in ("100644", "100755"):
            continue
        inside = PurePosixPath(path).parts[len(PurePosixPath(CORPORA).parts) :]
        kept = inside[1:2] == ("source",) or inside[1:] in (("corpus.json",), ("SKILL.md",))
        if len(inside) > 1 and kept:
            found.setdefault(inside[0], []).append(
                (PurePosixPath(*inside[1:]), path, int(fields[3]))
            )
    result: dict[str, Entry] = {}
    for name, items in sorted(found.items()):
        key, folder = f"repo-{name}", target / name
        try:
            if not corpora.NAME.fullmatch(name):
                raise errors.ConfigError("a corpus name is lowercase letters, digits, - and _")
            if len(items) > CORPUS_FILES or sum(size for *_, size in items) > CORPUS_BYTES:
                raise errors.ConfigError(f"over {CORPUS_FILES} files or {CORPUS_BYTES >> 20} MB")
            for inside, path, _ in items:
                try:
                    text = git.blob(base, path)
                except UnicodeDecodeError:
                    continue
                # The runner decodes with replacement: a NUL or a replaced byte is not text.
                if "\0" not in text and "\ufffd" not in text:
                    (folder / inside).parent.mkdir(parents=True, exist_ok=True)
                    (folder / inside).write_text(text)
            declared = {key: _corpus(folder, repo)}
            corpora.check(declared, stages=config.READING, private_stages=config.GUARDED)
            result |= corpora.catalog(declared)
        except (
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            errors.Error,
            errors.ConfigError,
        ) as e:
            log.info(f"{repo}: corpus {name} left out: {e}")
    return result


def whole(
    ctx: Context, git: Repository, snapshot: Snapshot, listed: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Returns every commit of the pull request, oldest first and the head last. A list GitHub cut,
    or one without the head, is completed from GitHub's comparison of the head with the base, which
    has no such limit. A commit that is not there either comes from the clone, with no login and
    no verified signature."""
    known = {commit["sha"]: commit for commit in listed}
    if len(listed) < LISTED and snapshot.head in known:
        return listed
    compared = f"/repos/{snapshot.repo}/compare/{snapshot.base}...{snapshot.head}"
    known |= {commit["sha"]: commit for commit in ctx.github.pages(compared, "commits")}
    log = git.git(
        "log",
        "--topo-order",
        "--reverse",
        "-z",
        "--date=format-local:%Y-%m-%dT%H:%M:%SZ",
        "--format=%H%x1f%an%x1f%ae%x1f%ad%x1f%cn%x1f%ce%x1f%cd%x1f%B",
        f"{snapshot.base}..{snapshot.head}",
        strip=False,
        env={"TZ": "UTC"},
    )
    commits = []
    for entry in filter(None, log.split("\0")):
        sha, *author, name, email, date, message = entry.split("\x1f", 7)
        people = {
            "author": dict(zip(("name", "email", "date"), author, strict=True)),
            "committer": {"name": name, "email": email, "date": date},
        }
        made = {"sha": sha, "commit": people | {"message": message.rstrip("\n")}}
        commits.append(known.get(sha, made))
    return commits


def capture(ctx: Context, run: Run, snapshot: Snapshot) -> Pack:
    """Captures the pull request at `snapshot`. Its GitHub records, net diff and head tree are
    written to the run's folder, and the repository is fetched at the head, the base and the base's
    current tip."""
    repo, number, root = snapshot.repo, snapshot.number, run.root
    initial = ctx.github.get(f"/repos/{repo}/pulls/{number}")
    commits = ctx.github.pages(f"/repos/{repo}/pulls/{number}/commits")
    if not commits:
        raise errors.Error("PR returned no commits")
    open_prs = ctx.github.pages(f"/repos/{repo}/pulls?state=open")
    disk.write(
        root / "open-prs.json",
        [
            {
                "number": pr["number"],
                "title": pr.get("title"),
                "author": identity.author(pr),
                "association": pr.get("author_association"),
                "base": {"ref": pr["base"]["ref"], "repo": {"full_name": repo}},
                "head": {
                    "ref": pr["head"]["ref"],
                    "sha": pr["head"]["sha"],
                    "repo": {"full_name": (pr["head"].get("repo") or {}).get("full_name")},
                },
            }
            for pr in open_prs
        ],
    )
    disk.write(root / "stack.json", stack(ctx, repo, initial, open_prs))
    lower = below(initial, open_prs)
    shared = [n for n in sharing(ctx, repo, number, commits, open_prs) if n not in lower]
    disk.write(root / "sharing.json", shared)
    said, said_trusted = stack_comments(ctx, repo, [*lower, *shared])
    comments: dict[str, list[Any]] = {
        "inline": ctx.github.pages(f"/repos/{repo}/pulls/{number}/comments"),
        "conversation": ctx.github.pages(f"/repos/{repo}/issues/{number}/comments"),
        "reviews": ctx.github.pages(f"/repos/{repo}/pulls/{number}/reviews"),
    }
    # A stage holding private data reads only the trusted people's words.
    comments_trusted = {k: [c for c in v if trusted_comment(ctx, c)] for k, v in comments.items()}
    disk.write(root / "ask.json", questions.participants(initial, comments, ctx.config))
    disk.write(
        root / "ask-trusted.json", questions.participants(initial, comments_trusted, ctx.config)
    )
    latest = ctx.github.get(f"/repos/{repo}/pulls/{number}")
    if latest.get("state") != "open" or Snapshot.from_pr(latest) != snapshot:
        raise errors.Error("PR changed while collecting pack")
    disk.write(root / "pr.json", initial)
    disk.write(root / "comments.json", comments)
    disk.write(root / "stack-comments.json", said)
    description = {"title": initial.get("title") or "", "body": initial.get("body") or ""}
    disk.write(root / "description.json", description)
    told = trusted_comment(ctx, initial)
    count = sum(map(len, comments.values())) - sum(map(len, comments_trusted.values()))
    stage.hold_trusted(
        root,
        {
            "comments.json": comments_trusted,
            "stack-comments.json": said_trusted,
            "description.json": description if told else {"title": "", "body": ""},
        },
        {
            "comments": count,
            "stack_comments": _replies(said) - _replies(said_trusted),
            "description": int(not told),
        },
    )
    git = clone(ctx, repo)
    tip = base_tip(ctx, snapshot)
    git.fetch(number, tuple(dict.fromkeys([snapshot.head, snapshot.base, tip])))
    git.measure(snapshot.head)
    commits = whole(ctx, git, snapshot, commits)
    disk.write(root / "commits.json", commits)
    patch = git.diff(git.merge_base(snapshot.base, snapshot.head), snapshot.head)
    (root / "diff.patch").write_text(patch)
    doc_comments.record(root, patch)
    git.snapshot(snapshot.head, root / "head")
    instructions = root / "instructions"
    instructions.mkdir()
    # Instructions come from the base: an author cannot steer the review from the PR itself.
    for name in git.git("ls-tree", "-r", "--name-only", snapshot.base).splitlines():
        if name in INSTRUCTIONS or Path(name).name == "AGENTS.md":
            destination = instructions / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(git.git("show", f"{snapshot.base}:{name}") + "\n")
    context = root / "context"
    context.mkdir()
    disk.write(root / "context-manifest.json", _context_repos(ctx, context, visibility(initial)))
    pool = root / "evidence"
    pool.mkdir()
    own = repo_corpora(git, snapshot.base, repo, root / "repo-corpora")
    return Pack(commits, comments, git, tip, patch, instructions, context, pool, own)

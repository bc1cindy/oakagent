"""Branch history: copies of commits that already landed, in another form, on the intended base."""

import json
import re
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import prompts
from oakagent.basis import disk, errors, log, text
from oakagent.basis.markdown import code
from oakagent.basis.repository import Repository
from oakagent.findings import Finding
from oakagent.review import pack
from oakagent.review.context import Context
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

STAGE = "review-fuzzy"
VERDICTS = ("same", "different", "inconclusive")
RECORD = "freshness.json"
RANKED = 6
MISSING_LIMIT = 200
OWN_LIMIT = 100


def branch(name: str) -> str | None:
    """Returns `name` quoted for a public comment, or None when its digits could read as a
    quantity."""
    return None if re.search(r"\d", name) else code(name)


def short(sha: str) -> str:
    """Returns the shortest prefix of `sha`, at least 7 characters, that holds a letter, so the
    prefix never reads as a number."""
    return next((sha[:n] for n in range(7, len(sha)) if re.search(r"[a-f]", sha[:n])), sha)


def commit_label(git: Repository, sha: str) -> str:
    """Returns the commit for a public comment: its short hash, and its subject only when the
    subject holds plain words, since a subject may carry digits, mentions or markup."""
    subject = git.subject(sha)
    # Subjects are quoted publicly: plain words only, no digits, mentions or markup.
    plain = subject and re.fullmatch(r"[A-Za-z ,.'()/-]+", subject)
    return f"`{short(sha)}`" + (f" ('{subject}')" if plain else "")


def above(open_prs: Sequence[Mapping[str, Any]], number: int) -> set[int]:
    """Returns the numbers of the open pull requests stacked on this one at any depth, followed
    through their base branches."""
    heads = {pr["head"]["ref"] for pr in open_prs if pr["number"] == number and pack.local(pr)}
    stacked: set[int] = set()
    while heads:
        children = [
            pr
            for pr in open_prs
            if pr["base"]["ref"] in heads and pr["number"] not in stacked | {number}
        ]
        stacked |= {pr["number"] for pr in children}
        heads = {pr["head"]["ref"] for pr in children if pack.local(pr)}
    return stacked


def notice(claim: str, body: str, evidence: str, pool: Path) -> Finding:
    """Returns a branch-history candidate. The candidate passes the same guards as any finding."""
    name = text.digest(evidence) + ".txt"
    pool.mkdir(parents=True, exist_ok=True)
    (pool / name).write_text(evidence)
    return {
        "id": text.digest(claim),
        "scope": "pr",
        "body": body,
        "category": "correctness",
        "numeric_claims": [],
        "evidence": {"kind": "history", "artifact": "evidence/" + name, "claim": claim},
    }


def foreign_notice(
    base_ref: str, groups: Sequence[Mapping[str, Any]], git: Repository, default: str | None = None
) -> str:
    """Names the commits that belong to other work and the branch or pull request holding them."""
    target = branch(base_ref) or "this PR's base branch"
    parts = []
    for group in groups:
        shown = ", ".join(commit_label(git, sha) for sha in group["shas"][:3]) + (
            ", among others" if len(group["shas"]) > 3 else ""
        )
        if group.get("number"):
            where = f"#{group['number']}" + (
                f" ({branch(group['branch'])})" if branch(group["branch"]) else ""
            )
        else:
            where = f"{branch(group['branch']) or 'the default branch'}, where they already landed"
        parts.append(f"{shown} from {where}")
    found = "; ".join(parts)
    if base_ref == default and all(group.get("number") for group in groups):
        # Under a default-branch base, open work is a dependency, so the comment says the base
        # is wrong.
        name = branch(groups[0]["branch"]) or f"the branch of #{groups[0]['number']}"
        return (
            f"This PR builds on work that is not on {target} yet ({found}). "
            f"Setting its base to {name}, or waiting for that work to land, keeps the diff to "
            "this PR's own commits."
        )
    return (
        f"This branch carries commits from other work that are not on {target} ({found}). "
        f"I think you meant to rebase onto {target} with only this PR's own commits."
    )


def rebase_notice(base_ref: str, pairs: Sequence[Mapping[str, Any]], git: Repository) -> str:
    """Names the stale copies and the intended base, so an author can act on the comment
    directly."""
    target = branch(base_ref) or "this PR's base branch"
    likely = any(p["method"] == "heuristic" for p in pairs)
    older = "older " if likely else ""
    if len(pairs) == 1:
        pair = pairs[0]
        kind = "likely an older version of" if likely else "an identical copy of"
        return (
            f"I think you meant to rebase onto {target}: this branch carries "
            f"{commit_label(git, pair['pr_sha'])}, {kind} the commit that landed there as "
            f"`{short(pair['base_sha'])}`. Dropping your {older}copy and rebasing onto {target} "
            "fixes it."
        )
    shown = ", ".join(f"`{short(p['pr_sha'])}` → `{short(p['base_sha'])}`" for p in pairs[:3])
    more = ", among others" if len(pairs) > 3 else ""
    kind = "likely older versions of" if likely else "copies of"
    return (
        f"I think you meant to rebase onto {target}: this branch carries {kind} commits that "
        f"landed there ({shown}{more}). Dropping your {older}copies and rebasing onto {target} "
        "fixes it."
    )


def _verdicts(selected: Sequence[Mapping[str, Any]]) -> Callable[[Any, Path], Any]:
    expected = {p["id"] for p in selected}

    def validate(value: Any, work: Path) -> Any:
        if not isinstance(value, dict) or not isinstance(value.get("pairs"), list):
            raise errors.ContractError("invalid supersession verdict")
        seen: set[str] = set()
        for index, item in enumerate(value["pairs"]):
            with errors.located(f"pairs[{index}]"):
                if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                    raise errors.ContractError("invalid supersession pair ID")
                if item["id"] in seen:
                    raise errors.ContractError("invalid supersession pair ID")
                seen.add(item["id"])
                if item["id"] not in expected or item.get("verdict") not in VERDICTS:
                    raise errors.ContractError("invalid supersession pair")
        if seen != expected:
            raise errors.ContractError(
                f"supersession verifier omitted pairs: {', '.join(sorted(expected - seen))}"
            )
        return value

    return validate


def _judged(
    ctx: Context, run: Run, git: Repository, uncertain: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Returns the pairs the verifier calls the same commit, most likely lineage first, with each
    commit in one pair at most."""
    inputs = run.root / "stages" / "supersession" / "input"
    inputs.mkdir(parents=True)
    ranked = sorted(uncertain, key=lambda p: p["score"], reverse=True)[:RANKED]
    selected = [{k: v for k, v in p.items() if k != "score"} for p in ranked]
    for pair in selected:
        pair["pr_patch"] = git.diff(git.parent(pair["pr_sha"]), pair["pr_sha"])
        pair["base_patch"] = git.diff(git.parent(pair["base_sha"]), pair["base_sha"])
    disk.write(inputs / "pairs.json", selected)
    found: list[dict[str, Any]] = []
    result, _ = ctx.agent.run(
        inputs,
        STAGE,
        prompts.message(STAGE, bot=ctx.config.identity.login),
        _verdicts(selected),
        repo=run.snapshot.repo,
        schema=STAGE,
    )
    verdicts = {v["id"]: v for v in result["pairs"]}
    for pair in selected:
        if any(pair["pr_sha"] == p["pr_sha"] or pair["base_sha"] == p["base_sha"] for p in found):
            continue
        if verdicts.get(pair["id"], {}).get("verdict") == "same":
            kept = {k: pair[k] for k in ("pr_sha", "base_sha", "files")}
            found.append(kept | {"method": "heuristic"})
    return found


def _failed(run: Run, check: str, error: errors.Error) -> None:
    """Records that one of the history checks of the run failed, so its silence is no evidence."""
    log.info(f"{check} check failed: {run.snapshot.key}: {error}")
    record = disk.read(run.root / RECORD, {})
    failures = record.get("failed", {}) | {check: str(error)}
    disk.write(run.root / RECORD, record | {"failed": failures})


def failed(root: Path) -> bool:
    """Returns whether a check of the branch's history failed in the run at `root`."""
    return bool(disk.read(root / RECORD, {}).get("failed"))


def rebase(
    ctx: Context, run: Run, git: Repository, snapshot: Snapshot, pool: Path, tip: str | None = None
) -> list[Finding]:
    """Returns a notice of the older copies, on this branch, of commits that landed on the base."""
    tip = tip or snapshot.base
    missing = git.commits(snapshot.head, tip)[:MISSING_LIMIT]
    if not missing:
        return []
    # A branch rebased onto a stale base carries the old copies at the bottom of the stack.
    own = git.commits(tip, snapshot.head)[:OWN_LIMIT]
    ids = git.patch_ids(tip, snapshot.head) | git.patch_ids(snapshot.head, tip)
    exact = {ids[c.sha]: c.sha for c in missing if c.sha in ids}
    pairs: list[dict[str, Any]] = []
    uncertain: list[dict[str, Any]] = []
    for c in own:
        if ids.get(c.sha) in exact:
            pairs.append({"pr_sha": c.sha, "base_sha": exact[ids[c.sha]], "method": "exact"})
            continue
        for b in missing:
            overlap = c.files & b.files
            titles = text.jaccard(text.words(c.subject), text.words(b.subject))
            if overlap or titles >= 0.6:
                uncertain.append(
                    {
                        "id": text.digest([c.sha, b.sha]),
                        "pr_sha": c.sha,
                        "base_sha": b.sha,
                        "files": sorted(overlap),
                        # The score ranks the likeliest lineage first: the same title intent,
                        # then the same files.
                        "score": (titles, text.jaccard(set(c.files), set(b.files))),
                    }
                )
    failure: errors.Error | None = None
    if uncertain:
        try:
            pairs += _judged(ctx, run, git, uncertain)
        except errors.Error as error:
            failure = error
    disk.write(
        run.root / RECORD,
        {
            "snapshot": snapshot.as_dict(),
            "base_tip": tip,
            "missing": [c.sha for c in missing],
            "pairs": pairs,
        },
    )
    if failure:
        _failed(run, "supersession", failure)
    if not pairs:
        return []
    # The notice is a candidate: it still passes the challenger, the verifiers and the publication
    # guards.
    evidence = json.dumps({"snapshot": snapshot.as_dict(), "pairs": pairs}, indent=2)
    for pair in pairs:
        evidence += "\nPR PATCH\n" + git.diff(git.parent(pair["pr_sha"]), pair["pr_sha"])
        evidence += "\nBASE PATCH\n" + git.diff(git.parent(pair["base_sha"]), pair["base_sha"])
    claim = f"This branch carries superseded work already present on {snapshot.base_ref}: " + (
        ", ".join(p["pr_sha"] + " -> " + p["base_sha"] for p in pairs)
    )
    return [notice(claim, rebase_notice(snapshot.base_ref, pairs, git), evidence, pool)]


def foreign(
    ctx: Context, run: Run, git: Repository, snapshot: Snapshot, pool: Path, tip: str
) -> list[Finding]:
    """Returns a notice of the commits that belong to other work: on the default branch but not on
    the base, or on another open pull request's branch. A branch rebased onto a local branch
    carries such commits."""
    own = git.patch_ids(tip, snapshot.head)
    if not own:
        return []
    repo = snapshot.repo
    default = ctx.github.get(f"/repos/{repo}").get("default_branch")
    listed = run.root / "open-prs.json"
    open_prs = disk.read(listed, None)
    if open_prs is None:
        open_prs = ctx.github.pages(f"/repos/{repo}/pulls?state=open")
    sources: list[tuple[dict[str, Any], str]] = []
    if default and default != snapshot.base_ref:
        quoted = urllib.parse.quote(default, safe="")
        head = ctx.github.get(f"/repos/{repo}/commits/{quoted}").get("sha")
        if head:
            git.fetch(refs=(head,))
            sources.append(({"branch": default}, head))
    stacked = above(open_prs, snapshot.number)
    others = [
        pr for pr in open_prs if pr["number"] != snapshot.number and pr["number"] not in stacked
    ]
    if others:
        git.fetch(pulls=[pr["number"] for pr in others])
    # A branch pushed since the listing no longer has the head listed, so the fetched one counts.
    sources += [
        ({"branch": pr["head"]["ref"], "number": pr["number"]}, f"refs/review/{pr['number']}")
        for pr in others
    ]
    groups: list[dict[str, Any]] = []
    claimed: set[str] = set()
    for origin, head in sources:
        theirs = git.patch_ids(tip, head)
        shared = [
            sha
            for sha, ident in own.items()
            if sha not in claimed and (sha in theirs or ident in theirs.values())
        ]
        if shared:
            claimed.update(shared)
            groups.append(origin | {"shas": shared})
    if not groups:
        return []
    evidence = json.dumps(
        {"snapshot": snapshot.as_dict(), "base_tip": tip, "groups": groups}, indent=2
    )
    for sha in sorted(claimed):
        evidence += "\nCOMMIT\n" + git.git("show", "--stat", "--format=%H %s", sha)
    claim = f"This branch carries commits from other work not on {snapshot.base_ref}: " + (
        ", ".join(sorted(claimed))
    )
    body = foreign_notice(snapshot.base_ref, groups, git, default)
    return [notice(claim, body, evidence, pool)]


def candidates(
    ctx: Context, run: Run, git: Repository, snapshot: Snapshot, pool: Path, tip: str
) -> list[Finding]:
    """Returns the branch-history notices: older copies of commits on the base, and commits of
    other work. A check that fails is recorded, which holds the ACK."""
    try:
        found = rebase(ctx, run, git, snapshot, pool, tip)
    except errors.TooLarge as error:
        # What landed on the base since a stale branch left it is not the pull request's size.
        _failed(run, "supersession", error)
        found = []
    try:
        found += foreign(ctx, run, git, snapshot, pool, tip)
    except errors.Error as error:
        _failed(run, "foreign-commit", error)
    return found

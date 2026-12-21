"""The stages after generation. Curator and challenger weigh the merged samples against
history and code; verification, rewording and the repeat check follow."""

import dataclasses
import re
import shutil
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import config, findings, prompts
from oakagent.basis import corpora, disk, errors, log, repository
from oakagent.basis.privacy import Visibility
from oakagent.basis.stage import trusted_name
from oakagent.basis.text import flat, jaccard, words
from oakagent.findings import Finding, Review
from oakagent.review import (
    context,
    crosscheck,
    defer,
    gate,
    generate,
    questions,
    quotes,
    recheck,
    repeats,
    rewrite,
    salvage,
    verify,
)
from oakagent.review import weights as acceptance_weights
from oakagent.review.context import Context
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

CONTRACTS = (("curator", "review-curate"), ("challenger", "review-challenge"))
# What may decide a curator's or challenger's suppression, as their contracts list it.
CODES = (
    "fixed",
    "false",
    "duplicate",
    "covered",
    "discussed",
    "intended",
    "deferred",
    "preference",
    "not-actionable",
    "out-of-scope",
)
QUOTE_LIMIT = 500
OVER_BUDGET = gate.Cause.OVER_BUDGET.value


def weights(ctx: Context) -> dict[str, Any]:
    """Returns the category weights a person approved. They are part of the recipe, so approving new
    weights makes every pull request due again."""
    return acceptance_weights.approved(ctx.store)


def reward_weights(ctx: Context, repo: str) -> dict[str, Any]:
    """Returns the approved weights of `repo` alone, with the default, for the stages that rank
    findings."""
    approved = weights(ctx)
    return {
        "default": approved.get("default", 1),
        "weights": approved.get("weights", {}).get(repo, {}),
    }


def uncovered(
    result: Review,
    offered: Mapping[str, Finding],
    comments: Mapping[str, Sequence[Any]],
    below: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Restores to `post` each finding dropped as covered whose cover does not hold, and returns
    their IDs. A cover holds when it names a comment or reply and quotes it word for word, in
    at most `QUOTE_LIMIT` characters."""
    said = {
        str(c["id"]): c.get("body")
        for kind in ("inline", "conversation", "reviews")
        for c in comments.get(kind, [])
        if c.get("id")
    }
    for c in below:
        said[str(c["id"])] = c.get("body")
        said.update({str(r["id"]): r.get("body") for r in c.get("replies", [])})
    restored: list[str] = []
    kept: list[Any] = []
    for item in result["suppressed"]:
        cover = item.get("covered_by") if isinstance(item, dict) else None
        if cover is None:
            kept.append(item)
            continue
        quote = cover.get("quote") if isinstance(cover, dict) else None
        holds = (
            isinstance(cover, dict)
            and isinstance(quote, str)
            and bool(quote.strip())
            and len(quote) <= QUOTE_LIMIT
            and str(cover.get("comment")) in said
            and flat(quote) in flat(said[str(cover["comment"])])
        )
        if holds or item.get("id") not in offered:
            kept.append(item)
        else:
            result["post"].append(offered[item["id"]])
            restored.append(item["id"])
    result["suppressed"] = kept
    return restored


def unaccounted(
    result: Review, offered: Mapping[str, Finding], earlier: Sequence[Any] = ()
) -> list[str]:
    """Accounts for every finding a stage received, and returns the IDs it left out silently.
    A dropped finding listed without its ID gets the ID back, matched by its words. One neither
    kept nor listed is recorded as dropped without a reason, so no finding vanishes from the
    record."""
    known = {c.get("id") for c in result["post"] if isinstance(c, dict)}
    known |= {s.get("id") for s in result["suppressed"] if isinstance(s, dict)}
    missing = [c for i, c in offered.items() if i not in known]
    nameless = [
        s
        for s in result["suppressed"]
        if isinstance(s, dict) and not s.get("id") and s not in earlier
    ]
    scored = sorted(
        (
            (jaccard(words(str(s.get("finding", ""))), words(str(c.get("body", "")))), n, m)
            for n, s in enumerate(nameless)
            for m, c in enumerate(missing)
        ),
        reverse=True,
    )
    paired: dict[int, int] = {}
    for score, n, m in scored:
        if score >= 0.3 and n not in paired and m not in paired.values():
            paired[n] = m
    unnamed = [n for n in range(len(nameless)) if n not in paired]
    unmatched = [m for m in range(len(missing)) if m not in paired.values()]
    if len(unnamed) == len(unmatched) == 1:
        # One dropped finding and one unnamed reason left: they belong together.
        paired[unnamed[0]] = unmatched[0]
    for n, m in paired.items():
        nameless[n]["id"] = missing[m]["id"]
    silent = [c for m, c in enumerate(missing) if m not in paired.values()]
    result["suppressed"].extend(
        {
            "id": c["id"],
            "finding": flat(str(c.get("body", "")))[:200],
            "reason": "left out without a reason",
            "unexplained": True,
        }
        for c in silent
    )
    return [c["id"] for c in silent]


def merged(result: Review, offered: Mapping[str, Finding]) -> None:
    """Gives each kept finding the samples of every finding merged into it."""
    kept: dict[Any, Finding] = {c["id"]: c for c in result["post"]}
    for item in result["suppressed"]:
        into = kept.get(item.get("merged_into")) if isinstance(item, dict) else None
        if into is not None and item.get("id") in offered:
            gained = offered[item["id"]].get("samples", [])
            into["samples"] = sorted({*into.get("samples", []), *gained})


COMPOUND = re.compile(r"(?<!\w)\w++(?:-\w++)+")


def clipped(title: str, sources: Iterable[str]) -> bool:
    """Returns whether `title` is one of `sources` with a hyphenated word cut down to one of its
    parts, as a merge of "Input-set docs ..." and "Output-set docs ..." into "Set docs ..." does.
    The part left reads as another word."""

    def split(text: str) -> list[str]:
        return re.findall(r"[a-z0-9_]+", text.lower())

    for source in sources:
        for compound in COMPOUND.findall(source):
            if compound.lower() in title.lower():
                continue
            for part in compound.split("-"):
                if split(source.replace(compound, part, 1)) == split(title):
                    return True
    return False


def _validator(
    snapshot: Snapshot,
    patch: str,
    eligible: Sequence[str],
    allowed: set[str],
    given: Mapping[str, Any],
    generated: Collection[str],
    titles: Mapping[str, str] | None = None,
    earlier: Sequence[Any] = (),
) -> Callable[[Any, Path], Any]:
    """Returns the validator of curator and challenger output. It admits known findings on the
    diff, each quoting its line unless it is a generated notice, with sound citations, and each
    suppression not among the `earlier` ones naming its code."""

    def validate(value: Any, work: Path) -> Any:
        findings.validate(value, work, snapshot=snapshot, allowed=allowed, most=None)
        repository.validate_anchors(value, patch)
        for item in value["post"]:
            if item.get("scope") != "pr" and item["id"] not in generated and "quote" not in item:
                raise errors.ContractError(
                    f"finding {item['id']} at {item['path']}:{item['line']} needs its quote: "
                    "the words at its line, copied word for word"
                )
        questions.check_review(value["post"], eligible)
        if not all(isinstance(item, dict) for item in value["suppressed"]):
            raise errors.ContractError("each suppression is an object")
        for item in value["post"]:
            merged = [s["id"] for s in value["suppressed"] if s.get("merged_into") == item["id"]]
            sources = [(titles or {}).get(i) for i in [item["id"], *merged]]
            if findings.bare_docs(item):
                raise errors.ContractError(
                    f'finding {item["id"]}\'s title calls doc comments "docs", which here names '
                    "the project's documents; say doc comment or rustdoc"
                )
            if item.get("title") and clipped(item["title"], filter(None, sources)):
                raise errors.ContractError(
                    f"finding {item['id']}'s title {item['title']!r} cuts a hyphenated word of "
                    "a merged title down to a part that reads as another word; keep one title "
                    "whole or write a new one"
                )
        for item in value["suppressed"]:
            if item not in earlier and item.get("code") not in CODES:
                raise errors.ContractError(
                    f"suppression {item.get('id')!r} names its code: one of {', '.join(CODES)}"
                )
            if "knowledge_refs" in item:
                raise errors.ContractError("a suppression cites no knowledge_refs")
            offered = item.get("id") in allowed
            if offered and "merged_into" in item and item["merged_into"] not in allowed:
                raise errors.ContractError("a merge's merged_into names an offered finding")
            if offered and item.get("cause", OVER_BUDGET) != OVER_BUDGET:
                raise errors.ContractError(f"a suppression's cause is {OVER_BUDGET} or absent")
            corpora.check_refs(given, item.get("reference_refs", []))
        for item in value["post"]:
            corpora.check_refs(given, item.get("reference_refs", []), posted=True)
        return value

    return validate


def others(ctx: Context, root: Path, inputs: Path, holds: Visibility) -> None:
    """Writes the repository's other open pull requests, by title, so a finding about an item this
    one lacks can say which of them brings it. A session holding private data lists only the
    pull requests of trusted authors."""
    listed = [p for p in disk.read(root / "open-prs.json", []) if p.get("title") is not None]
    if holds is not Visibility.PUBLIC:
        listed, _ = ctx.config.github.kept(
            listed, ctx.config.identity.login, lambda p: (p.get("author"), p.get("association"))
        )
    disk.write(
        inputs / "other-prs.json",
        [
            {k: p.get(k) for k in ("number", "title", "author")}
            | {"base": p["base"]["ref"], "branch": p["head"]["ref"]}
            for p in listed
        ],
    )


def _skip(run: Run, stages: list[str]) -> None:
    disk.write(
        run.root / "skipped-stages.json",
        {"reason": "no surviving candidates", "stages": [*stages, verify.NAME, crosscheck.NAME]},
    )


def _discussion(root: Path, inputs: Path, *, holds: Visibility) -> tuple[Any, Any, list[str]]:
    """Copies the comments a stage reads into `inputs`, and returns them with the people it may
    ask. The comments are the trusted people's alone, with a count of the rest. The people are
    everyone, or in a chain holding private data, the trusted alone.

    Untrusted words stay out because a comment can cover a finding and so drop it, and a review
    left clean can be acknowledged. Anyone may write on a public pull request, so such words would
    steer which findings the bot leaves unsaid."""
    names = tuple(map(trusted_name, config.UNTRUSTED[:2]))
    shutil.copyfile(root / "withheld.json", inputs / "withheld.json")
    for name in names:
        shutil.copyfile(root / name, inputs / name)
    trusted = holds is Visibility.PRIVATE
    eligible = disk.read(root / ("ask-trusted.json" if trusted else "ask.json"))
    disk.write(inputs / "ask.json", eligible)
    return disk.read(inputs / names[0]), disk.read(inputs / names[1]), eligible


def _chain(ctx: Context, inputs: Path, repo: str, chain: Sequence[str]) -> Visibility:
    """Returns the visibility of the whole chain, from the stage that wrote the candidates on.
    Text one stage reads reaches the next through the candidates, as a cover's quote does word
    for word. So private data any stage holds counts as held by the whole chain."""
    reads = ctx.config.review.reads
    held = (
        ctx.agent.holds(verify.delivered(ctx.agent, name, inputs, repo, reads=reads))
        for name in chain
    )
    return Visibility.PRIVATE if Visibility.PRIVATE in held else Visibility.PUBLIC


def run(
    ctx: Context,
    run: Run,
    snapshot: Snapshot,
    candidates: Review,
) -> Review:
    """Runs curator, challenger and verification on `candidates` and returns the final review.
    The stages get the private corpora when the review reads them."""
    agent = ctx.agent
    reads = ctx.config.review.reads
    root = run.root
    current: Review = candidates.copy()
    current.setdefault(
        "pr", {"repo": snapshot.repo, "number": snapshot.number, "head_sha": snapshot.head}
    )
    weights = reward_weights(ctx, snapshot.repo)
    held: Visibility | None = None
    # A rebase notice is generated from the branch history; a stage may drop it, never reword it.
    notices = {
        c["id"]: c for c in current["post"] if c.get("evidence", {}).get("kind") == "history"
    }
    pool = root / "evidence"
    message = prompts.message("reconcile", bot=ctx.config.identity.login)
    staged = [(n, c) for n, c in CONTRACTS if ctx.config.review.challenger or n != "challenger"]
    # Each finding as a stage was last offered it, for the blind judge of the ones dropped.
    seen: dict[str, Finding] = {}
    for index, (name, contract) in enumerate(staged):
        if not current["post"]:
            _skip(run, [stage for stage, _ in staged[index:]])
            recheck.run(ctx, run, current, seen)
            defer.run(ctx, run, current, seen)
            return current
        seen.update((c["id"], c) for c in current["post"])
        inputs = verify.stage(run, name)
        shutil.copytree(root / "head", inputs / "repo")
        shutil.copytree(root / "context", inputs / "context")
        verify.share(pool, inputs)
        shutil.copyfile(root / "diff.patch", inputs / "diff.patch")
        disk.write(
            inputs / "meta.json",
            {"repo": snapshot.repo, "number": snapshot.number, "head_sha": snapshot.head},
        )
        disk.write(inputs / "candidates.json", current)
        shutil.copyfile(root / "stack.json", inputs / "stack.json")
        if held is None:
            chain = [generate.STAGE, *(c for _, c in staged), verify.STAGE]
            held = _chain(ctx, inputs, snapshot.repo, chain)
            context.record(root, held)
            # Every later session of the review reads what the chain wrote, so each holds what
            # the chain held.
            agent = agent.over(agent.repository | held)
            ctx = dataclasses.replace(ctx, agent=agent)
        given = verify.delivered(agent, contract, inputs, snapshot.repo, reads=reads)
        comments, below, eligible = _discussion(root, inputs, holds=held)
        verify.describe(root, inputs, held)
        others(ctx, root, inputs, held)
        disk.write(inputs / "reward-weights.json", weights)
        allowed = {c["id"] for c in current["post"]}
        patch = repository.read_patch(inputs / "diff.patch")
        titles = {c["id"]: t for c in current["post"] if (t := c.get("title"))}
        previous = current["suppressed"]
        validator = _validator(
            snapshot, patch, eligible, allowed, given, notices, titles, earlier=previous
        )
        offered = {c["id"]: c for c in current["post"]}
        current, work = agent.run(
            inputs, contract, message, validator, reads=reads, schema=contract
        )
        current["post"] = [notices.get(c["id"], c) for c in current["post"]]
        for restored in uncovered(current, offered, comments, below):
            log.info(f"{name} kept a finding whose cover did not hold: {restored[:12]}")
        for silent in unaccounted(current, offered, previous):
            log.info(f"{name} left a finding out without a reason: {silent[:12]}")
        merged(current, offered)
        current["suppressed"] = previous + [x for x in current["suppressed"] if x not in previous]
        current = generate.capture(current, work, pool)
        disk.write(root / f"{name}.json", current)
    current = quotes.check(run, current, exempt=notices)
    seen.update((c["id"], c) for c in current["post"])
    current = crosscheck.verified(ctx, run, current, reads=reads)
    if ctx.config.review.rewrite_wording:
        # The curator always runs first; were it not to, the rewrite fails closed.
        holds = held if held is not None else Visibility.PRIVATE
        current = rewrite.run(ctx, run, current, reads=reads, holds=holds)
        for suffix in rewrite.ROUNDS:
            seen.update((c["id"], c) for c in disk.read(verify.offered(root, suffix), []))
    current = salvage.run(ctx, run, current, reads=reads)
    recheck.run(ctx, run, current, seen)
    defer.run(ctx, run, current, seen)
    # Verification skipped its stages unless the rewrite ran them on the findings it placed.
    if not any(verify.recorded(root, s).is_file() for s in ("", rewrite.SUFFIX)):
        _skip(run, [])
    # The repeat check runs last, so a finding is not said twice, whatever a stage made of the
    # bot's own comments, a rescue included.
    return repeats.check(run, current, ctx.identity)

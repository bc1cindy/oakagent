"""How each review point stands at a head: read from its thread and the code by a model, kept while
nothing changed, and checked again against the code alone."""

import dataclasses
import re
import shutil
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import prompts
from oakagent.basis import (
    clock,
    diff,
    disk,
    errors,
    identity,
    log,
    stage,
    text,
)
from oakagent.basis.privacy import Visibility
from oakagent.checks import borne_out, claims
from oakagent.checks.claims import Point
from oakagent.checks.followup.record import DOCUMENT, VERDICTS
from oakagent.checks.followup.threads import STATED, elsewhere, reply
from oakagent.config import Config, Running
from oakagent.ledger import Post
from oakagent.review import context
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline
from oakagent.review.publish import rendered
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

# The verdicts that settle a point. A review that asks nothing beyond its threads is moot once
# each of its threads is settled.
SETTLED = ("implemented", "answered", "moot")

QUOTE_LIMIT = 500

DIFF_LIMIT = 20000

# The latest comments elsewhere an analysis reads, counted after untrusted ones are withheld.
ELSEWHERE_LIMIT = 60

# How far from a changed line of the head an implemented point may cite its fix.
NEAR = 5

# A commit as GitHub names the one a comment was made on.
COMMIT = re.compile(r"[0-9a-f]{40}")


@dataclasses.dataclass
class Budget:
    """The analyses of points one tick may still spend."""

    analyses: int


# The analyses of a tick that reads the points of every pull request it is given.
EVERY = sys.maxsize


def fingerprint(point: Mapping[str, Any], head: str) -> list[Any]:
    """Returns the state a verdict was read at, so a point is analysed again only when the head,
    its words or its replies, an edit of either included, or the author's 👀 change."""
    said = text.digest([point["body"], *(r["body"] for r in point["replies"])])
    seen = [head, [r["id"] for r in point["replies"]], said]
    return [*seen, point["eyes"]] if point.get("eyes") else seen


def said_by(point: Mapping[str, Any], quote: str) -> str | None:
    """Returns who wrote the quoted words: the comment's author or, for a later request, the
    reply's author."""
    flat = text.flat(quote)
    spoken = [(point["author"], point.get("body"))] + [
        (r["author"], r["body"]) for r in reversed(point.get("replies", []))
    ]
    for author, body in spoken:
        if flat in text.flat(body):
            return author
    return None


def validator(
    items: Mapping[str, Mapping[str, Any]],
    said: Sequence[Mapping[str, Any]],
    snapshot: Snapshot,
    config: Config,
    settled: Mapping[str, str],
) -> Any:
    """Returns a validator for the stage's verdict on every point. It holds the rules a verdict
    must keep, since a settled point can release the ACK: a reply only the author, an asked
    person, the point's own author or a maintainer wrote settles a point, and an open point quotes
    the words still open."""

    def validate(value: Any, work: Path) -> Any:
        verdicts = value.get("points") if isinstance(value, dict) else None
        if not isinstance(verdicts, dict) or set(verdicts) != set(items):
            told = f": {errors.unmatched(verdicts, items)}" if isinstance(verdicts, dict) else ""
            raise errors.ContractError(f"followup-threads needs a verdict for every point{told}")
        known = {
            **settled,
            **{k: x.get("verdict") for k, x in verdicts.items() if isinstance(x, dict)},
        }
        for pid, v in verdicts.items():
            with errors.located(f"points[{pid!r}]"):
                point = items[pid]
                if not isinstance(v, dict) or v.get("verdict") not in VERDICTS:
                    raise errors.ContractError(
                        "each point is implemented, answered, acknowledged, open or moot"
                    )
                own = point.get("kind") in STATED
                if own and v["verdict"] == "implemented":
                    raise errors.ContractError(
                        "a description, commit message or decision point is never implemented: "
                        "its own check finds it gone"
                    )
                if v["verdict"] == "implemented" and not claims.cited(
                    str(v.get("evidence", "")), work
                ):
                    raise errors.ContractError("an implemented point cites path:line in the head")
                # The point's own words never answer it; anything else said about it may.
                settling = {r["id"] for r in point["replies"]} | {
                    c["id"]
                    for c in said
                    if c["thread"] != point.get("comment_id") or c["pull"] != snapshot.number
                }
                if v["verdict"] in ("answered", "acknowledged") and v.get("reply") not in settling:
                    raise errors.ContractError(
                        "an answered or acknowledged point cites the reply that settles it"
                    )
                if v["verdict"] in ("answered", "acknowledged"):
                    # A settled point can release the ACK, so only the pull request's author,
                    # the people the bot asks, or a maintainer settle it; anyone else's reply is
                    # text the stage read, never a decision.
                    who = next(r for r in [*point["replies"], *said] if r["id"] == v["reply"])
                    if (
                        who["author"] not in point.get("answerable_by", ())
                        and who["author"] != point["author"]
                        and not config.github.trusts_login(who["author"], who.get("association"))
                    ):
                        raise errors.ContractError(
                            "only the author, an asked person, the point's own author or a "
                            "maintainer settles a point"
                        )
                if "later" in v and (
                    not isinstance(v["later"], bool)
                    or (v["later"] and v["verdict"] not in ("answered", "acknowledged"))
                ):
                    raise errors.ContractError(
                        "later is true or false, and true only on an answered or acknowledged point"
                    )
                if v["verdict"] == "moot":
                    if own:
                        raise errors.ContractError(
                            "a description, commit message or decision point is never moot"
                        )
                    if point.get("path"):
                        if point.get("in_diff", True):
                            raise errors.ContractError(
                                "only a thread whose file left the pull request is moot"
                            )
                    elif not (threads := point.get("threads")) or any(
                        known.get(t) not in SETTLED for t in threads
                    ):
                        raise errors.ContractError(
                            "a review is moot only when each of its threads is settled"
                        )
                if v["verdict"] == "open" and not own:
                    quote = v.get("quote")
                    if (
                        not isinstance(quote, str)
                        or not quote.strip()
                        or len(quote) > QUOTE_LIMIT
                        or not said_by(point, quote)
                    ):
                        raise errors.ContractError(
                            "an open point quotes, word for word, the part of the thread still open"
                        )
        return value

    return validate


def said_by_trusted(item: Mapping[str, Any], config: Config, bot: str) -> bool:
    """Returns whether the bot or a trusted person wrote `item`, so a stage holding private data
    may read it."""
    return config.github.heard(item.get("author"), item.get("association"), bot)


def withhold(items: list[Point], config: Config, bot: str) -> tuple[list[Point], int]:
    """Returns the points trusted people raised, or the harness found, with only trusted replies,
    and the number of comments left out."""
    kept, count = [], 0
    for item in items:
        if item.get("kind") not in STATED and not said_by_trusted(item, config, bot):
            count += 1 + len(item["replies"])
            continue
        replies = [r for r in item["replies"] if said_by_trusted(r, config, bot)]
        count += len(item["replies"]) - len(replies)
        kept.append(item | {"replies": replies})
    return kept, count


def analyse(
    pipeline: Pipeline,
    run: Run,
    snapshot: Snapshot,
    items: list[Point],
    git: Any,
    said: Sequence[Mapping[str, Any]] = (),
    *,
    holds: Visibility,
    withheld: int = 0,
    settled: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Returns a verdict for each point: implemented (citing file:line at the head, `backed` when
    the code changed there since the point), answered (citing the reply that explains why not),
    moot (about code that left the pull request, or a review whose threads carry all it asks), or
    open. `settled` holds the earlier verdicts of points not read again. Over a private repository
    the items hold only trusted words already, and the comments elsewhere are cut to the trusted
    people's."""
    settled = settled or {}
    ctx = pipeline.ctx
    inputs = ctx.store.workdir(DOCUMENT) / "input"
    try:
        inputs.mkdir()
        shutil.copytree(run.root / "head", inputs / "repo")
        for item in items:
            item["changes_since"] = ""
            if item.get("commit") and item.get("path"):
                try:
                    item["changes_since"] = git.git(
                        "diff", f"{item['commit']}..{snapshot.head}", "--", item["path"]
                    )[:DIFF_LIMIT]
                except errors.Error:
                    item["changes_since"] = (
                        "unavailable: the commented commit is not in the local history"
                    )
            if "threads" in item:
                # Threads read earlier are not in this batch; their verdicts tell the stage which
                # parts of the review are left.
                item["thread_verdicts"] = {t: settled[t] for t in item["threads"] if t in settled}
        if holds is Visibility.PRIVATE:
            heard, left = ctx.config.github.kept(
                said, ctx.identity.login, lambda c: (c.get("author"), c.get("association"))
            )
            said = heard[-ELSEWHERE_LIMIT:]
            stage.hold_trusted(
                inputs,
                {"points.json": items, "elsewhere.json": said},
                {"comments": withheld + left},
            )
        else:
            # A comment outside a point's thread is read only as what may settle a point, and the
            # validator lets only these people settle one. Anyone else's is text with no use here.
            settlers = {who for p in items for who in (p["author"], *p.get("answerable_by", ()))}
            trusts = ctx.config.github.trusts_login
            said = [
                c
                for c in said
                if c.get("author") in settlers or trusts(c.get("author"), c.get("association"))
            ][-ELSEWHERE_LIMIT:]
            disk.write(inputs / "points.json", items)
            disk.write(inputs / "elsewhere.json", said)
        disk.write(
            inputs / "meta.json",
            {"repo": snapshot.repo, "number": snapshot.number, "head_sha": snapshot.head},
        )
        prompt = prompts.message("followup-threads", bot=ctx.identity.login)
        validate = claims.as_given(
            inputs, validator({i["id"]: i for i in items}, said, snapshot, ctx.config, settled)
        )
        result, _ = ctx.agent.run(
            inputs, "followup-threads", prompt, validate, holds=holds, schema="followup-threads"
        )
        replies = [r for i in items for r in i["replies"]] + list(said)
        by_id = {i["id"]: i for i in items}
        for pid, verdict in result["points"].items():
            if verdict["verdict"] == "implemented":
                evidence = str(verdict.get("evidence", ""))
                verdict["backed"] = backed(git, by_id[pid], evidence, snapshot.head)
            if verdict["verdict"] in ("answered", "acknowledged"):
                verdict["by"] = next(
                    (r["author"] for r in replies if r["id"] == verdict["reply"]), None
                )
        return result["points"]
    finally:
        disk.remove_tree(inputs.parent)


def backed(git: Any, point: Mapping[str, Any], evidence: str, head: str) -> bool:
    """Returns whether the code changed near the line `evidence` cites, path:line at `head`,
    since the commit the point was made on. An implemented verdict stands on such a change, never
    on a reply saying the point was fixed."""
    match = re.fullmatch(r"(.+):(\d+)", evidence)
    if not match or not point.get("commit"):
        return False
    path, line = match.group(1), int(match.group(2))
    try:
        changes = git.git("diff", "-U0", f"{point['commit']}..{head}", "--", path)
    except errors.Error:
        return False
    spans = [
        (int(m.group(3)), 1 if m.group(4) is None else int(m.group(4)))
        for m in diff.HUNK.finditer(changes)
    ]
    return any(start - NEAR <= line < start + max(count, 1) + NEAR for start, count in spans)


def recalled(git: Any, items: Sequence[Point], state: dict[str, Any]) -> set[str]:
    """Returns the commits the points were made on that the clone holds, after fetching the ones
    it lacked. A force-push leaves such a commit outside every ref, so no fetch of the head
    brings it, and without it no change since the point can be shown. A commit the remote did
    not give is asked for again the next day, since the failure may have been the network's."""
    got: set[str] = set()
    lost, today = state.setdefault("lost", {}), clock.now()[:10]
    commits = dict.fromkeys(str(i.get("commit") or "") for i in items)
    for commit in commits:
        if not COMMIT.fullmatch(commit) or lost.get(commit) == today:
            continue
        try:
            git.git("cat-file", "-e", f"{commit}^{{commit}}")
            got.add(commit)
            continue
        except errors.Error:
            pass
        try:
            git.fetch(refs=(commit,))
            got.add(commit)
            lost.pop(commit, None)
        except errors.Error as error:
            log.info(f"commit {commit[:7]} of a review point not fetched: {error}")
            lost[commit] = today
    return got


def unbacked(verdict: Mapping[str, Any]) -> bool:
    """Returns whether a verdict reads a point as implemented with no change in the code behind
    it, which settles nothing."""
    return verdict.get("verdict") == "implemented" and not verdict.get("backed")


def answered(ctx: Context, snapshot: Snapshot, state: dict[str, Any], items: list[Point]) -> None:
    """Adds to each point the answers to the posted note left in the conversation since the note
    was posted. An answer to the note answers the points it lists."""
    posted = state.get("note") if (state.get("note") or {}).get("posted") else None
    if not posted:
        return
    answers = [
        reply(c)
        for c in ctx.github.pages(f"/repos/{snapshot.repo}/issues/{snapshot.number}/comments")
        if not identity.is_self(c, ctx.identity) and (c.get("created_at") or "") > posted["at"]
    ]
    for item in items:
        if item["id"] in posted.get("points", []):
            item["replies"] += [
                a for a in answers if a["id"] not in {r["id"] for r in item["replies"]}
            ]


def judged(
    pipeline: Pipeline,
    run: Run,
    snapshot: Snapshot,
    pr: dict[str, Any],
    items: list[Point],
    state: dict[str, Any],
    budget: Budget,
    git: Any,
) -> tuple[list[Point], bool]:
    """Records a verdict for each point that changed since its last one, and returns the points
    with untrusted ones withheld on a private repository. The flag is False when the tick has no
    analysis left for a changed point, which then keeps its earlier verdict, if any."""
    ctx = pipeline.ctx
    holds = context.visibility(pr)
    withheld = 0
    if holds is Visibility.PRIVATE:
        items, withheld = withhold(items, ctx.config, ctx.identity.login)
    there = recalled(git, items, state)
    # An answer recorded before its replier was, or a fix before its change was looked for or
    # while the commit it is measured from was missing, is read again, since who answered and what
    # changed decide. `measured` says the commit was there, so such a fix is read again once and
    # at whichever tick has an analysis left for it.
    fresh = [
        i
        for i in items
        if (v := state["verdicts"].get(i["id"], {})).get("seen") != fingerprint(i, snapshot.head)
        or (v["verdict"] == "answered" and "by" not in v)
        or (v["verdict"] == "implemented" and "backed" not in v)
        or (unbacked(v) and not v.get("measured") and i.get("commit") in there)
    ]
    if not fresh:
        return items, True
    if budget.analyses <= 0:
        return items, False
    budget.analyses -= 1
    verdicts = analyse(
        pipeline,
        run,
        snapshot,
        fresh,
        git,
        elsewhere(ctx.github, ctx.identity, snapshot, run),
        holds=holds,
        withheld=withheld,
        settled={
            k: v["verdict"]
            for k, v in state["verdicts"].items()
            if k not in {i["id"] for i in fresh}
        },
    )
    for item in fresh:
        state["verdicts"][item["id"]] = dict(
            verdicts[item["id"]],
            seen=fingerprint(item, snapshot.head),
            at=clock.now(),
            measured=item.get("commit") in there,
        )
    return items, True


def unchecked(
    ctx: Context, snapshot: Snapshot, items: Sequence[Point], state: Mapping[str, Any], author: str
) -> list[tuple[Point, Mapping[str, Any]]]:
    """Returns the threads whose words the code was not checked against at this head, each with
    what it raised: the bot's own read as implemented, with the finding it opened with, and
    another person's that only the pull request's `author` resolved, which nobody else settled
    and whose author the bot has not told yet."""
    posts = ctx.ledger.publications()
    result = []
    for item in items:
        verdict = state["verdicts"].get(item["id"], {})
        if (
            not item.get("comment_id")
            or (verdict.get("recheck") or {}).get("head") == snapshot.head
        ):
            continue
        if item["author"] == ctx.identity.login:
            if verdict.get("verdict") == "implemented" and (
                finding := opened(posts, snapshot.key, item)
            ):
                result.append((item, finding))
        elif concern(item, verdict, author, state):
            result.append((item, {"body": item["body"], "line": item.get("line")}))
    return result


def concern(item: Point, verdict: Mapping[str, Any], author: str, state: Mapping[str, Any]) -> bool:
    """Returns whether a person's thread was resolved only by the pull request's `author`, with
    nothing someone else said settling it, and its author not yet told: GitHub hides it, so the
    person who raised it may believe it was addressed. A thread the bot resolved itself is settled
    by the bot's own reading."""
    return (
        item["author"] not in (None, author)
        and item["id"] not in (state.get("resolved") or {})
        and bool(item.get("path"))
        and item.get("resolved_by") == author
        and verdict.get("verdict") != "moot"
        and not (verdict.get("verdict") == "answered" and verdict.get("by") not in (None, author))
        and item["id"] not in (state.get("watched") or {})
    )


def rechecking(
    pipeline: Pipeline,
    run: Run,
    snapshot: Snapshot,
    pr: Mapping[str, Any],
    items: Sequence[Point],
    state: dict[str, Any],
    budget: Budget,
    git: Any,
    spent: bool,
) -> None:
    """Checks the code again for each of the bot's own findings read as implemented, with
    `resolve_settled` on: a fix the head shows wherever it landed backs the verdict, and a defect
    still there takes the backing away, whatever changed near the line. It shares the tick's
    analysis of the pull request, or takes one when none was `spent`."""
    ctx = pipeline.ctx
    if ctx.config.followup.resolve_settled is Running.OFF:
        return
    pending = unchecked(ctx, snapshot, items, state, str(identity.author(pr)))
    if not pending or not (spent or budget.analyses > 0):
        return
    if not spent:
        budget.analyses -= 1
    holds = context.visibility(pr)
    for pid, said in rechecked(pipeline, run, snapshot, pending, git, holds).items():
        verdict = state["verdicts"][pid]
        verdict["recheck"] = said | {"head": snapshot.head, "at": clock.now()}
        if said["verdict"] != "inconclusive" and verdict.get("verdict") == "implemented":
            verdict["backed"] = said["verdict"] == "fixed"


def rechecked(
    pipeline: Pipeline,
    run: Run,
    snapshot: Snapshot,
    pending: Sequence[tuple[Point, Mapping[str, Any]]],
    git: Any,
    holds: Visibility,
) -> dict[str, dict[str, Any]]:
    """Returns, for each thread, whether the head still has the defect its finding states, as
    `borne_out.judged` tells it."""
    ctx = pipeline.ctx
    inputs = ctx.store.workdir(DOCUMENT) / "recheck"
    try:
        inputs.mkdir()
        shutil.copytree(run.root / "head", inputs / "repo")
        shown = []
        for item, finding in pending:
            try:
                since = git.git("diff", f"{item['commit']}..{snapshot.head}", "--", item["path"])
            except errors.Error:
                since = "unavailable: the commented commit is not in the local history"
            shown.append(
                {
                    "id": item["id"],
                    "title": finding.get("title"),
                    "body": finding.get("body"),
                    "path": item["path"],
                    "line": finding.get("line") or item.get("line"),
                    "quote": finding.get("quote"),
                    "changes_since": since[:DIFF_LIMIT],
                }
            )
        return borne_out.judged(ctx, inputs, shown, holds)
    finally:
        disk.remove_tree(inputs.parent)


def opened(posts: Sequence[Post], key: str, point: Point) -> Mapping[str, Any] | None:
    """Returns the finding the bot posted as this thread's first comment."""
    return next(
        (
            c
            for p in posts
            if p["key"] == key
            for c in p["comments"]
            if c.get("path") == point["path"] and point["body"].startswith(rendered(c))
        ),
        None,
    )

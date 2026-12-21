"""An ACK with the head's hash on a pull request where a complete review left nothing blocking."""

import dataclasses
import datetime as dt
import enum
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import signature
from oakagent.basis import clock, disk, errors, identity, log, once, repository
from oakagent.basis.github import APIError
from oakagent.basis.store import Store
from oakagent.checks import commit_messages, decisions, description, followup, sweep
from oakagent.checks.service import Phase, Service, at
from oakagent.config import Config, Mode, Running
from oakagent.ledger import Entry, Status, done, earlier_recipe, failing, given_up, reviewed_run
from oakagent.review import (
    coverage,
    defer,
    gate,
    guard,
    history,
    proofs,
    publish,
    recheck,
    salvage,
)
from oakagent.review.context import Context, clone
from oakagent.review.pipeline import Pipeline, departed
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

DOCUMENT = "acks"
SEEN = "heads-seen"
REQUESTS = "review-requests"
KIND = "ACK"
# Why each queued pull request has no ACK at its head, as the last tick that looked at it found.
WAITS = "ack-waits"
# The heads a review was set aside for once, so one of the `RETRY` reasons could clear.
RETRIES = "ack-retries"
PUSHED = "pushed since the tick read the queue"
FOUND = defer.FOUND
UNREVIEWED = "not every commit was reviewed"
EARLIER = "reviewed under an earlier recipe"
TRIVIAL = "not reviewed: the change was triaged as trivial"
# How a wait recorded before `TRIVIAL` was worded says it.
TRIVIAL_BEFORE = "trivial diff"
OWN = "the bot opened this pull request"
UNRECORDED = "the review left no record of its guard or blind recheck"
REPEATED = "a finding repeats a comment of the bot's that nothing settled"
UNFOLLOWED = "review points not checked at this head yet"
TICK_LIMIT = "ACK limit for this tick reached"
DAY_LIMIT = "daily ACK limit reached"
NO_POSTS = "author asked for no posts"
UNCLEAN = "this head is not reviewed yet under the current recipe"
POSTED = "the review posted findings on this head: it waits for a push"
COVERED = "earlier comments already say this head's findings: it waits for a push"
GIVEN_UP = "the review of this head kept failing: it waits for a push"
UNQUIET = "head not quiet yet"
UNWORDED = "a confirmed defect could not be worded"
UNPLACED = "a finding could not be placed on its line"
INCONCLUSIVE = "a verification was inconclusive"
HISTORY = "the check of the branch's history failed"
UNSAID = "a reviewer requested changes without saying which"
# What an answer to a review request says of a wait on the bot itself.
INCOMPLETE = "the review of this head is not complete"
# The causes of a drop that leave a confirmed defect unsaid.
MISSTATED = frozenset({gate.Cause.OVERCLAIMED.value, gate.Cause.UNMEASURED.value})


class Party(enum.Enum):
    """Who acts next on a reason an ACK waits for. No reason waits on a maintainer of the
    repository reviewed."""

    # oakagent itself, at a later tick.
    AGENT = "agent"
    # The pull request's author, answering or changing the code in the normal loop.
    AUTHOR = "author"
    # Nobody: the head has to stay quiet.
    TIME = "time"
    # Nobody, ever: no ACK by design.
    NEVER = "never"
    # Whoever runs oakagent: no tick and no reply ends the wait.
    OPERATOR = "operator"


PARTIES = {
    PUSHED: Party.AGENT,
    FOUND: Party.AUTHOR,
    UNREVIEWED: Party.OPERATOR,
    guard.ENTRY: Party.AGENT,
    guard.ENTRY_UNCONTAINED: Party.NEVER,
    guard.ENTRY_UNCONTAINED_BEFORE: Party.NEVER,
    # Nothing the guard found is posted, so the author does not know to act.
    guard.ENTRY_EFFECT: Party.OPERATOR,
    guard.ENTRY_POLICY: Party.OPERATOR,
    guard.HIDDEN: Party.AUTHOR,
    guard.IDENTITY: Party.AGENT,
    guard.SOURCE: Party.AGENT,
    guard.SOURCE_UNPROVEN: Party.OPERATOR,
    EARLIER: Party.AGENT,
    TRIVIAL: Party.NEVER,
    TRIVIAL_BEFORE: Party.NEVER,
    OWN: Party.NEVER,
    UNRECORDED: Party.AGENT,
    REPEATED: Party.AUTHOR,
    UNFOLLOWED: Party.AGENT,
    TICK_LIMIT: Party.AGENT,
    DAY_LIMIT: Party.AGENT,
    NO_POSTS: Party.NEVER,
    UNCLEAN: Party.AGENT,
    POSTED: Party.AUTHOR,
    COVERED: Party.AUTHOR,
    GIVEN_UP: Party.AUTHOR,
    UNQUIET: Party.TIME,
    UNWORDED: Party.AGENT,
    UNPLACED: Party.AGENT,
    INCONCLUSIVE: Party.AGENT,
    HISTORY: Party.AGENT,
    UNSAID: Party.AUTHOR,
    # Nothing of it is posted, so the author does not know to act.
    recheck.DISMISSED: Party.OPERATOR,
    recheck.UNJUDGED: Party.AGENT,
    defer.UNPOSTED: Party.AGENT,
    defer.FOLLOWS: Party.AUTHOR,
    description.UNCHECKED: Party.AGENT,
    decisions.UNCHECKED: Party.AGENT,
    commit_messages.UNCHECKED: Party.AGENT,
}


# The reasons on the agent that a step of a later tick ends by itself: a check, a post, a limit
# that opens again, or the entry points run in the VM.
STEPPED = frozenset(
    {
        PUSHED,
        UNFOLLOWED,
        TICK_LIMIT,
        DAY_LIMIT,
        guard.ENTRY,
        recheck.UNJUDGED,
        defer.UNPOSTED,
        description.UNCHECKED,
        decisions.UNCHECKED,
        commit_messages.UNCHECKED,
    }
)
# The reasons no step of a tick clears on a finished review: a review made before the checks they
# rest on, under an earlier recipe, or one whose stage failed. A second review of the head clears
# them or shows they stay, so each head gets one, and after it they wait on the operator.
RETRY = frozenset(
    {
        UNCLEAN,
        EARLIER,
        UNRECORDED,
        UNWORDED,
        UNPLACED,
        INCONCLUSIVE,
        HISTORY,
        guard.IDENTITY,
        guard.SOURCE,
    }
)


def retried(store: Store, snapshot: Snapshot) -> bool:
    """Returns whether the review of this head was already set aside for a `RETRY` reason."""
    return snapshot.head in (store.document(RETRIES).read({}).get(snapshot.key) or {})


def party(reason: str) -> Party:
    """Returns who acts next on `reason`. Open review points are the author's, and a reason the
    map does not know is oakagent's."""
    if reason.endswith((" review point open", " review points open")):
        return Party.AUTHOR
    return PARTIES.get(reason, Party.AGENT)


def parties(reasons: Sequence[str], *, spent: bool = False) -> dict[str, str]:
    """Returns the party of each reason, by reason, as the `ack_waits` records give it. With
    `spent`, the head had its second review, so a `RETRY` reason waits on the operator."""
    return {
        reason: (Party.OPERATOR if spent and reason in RETRY else party(reason)).value
        for reason in reasons
    }


def ledger(store: Store) -> dict[str, Any]:
    """Returns the recorded ACKs by pull request key, posted or not. Empty before the first ACK."""
    return store.document(DOCUMENT).read({})


def first_seen(store: Store, snapshot: Snapshot) -> dt.datetime:
    """Returns when this harness first saw the head, recording the moment on the first look."""
    with store.document(SEEN).mutate({}) as seen:
        key = f"{snapshot.key}@{snapshot.head}"
        if key not in seen:
            seen[key] = clock.now()
        return dt.datetime.fromisoformat(seen[key])


def requested(
    store: Store, snapshot: Snapshot, pr: Mapping[str, Any], me: identity.Identity
) -> bool:
    """Returns whether a review of this head was asked of the bot through GitHub's own request. An
    ACK is a comment and leaves the request standing, so the request counts only for the head it
    was first seen on: after a push it has to be made again."""
    asked = asking(pr, me)
    with store.document(REQUESTS).mutate({}) as seen:
        if asked and snapshot.key not in seen:
            seen[snapshot.key] = snapshot.head
        elif not asked:
            seen.pop(snapshot.key, None)
        return asked and seen.get(snapshot.key) == snapshot.head


def asking(pr: Mapping[str, Any], me: identity.Identity) -> bool:
    """Returns whether `me` is among the pull request's requested reviewers right now, whatever
    head the request was made on."""
    return any((r or {}).get("login") == me.login for r in pr.get("requested_reviewers") or [])


def asked_again(ctx: Context, snapshot: Snapshot, pr: Mapping[str, Any]) -> bool:
    """Returns whether the bot's standing review request came after the last review of this head,
    since asking is a reason to look again. The review it brings is newer than the request, so a
    request asks only once."""
    if not asking(pr, ctx.identity):
        return False
    events = ctx.github.pages(f"/repos/{snapshot.repo}/issues/{snapshot.number}/timeline")
    asked = [
        clock.parse(e["created_at"])
        for e in events
        if e.get("event") == "review_requested"
        and (e.get("requested_reviewer") or {}).get("login") == ctx.identity.login
    ]
    reviewed = ctx.ledger.entry(snapshot.key).get("reviewed_at")
    return bool(asked) and (not reviewed or clock.parse(reviewed) < max(asked))


def answer(pipeline: Pipeline, queue: Sequence[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Answers, once per head, each requested review that found nothing new, with the reasons an
    ACK would wait for when there are any, never on a pull request the bot opened. GitHub
    withdraws the request only when a review is submitted, and a clean run submits none."""
    ctx = pipeline.ctx
    if ctx.mode is Mode.DRY:
        return []
    done = []
    for pr in queue:
        snapshot = Snapshot.from_pr(pr)
        if (
            not asking(pr, ctx.identity)
            or identity.is_self(pr, ctx.identity)
            or identity.author(pr) in ctx.config.github.no_post_authors
            or not ctx.ledger.reviewed(snapshot, pipeline.recipe)
            or withheld(ctx.ledger.entry(snapshot.key))
        ):
            continue
        with sweep.attempted("review request not answered", snapshot.key):
            if not asked_again(ctx, snapshot, pr) and (review := respond(ctx, snapshot)):
                done.append((snapshot.key, {"head": snapshot.head, "review_id": review["id"]}))
    return done


def withheld(entry: Mapping[str, Any]) -> bool:
    """Returns whether a covered review held back something not yet said, such as a question over
    the allowance or a finding kept from private text. An answer of nothing new would deny it."""
    if entry.get("status") != publish.Outcome.COVERED.value or not entry.get("run_dir"):
        return False
    drops = disk.read(Path(entry["run_dir"]) / "publication.json", {}).get("suppressed", [])
    return any(d.get("reason") != publish.ALREADY_SAID for d in drops)


def respond(ctx: Context, snapshot: Snapshot) -> dict[str, Any] | None:
    """Submits a comment review that says the head has nothing blocking, or why it may not say
    so, which withdraws the bot's review request. Returns `None` when a push or an earlier review
    already settled the request, when an earlier attempt's review landed, or when the run that
    reviewed the head is gone and nothing can be said of it."""
    entry = ctx.ledger.entry(snapshot.key)
    if (root := reviewed_run(entry, snapshot.head)) is None:
        return None
    base = f"/repos/{snapshot.repo}/pulls/{snapshot.number}"
    # The queue was read when the tick began; a review posted since then withdrew the request.
    current = ctx.github.get(base)
    if Snapshot.from_pr(current).head != snapshot.head or not asking(current, ctx.identity):
        return None
    # A base that moved under the same head may have brought commits no review read: the head
    # is reviewed again before anything is said of it.
    now = Snapshot.from_pr(current)
    if unread(ctx, entry, Run(root, now, entry.get("recipe", "")), now):
        if ctx.mode is not Mode.DRY:
            ctx.ledger.again(now, entry.get("identities") or {})
        return None
    tag = once.marker("answer", f"{snapshot.key}@{snapshot.head}")
    short = f"`{snapshot.head[:7]}`"
    said = any(p["key"] == snapshot.key for p in ctx.ledger.publications())
    reasons = held(ctx, entry, root, snapshot.head, current)
    # A covered review's findings are in the earlier comments the answer points to.
    if entry.get("status") == publish.Outcome.COVERED.value:
        reasons = [r for r in reasons if r != FOUND]
    # The ACK's tick reads the review points; until it has, the answer waits for it.
    if reasons == [UNFOLLOWED] and ctx.config.ack.run is not Running.OFF:
        return None
    if reasons:
        text = f"Reviewed {short}: {held_text(reasons)}"
    elif said:
        text = f"Reviewed {short} again: nothing to add to the earlier comments."
    else:
        text = f"Reviewed {short}: nothing blocking."
    payload = {
        "commit_id": snapshot.head,
        "event": "COMMENT",
        "body": f"{text}\n\n{signature.footer(config=ctx.config)}\n{tag}",
    }
    sending = once.outbox(f"{base}/reviews", payload, f"{base}/reviews", tag)
    if once.landed(ctx, sending):
        return None
    identity.verify(ctx.identity, ctx.github)
    return ctx.github.post(sending["path"], payload)


def unreadable(pipeline: Pipeline, snapshot: Snapshot) -> list[str]:
    """Returns the reviewers whose standing request for changes has no words to read. A request
    that names the changes it wants is one more open point instead, and the ACK waits until each
    open point is settled."""
    ctx = pipeline.ctx
    github, base = ctx.github, f"/repos/{snapshot.repo}/pulls/{snapshot.number}"
    asked = followup.requests(github.pages(f"{base}/reviews"), login=ctx.identity.login)
    if not asked:
        return []
    inline = github.pages(f"{base}/comments")
    return [
        who
        for who, value in asked.items()
        if not (value["review"].get("body") or "").strip()
        and not any(c.get("pull_request_review_id") in value["ids"] for c in inline)
    ]


def covered(ctx: Context, entry: Mapping[str, Any], head: str) -> list[Path] | None:
    """Returns the runs that reviewed every change of a cut head, head run first, then the earlier
    runs of files a push carried over. Returns None unless coverage of the head is complete and no
    run settled at it since."""
    review = ctx.config.review
    if not review.coverage:
        return None
    record = entry.get("coverage") or {}
    if record.get("head") != head or not coverage.complete(record):
        return None
    named = record.get("runs") or [entry["run_dir"]]
    held = [file.get("run") for file in record["files"].values()]
    if entry["run_dir"] not in named or None in held:
        return None
    runs = [Path(p) for p in dict.fromkeys([*named, *held])]
    if not all(root.is_dir() for root in runs):
        return None
    cut = len(disk.read(runs[0] / "commits.json", [])) > review.max_commits_per_pr
    return runs if cut else None


def doubts(root: Path) -> list[str]:
    """Returns the reasons from one run that an ACK saying nothing blocks would deny."""
    reasons = []
    final = disk.read(root / "final.json", {})
    if (root / "failure.json").exists() or final.get("post"):
        reasons.append(FOUND)
    dropped = [x for x in final.get("suppressed", []) if isinstance(x, dict)]
    # A defect confirmed but worded or counted wrongly is still a finding, so no ACK may say none.
    if any(x.get("wording") or x.get("cause") in MISSTATED for x in dropped):
        reasons.append(UNWORDED)
    # A finding whose quote stands elsewhere in its file was never weighed, so it may be real; one
    # whose quote is nowhere was made up. A run from before the distinction counts as the first.
    if any(
        x.get("cause") == gate.Cause.UNQUOTED.value and x.get("elsewhere", True) for x in dropped
    ):
        reasons.append(UNPLACED)
    # A finding set aside for the cap was never verified, and nothing posted may be left to say so.
    unweighed = any(x.get("cause") == gate.Cause.OVER_BUDGET.value for x in dropped)
    if salvage.unsettled(root) or (unweighed and not final.get("post")):
        reasons.append(INCONCLUSIVE)
    # A finding a comment or the description talked away may be real all the same.
    reasons += [r for r in defer.held(root) if r not in reasons]
    # A review writes both records, the recheck unless triage skipped it, so a missing one is
    # no evidence that nothing holds the ACK.
    deep = disk.read(root / "triage.json", {}).get("deep", True)
    if not (root / guard.RECORD).is_file() or (deep and not (root / recheck.RECORD).is_file()):
        reasons.append(UNRECORDED)
    return reasons


def head_run(entry: Mapping[str, Any], root: Path, head: str) -> Path:
    """Returns the run that reviewed the head itself. While coverage is under way the entry names
    the last chunk run, which has no triage."""
    record = entry.get("coverage") or {}
    named = record.get("runs") if record.get("head") == head else None
    return Path(named[0]) if named else root


def opened(count: int) -> str:
    """Returns the reason for `count` review points left open."""
    return "1 review point open" if count == 1 else f"{count} review points open"


def followed(ctx: Context, entry: Entry, root: Path, pr: Mapping[str, Any]) -> list[str]:
    """Returns the reasons the follow-up of `pr`'s head denies that nothing blocks: the review
    points its last check left open, a finding that repeats a comment of the bot's nothing
    settled, or no check of that head, or none since a point it never read appeared."""
    snapshot = Snapshot.from_pr(dict(pr))
    left = followup.unsettled(ctx.store, snapshot)
    # A thread someone opened since the check is a point it never read.
    if left is None or followup.unread(ctx, snapshot, pr):
        return [UNFOLLOWED]
    reasons = [opened(len(left))] if left else []
    runs = covered(ctx, entry, snapshot.head) or [root]
    # A deferred finding a review thread raised waits on that thread as on any review point.
    if any(f"thread-{thread}" in left for run in runs for thread in defer.follows(run)):
        reasons.append(defer.FOLLOWS)
    if followup.repeated(ctx, runs, snapshot, pr):
        reasons.append(REPEATED)
    return reasons


def held(
    ctx: Context, entry: Entry, root: Path, head: str, pr: Mapping[str, Any] | None = None
) -> list[str]:
    """Returns the reasons from the review of `head`, at the run `root` and the runs covering a
    cut head, that anything saying nothing blocks would deny: an ACK and an answer to a review
    request alike. A review adopted from an earlier recipe, or a change triaged as trivial, was
    not reviewed deeply under the current one. With `pr`, the follow-up's reasons count too; the
    ACK weighs them itself, once the follow-up check ran."""
    runs = covered(ctx, entry, head)
    reasons = list(dict.fromkeys(r for run in runs or [root] for r in doubts(run)))
    if earlier_recipe(entry):
        reasons.append(EARLIER)
    # The guard's rules fire on ordinary build files far more often than on harm, so one that only
    # fired decides what the bot runs and holds no ACK. The runs that cover a cut head may be of
    # earlier heads, so only this one's guard counts.
    reasons += guard.load(root).holds()
    head_root = head_run(entry, root, head)
    if history.failed(head_root):
        reasons.append(HISTORY)
    if not disk.read(head_root / "triage.json", {}).get("deep"):
        reasons.append(TRIVIAL)
    commits = disk.read(head_root / "commits.json", [])
    # A list without the head is one GitHub cut, so what it calls the newest commits are not.
    whole = any(commit.get("sha") == head for commit in commits)
    if not whole or (len(commits) > ctx.config.review.max_commits_per_pr and not runs):
        reasons.append(UNREVIEWED)
    return reasons + (followed(ctx, entry, root, pr) if pr is not None else [])


def held_text(reasons: Sequence[str]) -> str:
    """Returns the sentence an answer to a review request gives instead of nothing blocking: the
    reasons the pull request's author acts on or can remove with a push, and how much of the
    change the review read. What waits on the bot itself, such as a finding it holds back, its
    limits or its records, is the bot's own state, shown on its dashboard and never posted: the
    answer says only that the review is not complete. With the review complete and its threads
    alone unread, it has nothing to add."""
    if set(reasons) == {UNFOLLOWED}:
        return "nothing to add."
    told = {UNREVIEWED, TRIVIAL, guard.ENTRY_EFFECT, guard.SOURCE_UNPROVEN}
    theirs = [r for r in reasons if party(r) is Party.AUTHOR or r in told]
    return f"not cleared: {'; '.join(theirs) or INCOMPLETE}."


def unreviewed(entry: Entry, snapshot: Snapshot, recipe: str, run: Run | None) -> str | None:
    """Returns why `entry` is no clean review of `snapshot` under `recipe`, `None` when it is one.
    A review that finished with findings is reviewed again only after a push, so its reason names
    the push; `UNCLEAN` is left for a head a later tick reviews by itself. A clean review stands
    whatever the base, as `Ledger.reviewed` has it: a moved base is no push to the head. `unread`
    tells the moved base that brought commits the review did not read."""
    status = entry.get("status")
    if done(entry, snapshot.head, recipe):
        if status == Status.PUBLISHED.value:
            return POSTED
        if status == Status.COVERED.value:
            return COVERED
        return None if run and run.root.is_dir() else UNCLEAN
    if failing(entry, snapshot.head) and given_up(entry):
        return GIVEN_UP
    return UNCLEAN


def blockers(
    pipeline: Pipeline, run: Run | None, snapshot: Snapshot, pr: Mapping[str, Any]
) -> list[str]:
    """Returns every reason not to ACK this head. An empty list means the review saw everything
    and left nothing blocking."""
    ctx = pipeline.ctx
    config = ctx.config
    reasons = []
    if identity.author(pr) in config.github.no_post_authors:
        reasons.append(NO_POSTS)
    # The bot vouches for no change it made itself.
    if identity.is_self(pr, ctx.identity):
        reasons.append(OWN)
    entry = ctx.ledger.entry(snapshot.key)
    unclean = unreviewed(entry, snapshot, pipeline.recipe, run)
    if unclean or not run:
        return [*reasons, unclean or UNCLEAN]
    # A base that moved under the same head may have brought commits no review read.
    if unread(ctx, entry, run, snapshot):
        return [*reasons, UNCLEAN]
    reasons.extend(held(ctx, entry, run.root, snapshot.head))
    commits = disk.read(head_run(entry, run.root, snapshot.head) / "commits.json", [])
    # The head is quiet since the later of commit time and first sight, so an old commit pushed
    # now is not taken as settled.
    pushed = (
        ((commits[-1].get("commit") or {}).get("committer") or {}).get("date") if commits else None
    )
    seen = first_seen(ctx.store, snapshot)
    quiet = dt.timedelta(hours=config.ack.quiet_hours)
    since = max(clock.parse(pushed), seen) if pushed else seen
    # A review request does not shorten the wait: the head it was first seen on may be a push made
    # after the person asked.
    if dt.datetime.now(dt.UTC) - since < quiet:
        reasons.append(UNQUIET)
    # The description is the series' cover letter: an ACK waits until it was checked at this head.
    if stale := description.blocker(pipeline, snapshot, dict(pr)):
        reasons.append(stale)
    if waiting := decisions.blocker(pipeline, snapshot, dict(pr)):
        reasons.append(waiting)
    # The ACK also waits until the message of every commit at the head was checked.
    if unchecked := commit_messages.blocker(pipeline, snapshot, run):
        reasons.append(unchecked)
    if not reasons and unreadable(pipeline, snapshot):
        reasons.append(UNSAID)
    return reasons


def body(
    head: str,
    commits: Sequence[Mapping[str, Any]],
    rebased_from: str | None = None,
    *,
    config: Config,
    aside: int = 0,
    awaiting: Sequence[str] = (),
    described: Sequence[str] = (),
    noted: int = 0,
    threads: str = "",
    requested: Sequence[str] = (),
    undecided: int = 0,
    unreachable: int = 0,
    blobs: int = 0,
    unrun: bool = False,
) -> str:
    """Returns the ACK's text: the head with the count of candidates the review set aside and of
    the deferred findings posted as notes, then, when `unrun`, that no reproducing test was run,
    then how the review threads it read were settled, then the threads the head settled that wait
    for the people who left them, then what the description misses, then the footer with the span of
    commits the ACK covers. `requested` are the reviewers whose request for changes still stands on
    GitHub: the ACK waits on none, and says so that no reader takes it for their word.
    The first line opens with `ACK <hash>`, the head's full hash,
    so the ACK names one commit; an earlier ACK's short hash is a prefix of it, so either is
    found."""
    short, n = head[:7], len(commits)
    count = f"{n} commit{'s' if n > 1 else ''}"
    if rebased_from:
        span = f"rebase of {rebased_from[:7]} · same {count}"
    elif n > 1:
        span = f"{commits[0]['sha'][:7]}..{short} · {count}"
    else:
        span = f"{short} · {count}"
    left = ""
    if awaiting:
        one = len(awaiting) == 1
        named = "One thread" if one else f"{len(awaiting)} threads"
        waits = "waits for its reviewer" if one else "wait for their reviewers"
        left = (
            f"{named} settled at this head {waits} to resolve:\n\n" + "\n".join(awaiting) + "\n\n"
        )
    if requested:
        verb = "stands" if len(requested) == 1 else "stand"
        left += f"The request for changes of {', '.join(requested)} still {verb}.\n\n"
    if described:
        left += "The description is out of date:\n\n" + "\n".join(described) + "\n\n"
    if undecided:
        one = undecided == 1
        left += (
            f"{'One finding' if one else f'{undecided} findings'} the review dropped "
            f"{'was' if one else 'were'} judged again, twice, with no conclusion either way. "
            f"{'It holds' if one else 'They hold'} nothing here.\n\n"
        )
    if unreachable:
        one = unreachable == 1
        left += (
            f"{'One finding is' if one else f'{unreachable} findings are'} real but shown "
            f"unreachable in this head, and {'was' if one else 'were'} not posted.\n\n"
        )
    if blobs:
        one = blobs == 1
        left += (
            f"{'One encoded blob' if one else f'{blobs} encoded blobs'} this head changes "
            f"{'decodes' if one else 'decode'} to bytes that are neither text nor an archive, "
            f"and {'was' if one else 'were'} read as data, not as code.\n\n"
        )
    notes = f", {noted} deferred finding{'s' if noted > 1 else ''} noted" if noted else ""
    said = f"{KIND} {head}: nothing blocking ({aside} set aside{notes})"
    ran = f"{guard.UNRUN}; a review agent may have run some in its sandbox.\n\n" if unrun else ""
    tallied = f"{threads}\n\n" if threads else ""
    return f"{said}\n\n{ran}{tallied}{left}{signature.footer(span, config=config)}"


def standing(ctx: Context, snapshot: Snapshot) -> list[str]:
    """Returns the reviewers whose request for changes on this pull request still stands."""
    reviews = ctx.github.pages(f"/repos/{snapshot.repo}/pulls/{snapshot.number}/reviews")
    return sorted(followup.requests(reviews, login=ctx.identity.login))


def set_aside(ctx: Context, snapshot: Snapshot, run: Run) -> int:
    """Returns how many candidates the runs behind an ACK of this head set aside, each covering
    run counted when coverage cut the head."""
    runs = covered(ctx, ctx.ledger.entry(snapshot.key), snapshot.head) or [run.root]
    return sum(len(disk.read(root / "candidates.json", {}).get("post", [])) for root in runs)


def noted(ctx: Context, snapshot: Snapshot, run: Run) -> int:
    """Returns how many deferred findings the runs behind an ACK of this head posted as notes."""
    runs = covered(ctx, ctx.ledger.entry(snapshot.key), snapshot.head) or [run.root]
    return sum(map(defer.noted, runs))


def tally(ctx: Context, snapshot: Snapshot, run: Run, count: Callable[[Path], int]) -> int:
    """Returns the sum of `count` over the runs behind an ACK of this head."""
    runs = covered(ctx, ctx.ledger.entry(snapshot.key), snapshot.head) or [run.root]
    return sum(map(count, runs))


def open_rechecks(ctx: Context, snapshot: Snapshot, run: Run) -> int:
    """Returns how many dropped findings the runs behind an ACK of this head left undecided."""
    runs = covered(ctx, ctx.ledger.entry(snapshot.key), snapshot.head) or [run.root]
    return sum(map(recheck.undecided, runs))


def awaiting(store: Store, snapshot: Snapshot, name: str = "awaiting") -> list[str]:
    """Returns the threads the follow-up check found settled at this head that wait for their
    reviewers, or with `name` "described" what the description misses at this head."""
    found = (followup.ledger(store).get(snapshot.key) or {}).get(name) or {}
    return list(found.get("lines", [])) if found.get("head") == snapshot.head else []


@dataclasses.dataclass(frozen=True)
class Ready:
    """A head the review saw everything of, with no review point left open."""

    run: Run
    commits: list[dict[str, Any]]
    patch_ids: list[str]
    previous: dict[str, Any] | None
    rebased: bool


def recording(ctx: Context) -> bool:
    """Returns whether an ACK is only recorded, never posted, because the run or `ack.run` is
    dry."""
    return ctx.mode is Mode.DRY or ctx.config.ack.run is Running.DRY


def waiting(
    waits: dict[str, Any], snapshot: Snapshot, reasons: list[str], *, spent: bool = False
) -> None:
    """Records why `snapshot`'s head has no ACK yet, with who acts next on each reason; an empty
    `reasons` clears the record. `spent` is as for `parties`."""
    if reasons:
        waits[snapshot.key] = {
            "head": snapshot.head,
            "at": clock.now(),
            "reasons": reasons,
            "party": parties(reasons, spent=spent),
        }
    else:
        waits.pop(snapshot.key, None)


def ready(
    pipeline: Pipeline,
    pr: dict[str, Any],
    snapshot: Snapshot,
    record: Mapping[str, Any],
    *,
    budget: followup.Budget,
    waits: dict[str, Any],
) -> Ready | None:
    """Returns the head as `Ready` for an ACK, or None with the reason recorded in `waits`. A head
    whose ACK was already given has no reason to wait."""
    ctx = pipeline.ctx
    first_seen(ctx.store, snapshot)
    previous = record.get(snapshot.key)
    # A dry ACK of this head stays a record, so turning posting on sends no backlog.
    if previous and previous["head"] == snapshot.head:
        waiting(waits, snapshot, [])
        return None
    entry = ctx.ledger.entry(snapshot.key)
    run = (
        Run(Path(folder), snapshot, entry.get("recipe", ""))
        if (folder := entry.get("run_dir")) and Path(folder).is_dir()
        else None
    )
    if reasons := blockers(pipeline, run, snapshot, pr):
        # Commits a moved base brought are read by a new review of the head. A dry pass changes
        # no record of a live review.
        if run and not recording(ctx) and unread(ctx, entry, run, snapshot):
            ctx.ledger.again(snapshot, entry.get("identities") or {})
        waiting(waits, snapshot, reasons, spent=retried(ctx.store, snapshot))
        return None
    if run is None:
        waiting(waits, snapshot, [UNCLEAN])
        return None
    # The queue was read when the tick began; a push since then is the next tick's.
    if departed(ctx, snapshot):
        waiting(waits, snapshot, [PUSHED])
        return None
    # Unread open points block the ACK, so a failed read leaves it for the next tick.
    if points := followup.check(pipeline, run, snapshot, pr, budget=budget):
        waiting(waits, snapshot, [opened(len(points))])
        return None
    # A finding dropped as said before is still open until its thread was settled.
    if followup.repeated(ctx, covered(ctx, entry, snapshot.head) or [run.root], snapshot, pr):
        waiting(waits, snapshot, [REPEATED])
        return None
    waiting(waits, snapshot, [])
    git = clone(ctx, snapshot.repo)
    patches = git.patch_ids(fork(git, snapshot), snapshot.head)
    ids = sorted(patches.values())
    rebased = bool(previous and previous.get("posted") and previous.get("patch_ids") == ids)
    return Ready(run, disk.read(run.root / "commits.json"), ids, previous, rebased)


def fork(git: repository.Repository, snapshot: Snapshot) -> str:
    """Returns the merge base of `snapshot`'s base and head. A stacked pull request's base is
    the head of the one below it, which a force push there leaves out of the cache, so both are
    fetched when the cache lacks either."""
    try:
        return git.merge_base(snapshot.base, snapshot.head)
    except errors.Error:
        git.fetch(refs=(snapshot.base, snapshot.head))
        return git.merge_base(snapshot.base, snapshot.head)


def unread(ctx: Context, entry: Entry, run: Run, snapshot: Snapshot) -> bool:
    """Returns whether the pull request holds a commit the review of this head did not read. A base
    that moved alone leaves the pull request's commits as they were. A pull request aimed at
    another branch, or one whose parent branch lost commits, gains commits under the same head."""
    was = entry.get("snapshot") or {}
    if (was.get("base"), was.get("base_ref")) == (snapshot.base, snapshot.base_ref):
        return False
    git = clone(ctx, snapshot.repo)
    held = git.patch_ids(fork(git, snapshot), snapshot.head)
    read = {commit["sha"] for commit in disk.read(run.root / "commits.json", [])}
    return not set(held) <= read


def deliver(ctx: Context, sending: dict[str, Any], save: Callable[[], object]) -> dict | None:
    """Delivers the ACK as an edit of the comment a rebase made stale while that comment exists,
    or else as a new comment posted at most once."""
    if edit := sending.get("edit"):
        try:
            return ctx.github.request(edit, "PATCH", sending["payload"])[0] | {"edited": True}
        except APIError as error:
            if error.status not in (404, 410):
                raise
            del sending["edit"]
    return once.deliver(ctx, sending, save)


def blocked(pipeline: Pipeline, snapshot: Snapshot, pr: Mapping[str, Any]) -> bool:
    """Returns whether a push or a reason of `blockers` now stands against the ACK of this head. The
    review points are not read again here: a point opened since waits for the next head's ACK. A
    check that cannot run, on a base not fetched yet or a GitHub error, counts as a reason, and the
    pull requests after this one are still taken."""
    entry = pipeline.ctx.ledger.entry(snapshot.key)
    folder = entry.get("run_dir")
    run = Run(Path(folder), snapshot, entry.get("recipe", "")) if folder else None
    try:
        return departed(pipeline.ctx, snapshot) or bool(
            blockers(pipeline, run if run and run.root.is_dir() else None, snapshot, pr)
        )
    except errors.OPERATIONAL as error:
        log.info(f"ACK of {snapshot.key} kept in, its blockers not read: {error}")
        return True


def earlier(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """Returns the entry that an ACK which never went out replaced."""
    history = entry.get("history") or []
    return {**history[-1], "history": history[:-1]} if history else None


def send(ctx: Context, document: Any, record: dict[str, Any], key: str, *, look: bool) -> bool:
    """Settles the ACK left sending: posts it, or only looks for it by its marker when it may no
    longer go out. An ACK not found and not to be posted gives the record back its earlier entry
    once `once.unsettled` settles it as never made. Returns whether the ACK is on the pull
    request; False also while that is still unknown."""
    entry = record[key]
    sending = entry["sending"]
    comment: dict[str, Any] | None = None
    with sweep.attempted("ACK not posted", key):
        if look:
            comment = once.landed(ctx, sending)
            if comment is None and once.unsettled(sending):
                save(document, record)
                return False
            comment = comment or {}
        else:
            comment = deliver(ctx, sending, lambda: save(document, record)) or {}
    if comment is None:
        return False
    del entry["sending"]
    if comment:
        entry.update(
            posted=True,
            comment_id=comment["id"],
            url=comment.get("html_url"),
            edited=comment.get("edited", False),
        )
        note = followup.ledger(ctx.store).get(key, {}).get("note") or {}
        if sending.get("settles") and note.get("posted"):
            followup.settle_note(ctx.store, key)
    elif before := earlier(entry):
        record[key] = before
    else:
        del record[key]
    save(document, record)
    return bool(comment)


def sent_since(record: Mapping[str, Any], since: dt.datetime) -> int:
    """Counts the ACKs posted or being sent since `since`, rebase edits included."""
    return sum(
        1
        for ack in record.values()
        for this in [ack, *ack.get("history", [])]
        if (this.get("posted") or this.get("sending")) and clock.parse(this["at"]) > since
    )


def run(pipeline: Pipeline, queue: Sequence[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Posts at most `per_tick` ACKs, and `per_day` in any 24 hours."""
    ctx = pipeline.ctx
    value = ctx.config.ack
    if value.run is Running.OFF:
        return []
    dry = recording(ctx)
    began = clock.now()
    document = ctx.store.document(DOCUMENT)
    done: list[tuple[str, dict[str, Any]]] = []
    queued = {Snapshot.from_pr(pr).key for pr in queue}
    with ctx.store.lock("checks/acks", timeout=10):
        # A full pass forgets the waits of pull requests that left the queue. A scoped pass reads
        # its own pull requests alone, so it keeps every other wait.
        waits = {
            k: v
            for k, v in ctx.store.document(WAITS).read({}).items()
            if k in queued or pipeline.scoped
        }
        record = ledger(ctx.store)
        # No pull request waits a tick for its points to be read or for the note that says
        # what its ACK waits on: it would wait behind every pull request ahead of it in the queue.
        budget = followup.Budget(analyses=followup.EVERY)
        asked = {
            Snapshot.from_pr(pr).key: requested(ctx.store, Snapshot.from_pr(pr), pr, ctx.identity)
            for pr in queue
        }

        def limited(snapshot: Snapshot, reason: str) -> None:
            # A head left unread keeps no stale reason, and one already acked has none.
            acked = (record.get(snapshot.key) or {}).get("head") == snapshot.head
            waiting(waits, snapshot, [] if acked else [reason])

        for pr in sorted(queue, key=lambda item: not asked[Snapshot.from_pr(item).key]):
            snapshot = Snapshot.from_pr(pr)
            if len(done) >= value.per_tick:
                limited(snapshot, TICK_LIMIT)
                continue
            left = record.get(snapshot.key)
            if left and left.get("sending"):
                # GitHub may have taken the ACK though its answer was lost. After a push the ACK
                # may only be found, never posted.
                # Whatever came to block the head since the ACK was written also keeps it in.
                look = left["head"] != snapshot.head or dry or blocked(pipeline, snapshot, pr)
                if send(ctx, document, record, snapshot.key, look=look) and not look:
                    done.append((snapshot.key, record[snapshot.key]))
                if not look or (record.get(snapshot.key) or {}).get("sending"):
                    continue
            # Ticks are not periodic, so the day's count is read from the record.
            day = clock.parse(clock.now()) - dt.timedelta(days=1)
            if not dry and sent_since(record, day) >= value.per_day:
                limited(snapshot, DAY_LIMIT)
                continue
            found = entry = None
            with sweep.attempted("ACK skipped", snapshot.key):
                if found := ready(pipeline, pr, snapshot, record, budget=budget, waits=waits):
                    entry = composed(ctx, snapshot, found, dry=dry)
                    # The follow-up check may take minutes, and an ACK names one head: a push in
                    # that time is the next tick's.
                    if not dry and departed(ctx, snapshot):
                        waiting(waits, snapshot, [PUSHED])
                        entry = None
            if found is None or entry is None:
                continue
            previous = found.previous
            if entry["posted"]:
                if post(ctx, document, record, snapshot, found, entry):
                    done.append((snapshot.key, record[snapshot.key]))
                continue
            if previous and previous.get("posted"):
                # A dry entry never hides the ACK already on the pull request.
                entry.update(comment_id=previous["comment_id"], url=previous.get("url"))
            record[snapshot.key] = entry
            done.append((snapshot.key, entry))
            save(document, record)
        swept(pipeline, queue, began)
        if not dry:
            save(document, record)
        save(ctx.store.document(WAITS), waits)
    return done


def swept(pipeline: Pipeline, queue: Sequence[dict[str, Any]], began: str) -> None:
    """Reads the threads of at most `followup.sweep` pull requests the ACK did not read since
    `began`, with no note, so the bot resolves what was settled while the ACK waits on something
    else. The pull requests read longest ago go first; a head the review has not reached waits for
    it, and one where the bot never posted has no thread of its own."""
    ctx = pipeline.ctx
    follow = ctx.config.followup
    if not follow.sweep or follow.resolve is Running.OFF:
        return
    posted = {p["key"] for p in ctx.ledger.publications()}
    checked = followup.ledger(ctx.store)
    candidates = []
    for pr in queue:
        snapshot = Snapshot.from_pr(pr)
        entry = ctx.ledger.entry(snapshot.key)
        last = (checked.get(snapshot.key) or {}).get("checked") or {}
        folder = entry.get("run_dir")
        if (
            snapshot.key not in posted
            or identity.author(pr) in ctx.config.github.no_post_authors
            or (last.get("at") or "") >= began
            or entry.get("snapshot") != snapshot.as_dict()
            or not folder
            or not Path(folder).is_dir()
        ):
            continue
        run = Run(Path(folder), snapshot, entry.get("recipe", ""))
        candidates.append(((last.get("head") == snapshot.head, last.get("at") or ""), pr, run))
    budget = followup.Budget(analyses=follow.sweep)
    for _, pr, run in sorted(candidates, key=lambda c: c[0])[: follow.sweep]:
        with sweep.attempted("threads not read", run.snapshot.key):
            followup.check(pipeline, run, run.snapshot, pr, budget=budget, note=False)


def composed(ctx: Context, snapshot: Snapshot, found: Ready, *, dry: bool) -> dict[str, Any]:
    """Returns the ledger entry of the ACK found ready at this head, with the earlier one in its
    history. The entry is marked posted unless the run is dry."""
    previous = found.previous
    text = body(
        snapshot.head,
        found.commits,
        previous["head"] if previous and found.rebased else None,
        config=ctx.config,
        aside=set_aside(ctx, snapshot, found.run),
        awaiting=awaiting(ctx.store, snapshot),
        described=awaiting(ctx.store, snapshot, "described"),
        noted=noted(ctx, snapshot, found.run),
        undecided=open_rechecks(ctx, snapshot, found.run),
        unreachable=tally(ctx, snapshot, found.run, defer.kept),
        blobs=tally(ctx, snapshot, found.run, proofs.read_as_data),
        unrun=tally(ctx, snapshot, found.run, lambda root: not guard.load(root).runs) > 0,
        threads=followup.tally(ctx.store, snapshot.key),
        requested=standing(ctx, snapshot),
    )
    return {
        "head": snapshot.head,
        "patch_ids": found.patch_ids,
        "kind": KIND,
        "body": text,
        "at": clock.now(),
        "posted": not dry,
        "run": str(found.run.root),
        "history": (previous or {}).get("history", [])
        + ([{k: v for k, v in previous.items() if k != "history"}] if previous else []),
    }


def post(
    ctx: Context,
    document: Any,
    record: dict[str, Any],
    snapshot: Snapshot,
    found: Ready,
    entry: dict[str, Any],
) -> bool:
    """Puts the ACK in the outbox, as an edit of the earlier one after a rebase, and sends it.
    Returns True once GitHub took it."""
    previous = found.previous
    identity.verify(ctx.identity, ctx.github)
    gone = previous is not None and previous.get("gone")
    target = previous["comment_id"] if previous and found.rebased and not gone else None
    comments = f"/repos/{snapshot.repo}/issues/{snapshot.number}/comments"
    tag = once.marker("ack", f"{snapshot.key}@{snapshot.head}")
    sending = once.outbox(comments, {"body": f"{entry['body']}\n{tag}"}, comments, tag)
    if target:
        sending["edit"] = f"/repos/{snapshot.repo}/issues/comments/{target}"
    # The ACK is a new comment, not an edit of the note, so its author is notified.
    entry.update(posted=False, sending=sending | {"settles": not found.rebased})
    record[snapshot.key] = entry
    save(document, record)
    return send(ctx, document, record, snapshot.key, look=False)


def save(document: Any, record: Mapping[str, Any]) -> None:
    """Replaces the whole document with `record`, so a key missing from `record` is removed."""
    with document.mutate({}) as latest:
        latest.clear()
        latest.update(record)


def forget(store: Store, known: set[str]) -> None:
    """Forgets the ACKs of pull requests the ledger forgot once the latest ACK is older than a
    day, so it no longer counts toward `per_day`. Forgets the heads and requests seen on those
    pull requests too."""
    since = clock.parse(clock.now()) - dt.timedelta(days=1)
    with store.document(DOCUMENT).mutate({}) as record:
        for key in [
            k for k, ack in record.items() if k not in known and clock.parse(ack["at"]) < since
        ]:
            del record[key]
    for name in (SEEN, REQUESTS):
        with store.document(name).mutate({}) as seen:
            for key in [k for k in seen if k.split("@")[0] not in known]:
                del seen[key]


def summary(store: Store) -> dict[str, int]:
    """Returns the ACK counts for the tick's totals: posted, recorded but not on the pull request,
    and posted as an edit of a comment a rebase made stale."""
    record = ledger(store)
    posted = [a for a in record.values() if a.get("posted")]
    return {
        "posted": len(posted),
        "recorded_only": len(record) - len(posted),
        "rebase_edits": sum(1 for a in posted if a.get("edited")),
    }


def _line(key: str, entry: Mapping[str, Any]) -> str:
    return f"{entry['kind']} {'posted' if entry['posted'] else 'recorded'}: {at(key, entry)}"


def _answered(key: str, entry: Mapping[str, Any]) -> str:
    return f"review request answered: {at(key, entry)}"


SERVICE = Service("ACKs", Phase.BEFORE, lambda pipeline, queue: run(pipeline, queue), _line)
ANSWERING = Service(
    "review requests", Phase.AFTER, lambda pipeline, queue: answer(pipeline, queue), _answered
)

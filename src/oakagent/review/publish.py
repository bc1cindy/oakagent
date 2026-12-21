"""One review posted to GitHub: deduplicated, capped per tick, and only as the configured bot."""

import dataclasses
import enum
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from oakagent import findings, signature
from oakagent.basis import clock, disk, errors, github, identity, log, once, repository, text
from oakagent.basis.markdown import inert, inline
from oakagent.basis.privacy import Visibility
from oakagent.config import Config, Mode
from oakagent.findings import Finding, Review
from oakagent.ledger import Ledger, Post, Status
from oakagent.memory import privacy
from oakagent.memory.privacy import Private
from oakagent.review import (
    citations,
    coverage,
    questions,
    reconcile,
    repro,
    said,
    verify,
)
from oakagent.review.context import Context, visibility
from oakagent.review.gate import Cause
from oakagent.review.run import Run, settled
from oakagent.snapshot import Record, Snapshot

# These statuses mean the review was deleted, so retrying would never succeed. A 403 may be a
# rate limit, so it is retried.
GONE = (404, 410)
SHA = re.compile(r"\b[0-9a-f]{40}\b")
# The reasons a finding that passed every gate was not posted. Only `ALREADY_SAID` means the bot
# said it.
ALREADY_SAID = "already posted or anchor covered"
SAID_SINCE = "a person said it after the review read the comments"
NO_POSTS = "the author is in github.no_post_authors"
UNSENDABLE = "not sent to GitHub, since it holds "


class Outcome(enum.Enum):
    """How a pull request's review ended this tick. `DEFERRED` means the pull request moved on or
    the result went stale, and `COVERED` means no finding was left to post: each was already said,
    or held back for a reason its drop records."""

    SKIPPED = "skipped"
    CLEAN = "clean"
    PENDING = "pending"
    PUBLISHED = "published"
    COVERED = "covered"
    FAILED = "failed"
    DEFERRED = "deferred"


@dataclasses.dataclass(frozen=True)
class Publication:
    """The outcome of a publication, with the GitHub review ID and marker of a post that landed."""

    status: Outcome
    review_id: int | None
    marker: str


class Attempt(TypedDict):
    """`publication-attempt.json`: a post about to be sent, settled by its marker."""

    snapshot: Record
    recipe: str
    marker: str
    comments: list[Finding]
    deferred: list[str]
    payload: dict[str, Any]
    at: str
    note: NotRequired[dict[str, Any]]
    unposted: NotRequired[str]
    misses: NotRequired[list[str]]


@dataclasses.dataclass
class Budget:
    """The posts and findings one tick has spent. Concurrent reviews share it under the publication
    lock."""

    posts: int = 0
    findings: int = 0
    attempts: set[str] = dataclasses.field(default_factory=set)

    def spend(self, marker: str, count: int) -> None:
        """Counts the post with `marker` once, however often it is retried or recovered."""
        if marker not in self.attempts:
            self.posts += 1
            self.findings += count
            self.attempts.add(marker)


def marker(digest: str) -> str:
    """Returns the hidden comment that identifies a post in its review body, so a post whose answer
    was lost can be found again."""
    return f"<!-- oakagent:review {digest} -->"


def fingerprint(key: str, candidate: Mapping[str, Any]) -> str:
    """Returns a digest of a finding's pull request, scope, path and normalized claim. A later run's
    finding with the same fingerprint is not posted again."""
    return text.digest(
        [
            key,
            candidate.get("scope", "inline"),
            candidate.get("path"),
            text.norm(candidate["evidence"]["claim"]),
        ]
    )


def weight(weights: Mapping[str, Any], repo: str, category: str | None) -> float:
    """Returns the approved weight of a category in `repo`. A missing or malformed weight counts as
    the default, then as 1."""
    value = weights.get("weights", {}).get(repo, {}).get(category, weights.get("default", 1))
    value = value.get("w", 1) if isinstance(value, dict) else value
    return value if type(value) in (int, float) else 1


def order(candidates: list[Finding], weights: Mapping[str, Any], repo: str) -> None:
    """Sorts `candidates` in the order a small cap keeps them: a finding on the pull request's
    history, then approved weight, then agreement between samples."""
    candidates.sort(
        key=lambda c: (
            c.get("scope") != "pr",
            -weight(weights, repo, c.get("category")),
            -len(c.get("samples", [])),
        )
    )


def may_ask(ctx: Context, comment: Mapping[str, Any], asking: dict[str, int]) -> bool:
    """Returns whether each person the question names has allowance left, counting this batch.
    When every one has, the question counts against each of them in `asking`."""
    names = questions.addressed(comment["body"])
    persons = {questions.person(name, ctx.config): name for name in names}
    if not names or any(
        questions.remaining(ctx, name) <= asking.get(p, 0) for p, name in persons.items()
    ):
        return False
    for p in persons:
        asking[p] = asking.get(p, 0) + 1
    return True


def private(ctx: Context) -> Private | None:
    """Returns the guard over the private corpora, which may inform a review but never appear in
    it."""
    manifest = ctx.references.manifest() if ctx.references else {}
    return privacy.guard(manifest, ctx.store.root / "references")


def private_of(ctx: Context, run: Run, given: Private | None) -> Private | None:
    """Returns the guard over the private corpora the run pinned. A repository may bring corpora
    of its own, pinned beside the operator's for that run alone: `given`, the guard over the
    operator's, does not know them, and a finding could quote one. Without such a corpus it is
    `given`."""
    pinned = disk.read(run.root / "reference-manifest.json", None)
    known = ctx.references.manifest() if ctx.references else {}
    if not isinstance(pinned, dict) or set(pinned) <= set(known):
        return given
    return privacy.guard(pinned, ctx.store.root / "references") or given


def said_by_us(ctx: Context, item: Mapping[str, Any]) -> bool:
    """Returns whether the bot wrote `item`, under its login or one of `identity.previous_logins`,
    so a finding an earlier account of the home said is not said again."""
    return identity.is_self(item, ctx.identity) or (
        identity.author(item) in ctx.config.identity.previous_logins
    )


def related_inline(ctx: Context, run: Run) -> list[dict[str, Any]]:
    """Returns the bot's inline comments on the pull requests this one is stacked on or shares
    commits with, read again now. A comment there on the same commit counts as said here."""
    below = [s["number"] for s in disk.read(run.root / "stack.json", [])]
    shared = disk.read(run.root / "sharing.json", [])
    repo = run.snapshot.repo
    return [
        x
        for n in dict.fromkeys([*below, *shared])
        for x in ctx.github.pages(f"/repos/{repo}/pulls/{n}/comments")
        if said_by_us(ctx, x) and not x.get("in_reply_to_id")
    ]


def unposted(
    ctx: Context,
    run: Run,
    final: Review,
    reviews: Sequence[Mapping[str, Any]],
    prior: Sequence[Post],
    secret: Private | None,
) -> tuple[list[Finding], list[dict[str, Any]]]:
    """Returns the findings the bot has not said yet, at that anchor or earlier, that leak nothing
    private and that the client would send, and a drop for each of the rest. One it would refuse
    must not take the others' review down with it."""
    snapshot = run.snapshot
    repo, number = snapshot.repo, snapshot.number
    hashes = {fingerprint(p["key"], c) for p in prior for c in p.get("comments", [])}
    own = {p["review_id"] for p in prior if p["run_dir"] == str(run.root)}
    inline = ctx.github.pages(f"/repos/{repo}/pulls/{number}/comments")
    conversation = ctx.github.pages(f"/repos/{repo}/issues/{number}/comments")
    # Every earlier comment counts, including ones from before this state and outdated anchors.
    earlier_inline = [
        x for x in inline if said_by_us(ctx, x) and x.get("pull_request_review_id") not in own
    ]
    earlier_inline += related_inline(ctx, run)
    earlier_pr = [
        x.get("body") or ""
        for x in [*reviews, *conversation]
        if said_by_us(ctx, x) and x.get("id") not in own
    ]
    survivors: list[Finding] = []
    drops: list[dict[str, Any]] = []
    asking: dict[str, int] = {}
    token = ctx.identity.token() or ""
    tests = shown_tests(ctx.config, run, final["post"]) if secret else {}
    for c in final["post"]:
        duplicate = fingerprint(snapshot.key, c) in hashes
        if c.get("scope") != "pr":
            # Whether someone else raised the point is the curator's call, made with a quote.
            duplicate |= any(
                x.get("path") == findings.anchor(c)["path"]
                and text.similar(repro.without(x.get("body")), c["body"])
                for x in earlier_inline
            )
        else:
            commits = {sha[:7] for sha in SHA.findall(c["evidence"]["claim"])}
            # A history notice repeats an earlier one only if that one named all its commits.
            duplicate |= any(
                text.similar(body, c["body"]) or bool(commits and all(s in body for s in commits))
                for body in earlier_pr
            )
        if duplicate:
            reason = ALREADY_SAID
        elif secret and secret.leaks(rendered(c) + tests.get(c["id"], "")):
            reason = "reproduces private corpus text"
        elif held := github.refused(compose(ctx.config, run, [c], secret=secret), token):
            reason = UNSENDABLE + held
        elif c.get("category") == "question" and not questions.addressed(c["body"]):
            # A stage that reworded the question lost whom it asks; nobody's allowance is involved.
            reason = "question names nobody to ask"
        elif c.get("category") == "question" and not may_ask(ctx, c, asking):
            reason = "weekly question allowance spent"
        else:
            survivors.append(questions.unmentioned(c) if c.get("category") == "question" else c)
            continue
        drops.append({"id": c["id"], "finding": c["body"], "reason": reason})
    return survivors, drops


def given(ledger: Ledger, snapshot: Snapshot) -> int:
    """Returns the number of findings already published on this pull request, at any head."""
    return sum(len(p["comments"]) for p in ledger.publications() if p["key"] == snapshot.key)


def capped(
    survivors: list[Finding], given: int, cap: int | None
) -> tuple[list[Finding], list[Finding]]:
    """Returns the findings within the pull request's lifetime cap, and those over it."""
    if cap is None:
        return survivors, []
    room = max(0, cap - given)
    return survivors[:room], survivors[room:]


def _outdated(ctx: Context, run: Run, recipe: str) -> None:
    ctx.ledger.finish(run.snapshot, recipe, run.root, Status.OUTDATED, mode=Mode.LIVE)


def _current(ctx: Context, snapshot: Snapshot) -> bool:
    latest = ctx.github.get(f"/repos/{snapshot.repo}/pulls/{snapshot.number}")
    return latest.get("state") == "open" and Snapshot.from_pr(latest) == snapshot


def unchanged(ctx: Context, run: Run, recipe: str) -> bool:
    """Returns whether the stack and the pull request are as every guard read them, so an old
    result is posted only at its own head. A changed one marks the run outdated."""
    stack = [Snapshot(**s) for s in disk.read(run.root / "stack.json", [])]
    if all(_current(ctx, s) for s in stack) and _current(ctx, run.snapshot):
        return True
    _outdated(ctx, run, recipe)
    return False


def provenance(run: Run, review: Mapping[str, Any], attempt: Attempt) -> None:
    """Writes the record of a landed post: the attempt, the review ID, and the context, verification
    and crosscheck records it rests on. Its presence settles the attempt."""
    root = run.root
    provenance = {
        **attempt,
        "review_id": review["id"],
        "context": disk.read(root / "context-manifest.json", []),
        "verify": disk.read(verify.recorded(root), {}),
        "crosscheck": disk.read(root / "crosscheck.json", {}),
    }
    disk.write(root / "publications" / f"{review['id']}.json", provenance)
    disk.write(root / "provenance.json", provenance)


def record(ctx: Context, run: Run, review: Mapping[str, Any], attempt: Attempt) -> None:
    """Records a landed post in the ledger, then its provenance. The ledger status stays pending
    while findings were deferred."""
    status = Status.PENDING if attempt.get("deferred") else Status.PUBLISHED
    said = attempt.get("note")
    ctx.ledger.published(
        run.snapshot,
        review["id"],
        attempt["marker"],
        attempt["comments"],
        status=status,
        note={**said, "review_id": review["id"], "marker": attempt["marker"]} if said else None,
    )
    # The provenance is written last, since a provenance naming the attempt's marker settles the
    # attempt.
    provenance(run, review, attempt)


def unseen(path: Path, attempt: Attempt) -> bool:
    """Records that GitHub's reviews lack the attempt's marker, and returns whether that settles
    it as not posted, by `once.never_made`."""
    misses = attempt.get("misses", [])
    if once.never_made(attempt.get("at"), misses):
        return True
    disk.write(path, attempt | {"misses": [*misses, clock.now()]})
    return False


def recover(
    ctx: Context,
    run: Run,
    reviews: Sequence[Mapping[str, Any]],
    prior: Sequence[Post],
    budget: Budget,
) -> Publication | None:
    """Settles the last attempt to post this run before posting again. A post whose answer was
    lost is found by its marker and recorded once; one not found yet holds the result back,
    pending, until `unseen` settles it as not posted. None lets the post go ahead."""
    path = run.root / "publication-attempt.json"
    attempt = disk.read(path, {})
    tag = attempt.get("marker")
    if not tag or any(p["marker"] == tag for p in prior):
        return None
    if found := mine(ctx, reviews, tag):
        record(ctx, run, found, attempt)
        budget.spend(tag, len(attempt["comments"]))
        return Publication(Outcome.PUBLISHED, found["id"], tag)
    if attempt.get("unposted") or unseen(path, attempt):
        return None
    ctx.ledger.unknown(run.snapshot)
    log.info(f"publication not found yet; asked again later: {run.snapshot.key}")
    return Publication(Outcome.PENDING, None, "")


def mine(ctx: Context, reviews: Sequence[Mapping[str, Any]], tag: str) -> Mapping[str, Any] | None:
    """Returns the bot's review carrying `tag`, or None."""
    return next(
        (r for r in reviews if tag in (r.get("body") or "") and identity.is_self(r, ctx.identity)),
        None,
    )


def orphans(ctx: Context) -> None:
    """Settles every publication attempt the ledger has no post for, from the reviews GitHub holds.
    An attempt that landed is recorded though its pull request moved on since, and one `unseen`
    settles as not posted is marked so its run may go. The attempt of a result still pending at
    its head is left to its retry."""
    known = {p["marker"] for p in ctx.ledger.publications()}
    with ctx.store.lock("publication", timeout=10):
        for path in sorted(ctx.home.glob("runs/*/*/publication-attempt.json")):
            attempt = disk.read(path, {})
            tag = attempt.get("marker")
            if not tag or tag in known or settled(path.parent, attempt):
                continue
            snapshot = Snapshot(**attempt["snapshot"])
            run = Run(path.parent, snapshot, attempt["recipe"])
            entry = ctx.ledger.entry(snapshot.key)
            waiting = (
                entry.get("status") == Status.PENDING.value
                and entry.get("snapshot") == attempt["snapshot"]
                and entry.get("run_dir") == str(run.root)
            )
            try:
                reviews = ctx.github.pages(
                    f"/repos/{snapshot.repo}/pulls/{snapshot.number}/reviews"
                )
            except github.APIError as error:
                log.info(f"publication not reconciled: {snapshot.key}: {error}")
                continue
            found = mine(ctx, reviews, tag)
            if found and waiting:
                record(ctx, run, found, attempt)
            elif found:
                ctx.ledger.landed(
                    snapshot, found["id"], tag, attempt["comments"], run.root, at=attempt.get("at")
                )
                provenance(run, found, attempt)
            elif not waiting and unseen(path, attempt):
                disk.write(path, attempt | {"unposted": clock.now()})


def rendered(c: Mapping[str, Any]) -> str:
    """Returns the finding as posted. The markup is made inert, so a steered session's words notify
    no one and link nowhere."""
    return (f"**{inline(c['title'])}**\n\n" if c.get("title") else "") + inert(c["body"])


def shown_tests(config: Config, run: Run, findings: list[Finding]) -> dict[str, str]:
    """Returns the test block shown under each finding, by ID. A checked test still decides whether
    its finding stands; showing it is a separate switch."""
    if not config.review.show_failing_tests:
        return {}
    return repro.blocks(findings, disk.read(run.root / "candidates.json", {}).get("post", []))


def shown_citations(
    config: Config, run: Run, findings: list[Finding], secret: Private | None
) -> dict[str, str]:
    """Returns the citations shown under each finding, by ID, leaving out any that carries private
    corpus text. Showing them is a switch like `shown_tests`."""
    if not config.review.show_citations:
        return {}
    candidates = disk.read(run.root / "candidates.json", {}).get("post", [])
    leaks = secret.leaks if secret else (lambda words: False)
    web = github.web(config.github.api)
    return citations.blocks(findings, candidates, leaks, run.snapshot.repo, web)


def compose(
    config: Config,
    run: Run,
    survivors: list[Finding],
    note: str = "",
    secret: Private | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Returns the review body for the pull-request-level findings, closed by the coverage note,
    and the inline comments as posted, each with the citations it rests on, then its failing
    test."""
    sign = "\n\n" + signature.footer(run.snapshot.head[:7], config=config)
    level = [c for c in survivors if c.get("scope") == "pr"]
    paragraphs = [*map(rendered, level), f"<sub>{note}</sub>" if note else ""]
    body = "\n\n".join(filter(None, paragraphs)) + (sign if level else "")
    tests = shown_tests(config, run, survivors)
    cited = shown_citations(config, run, survivors, secret)
    comments = [
        findings.anchor(c)
        | {"body": rendered(c) + cited.get(c["id"], "") + tests.get(c["id"], "") + sign}
        for c in survivors
        if c.get("scope") != "pr"
    ]
    return body, comments


def post(
    ctx: Context,
    run: Run,
    recipe: str,
    survivors: list[Finding],
    deferred: list[str],
    budget: Budget,
    secret: Private | None = None,
) -> Publication:
    """Posts the review of `survivors` and records it. The attempt is written and the budget spent
    before the request, so a post whose answer is lost is found by its marker on the next tick and
    never sent twice."""
    snapshot = run.snapshot
    run_id = disk.read(run.root / "manifest.json")["run_id"]
    tag = marker(text.digest([run_id, [c["id"] for c in survivors]]))
    said = coverage.note(ctx, run)
    covered = coverage.sentence(said, full=said["full"]) if said else ""
    # Why the bot ran none of the code is about the bot, never posted; the dashboard shows it.
    note = covered
    body, comments = compose(ctx.config, run, survivors, note, secret)
    payload = {
        "commit_id": snapshot.head,
        "event": "COMMENT",
        "body": body + "\n" + tag,
        "comments": comments,
    }
    attempt: Attempt = {
        "snapshot": snapshot.as_dict(),
        "recipe": recipe,
        "marker": tag,
        "comments": survivors,
        "deferred": deferred,
        "payload": payload,
        "at": clock.now(),
    }
    if said:
        attempt["note"] = said
    disk.write(run.root / "publication-attempt.json", attempt)
    # A timeout leaves this marker pending, reconciled on the next tick.
    budget.spend(tag, len(survivors))
    try:
        review = ctx.github.post(f"/repos/{snapshot.repo}/pulls/{snapshot.number}/reviews", payload)
    except github.APIError as error:
        if error.delivery is github.Delivery.REJECTED:
            # A definite rejection will not succeed on retry; back off and review again later.
            ctx.ledger.failed(snapshot, str(error), recipe=recipe, run_dir=run.root)
        elif error.delivery is github.Delivery.UNKNOWN:
            # GitHub may have taken it: wait, then look for the post before sending it again.
            ctx.ledger.unknown(snapshot)
        raise
    if not isinstance(review, dict) or not isinstance(review.get("id"), int):
        raise errors.Error("publication response has no review ID; reconcile next tick")
    record(ctx, run, review, attempt)
    log.info(f"published {len(survivors)} finding(s) on {snapshot.key}")
    return Publication(Outcome.PUBLISHED, review["id"], tag)


def amend(ctx: Context, snapshot: Snapshot) -> None:
    """Updates the note on a cut head: it says the pull request was read in full once its head is
    covered, and stops saying so once files are owed again."""
    if ctx.mode is Mode.DRY or not ctx.config.review.coverage:
        return
    record = ctx.ledger.entry(snapshot.key).get("coverage") or {}
    note = record.get("note")
    full = coverage.complete(record)
    if record.get("head") != snapshot.head or not note or note["full"] == full:
        return
    path = f"/repos/{snapshot.repo}/pulls/{snapshot.number}/reviews/{note['review_id']}"
    said, says = coverage.sentence(note, full=not full), coverage.sentence(note, full=full)
    try:
        review = ctx.github.get(path)
        body = review.get("body") or ""
        if identity.is_self(review, ctx.identity) and note["marker"] in body and said in body:
            ctx.github.request(path, "PUT", {"body": body.replace(said, says)})
    except github.APIError as error:
        if error.status not in GONE:
            raise
        log.info(f"coverage note left as it is on {snapshot.key}: {error}")
    ctx.ledger.cover(snapshot, {"note": {**note, "full": full}})


def send(
    ctx: Context,
    run: Run,
    final: Review,
    *,
    budget: Budget,
    secret: Private | None = None,
) -> Publication:
    """Posts the findings the pull request has not been told yet, within the tick's caps."""
    snapshot, recipe = run.snapshot, run.recipe
    try:
        identity.verify(ctx.identity, ctx.github)
    except github.APIError:
        raise
    except errors.Error as error:
        ctx.ledger.failed(snapshot, str(error), recipe=recipe, run_dir=run.root)
        log.info(f"publication refused on {snapshot.key}: {error}")
        return Publication(Outcome.FAILED, None, "")
    weighed: Weighed | None = None
    # Weighing newer comments is a model call, so it runs with the publication lock released,
    # and the publication is read again under the lock to use it.
    for _ in range(2):
        with ctx.store.lock("publication", timeout=10):
            sent = _send(ctx, run, final, budget, secret, weighed)
        if not isinstance(sent, Weigh):
            return sent
        try:
            covers = said.covered(ctx, sent.survivors, sent.spoken, holds=sent.holds)
        except errors.Error as error:
            # Posting beside a person who just said the same is worse than posting later.
            log.info(f"publication deferred, newer comments not weighed: {snapshot.key}: {error}")
            return Publication(Outcome.PENDING, None, "")
        weighed = Weighed(sent.seen, covers)
    log.info(f"publication deferred, comments changed while weighed: {snapshot.key}")
    return Publication(Outcome.PENDING, None, "")


@dataclasses.dataclass(frozen=True)
class Weigh:
    """A publication that waits on weighing `spoken`, the comments made since the run read them,
    against `survivors`. `seen` names both by ID."""

    seen: tuple[frozenset[str], frozenset[Any]]
    survivors: list[Finding]
    spoken: dict[str, list[dict[str, Any]]]
    holds: Visibility


@dataclasses.dataclass(frozen=True)
class Weighed:
    """The findings of `seen` that a comment of `seen` already said, by finding ID."""

    seen: tuple[frozenset[str], frozenset[Any]]
    covers: dict[str, dict[str, Any]]


def _send(
    ctx: Context,
    run: Run,
    final: Review,
    budget: Budget,
    secret: Private | None,
    weighed: Weighed | None,
) -> "Publication | Weigh":
    """Does the part of `send` the publication lock covers. It returns a `Weigh` when comments
    made since the run need weighing and `weighed` does not weigh these ones."""
    snapshot, recipe = run.snapshot, run.recipe
    tick = ctx.config.tick
    if budget.posts >= tick.max_posts:
        log.info(f"publication deferred by tick cap: {snapshot.key}")
        return Publication(Outcome.PENDING, None, "")
    remaining = min(
        ctx.config.review.max_findings_per_review, max(0, tick.max_findings - budget.findings)
    )
    if not remaining:
        log.info(f"publication deferred by finding cap: {snapshot.key}")
        return Publication(Outcome.PENDING, None, "")
    prior = ctx.ledger.publications()
    reviews = ctx.github.pages(f"/repos/{snapshot.repo}/pulls/{snapshot.number}/reviews")
    # A post that landed is recorded even when the pull request moved on since.
    found = recover(ctx, run, reviews, prior, budget)
    if found:
        return found
    current = ctx.github.get(f"/repos/{snapshot.repo}/pulls/{snapshot.number}")
    if current.get("state") != "open" or Snapshot.from_pr(current) != snapshot:
        _outdated(ctx, run, recipe)
        return Publication(Outcome.DEFERRED, None, "")
    if identity.author(current) in ctx.config.github.no_post_authors:
        # The head is reviewed and nothing of it is ever posted: left pending, every tick
        # would come back to post it.
        drops = [{"id": c["id"], "finding": c["body"], "reason": NO_POSTS} for c in final["post"]]
        ctx.ledger.finish(snapshot, recipe, run.root, Status.COVERED, mode=Mode.LIVE)
        disk.write(run.root / "publication.json", {"status": "covered", "suppressed": drops})
        return Publication(Outcome.COVERED, None, "")
    if ctx.ledger.reviewed(snapshot, recipe):
        return Publication(Outcome.SKIPPED, None, "")
    survivors, drops = unposted(ctx, run, final, reviews, prior, secret)
    if survivors and (spoken := said.later(ctx, run)):
        seen = (
            frozenset(c["id"] for c in survivors),
            frozenset(c.get("id") for items in spoken.values() for c in items),
        )
        if weighed is None or weighed.seen != seen:
            return Weigh(seen, survivors, spoken, visibility(current))
        covers = weighed.covers
        drops += [
            {
                "id": c["id"],
                "finding": c["body"],
                "reason": SAID_SINCE,
                "covered_by": covers[c["id"]],
            }
            for c in survivors
            if c["id"] in covers
        ]
        survivors = [c for c in survivors if c["id"] not in covers]
    if not survivors:
        ctx.ledger.finish(snapshot, recipe, run.root, Status.COVERED, mode=Mode.LIVE)
        disk.write(run.root / "publication.json", {"status": "covered", "suppressed": drops})
        return Publication(Outcome.COVERED, None, "")
    order(survivors, reconcile.weights(ctx), snapshot.repo)
    if not unchanged(ctx, run, recipe):
        return Publication(Outcome.DEFERRED, None, "")
    review = ctx.config.review
    cap = review.coverage_max_findings_per_pr if review.coverage else review.max_findings_per_pr
    survivors, over = capped(survivors, given(ctx.ledger, snapshot), cap)
    drops += [
        {
            "id": c["id"],
            "finding": c["body"],
            "reason": "pull request finding cap reached",
            "cause": Cause.OVER_BUDGET.value,
        }
        for c in over
    ]
    if drops:
        status = "covered" if not survivors else "capped" if over else "partial"
        disk.write(run.root / "publication.json", {"status": status, "suppressed": drops})
    if not survivors:
        ctx.ledger.finish(snapshot, recipe, run.root, Status.COVERED, mode=Mode.LIVE)
        return Publication(Outcome.COVERED, None, "")
    return post(
        ctx,
        run,
        recipe,
        survivors[:remaining],
        [c["id"] for c in survivors[remaining:]],
        budget,
        secret,
    )


def release(
    ctx: Context,
    run: Run,
    final: Review,
    *,
    recipe: str,
    budget: Budget,
    secret: Private | None = None,
) -> Outcome:
    """Sends the pipeline's validated result, read under the current recipe, unless the mode is
    dry."""
    if ctx.references:
        ctx.references.assert_intact()
    manifest = disk.read(run.root / "manifest.json")
    if manifest.get("publishable") is False or manifest.get("kind") == "experiment":
        raise errors.Error("experimental reviews cannot be published")
    snapshot, made = Snapshot(**manifest["snapshot"]), manifest["recipe"]
    target = Run(run.root, snapshot, made)
    if made != recipe:
        _outdated(ctx, target, made)
        return Outcome.DEFERRED
    if manifest.get("final_digest") != text.digest(final):
        raise errors.Error(f"final review of {run.root} is not the validated pipeline output")
    if not final["post"]:
        return Outcome.CLEAN
    findings.validate(dict(final), run.root, snapshot=snapshot)
    repository.validate_anchors(dict(final), repository.read_patch(run.root / "diff.patch"))
    if ctx.mode is Mode.DRY:
        return Outcome.PENDING
    return send(ctx, target, final, budget=budget, secret=secret).status

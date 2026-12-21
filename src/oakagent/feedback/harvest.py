"""GitHub's view of each posted comment, refreshed with every earlier revision, and the outcome
its signals give."""

import contextlib
import dataclasses
import datetime as dt
import functools
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, cast

from oakagent.basis import clock, errors, identity, log, text
from oakagent.basis.privacy import Visibility
from oakagent.basis.store import Store
from oakagent.checks import typos
from oakagent.config import Config
from oakagent.feedback import acceptance, interpretations
from oakagent.feedback.labels import (
    DERIVED,
    LABELS,
    REFRESHED,
    Authorship,
    Commented,
    Commit,
    Content,
    DecidedBy,
    Discussion,
    Label,
    Outcome,
    Pushed,
    Revised,
    Settled,
    SettledBy,
    Source,
    Standing,
    Thread,
    contents,
    line_of,
    still_in,
    waiting,
)
from oakagent.review import context, gate, questions
from oakagent.review.context import Context

SEEN = "eval/harvest-seen"
MARKS = "eval/harvest-marks"
STATUS = "eval/harvest-status"
STALE_DAYS = 14
CHECK_EVERY = dt.timedelta(days=7)
# A commit shows an agent's hand through a bot account or a trailer that names one.
AGENT = re.compile(
    r"^(co-authored-by|generated[- ]by|assisted-by):.*"
    r"\b(claude|codex|copilot|cursor|devin|aider|gemini|opencode|glm|gpt)\b"
    r"|generated with \[?(claude|codex|copilot|cursor|aider|opencode)",
    re.I | re.M,
)
REFUSALS: Mapping[str, gate.Grounds] = {
    "intended": gate.Grounds.INTENDED,
    "by design": gate.Grounds.INTENDED,
    "out of scope": gate.Grounds.DEFERRED,
    "not needed": gate.Grounds.UNREACHED,
    "doesn't matter": gate.Grounds.COSMETIC,
    "fine for now": gate.Grounds.DEFERRED,
}
# "Intended to fix this" agrees, so a phrase that goes on with "to" is left to a reader.
_REFUSAL = re.compile(
    r"(" + "|".join(re.escape(p) for p in REFUSALS) + r")\b(?!\s+to\b)",
)


def authorship(commit: Mapping[str, Any]) -> Authorship:
    """Returns who wrote a commit and whether it shows an agent's hand, which tells an author's
    change from one an agent made to satisfy the reviewer."""
    author = commit.get("author") or {}
    message = (commit.get("commit") or {}).get("message") or ""
    return {
        "login": author.get("login"),
        "bot": author.get("type") == "Bot" or str(author.get("login", "")).endswith("[bot]"),
        "agent_marked": bool(AGENT.search(message)),
    }


def source(comment: Mapping[str, Any]) -> Source:
    """Returns the fields a label keeps of a GitHub comment, reply or review."""
    return {
        "id": comment["id"],
        "url": comment.get("html_url"),
        "user": identity.author(comment),
        "body": comment.get("body", ""),
        "created_at": comment.get("created_at"),
        "updated_at": comment.get("updated_at"),
        "reply_to": comment.get("in_reply_to_id"),
        "path": comment.get("path"),
        "line": comment.get("line"),
    }


def _lost(previous: Mapping[str, Any], value: Mapping[str, Any]) -> dict[str, Any]:
    """Returns the parts of `previous` that `value` drops: each changed field's old value, and of a
    list only the items edited or removed, so a growing thread is not copied whole on every
    change."""
    lost: dict[str, Any] = {}
    for key, was in previous.items():
        now = value.get(key)
        if was == now:
            continue
        if isinstance(was, list) and isinstance(now, list):
            kept = {text.digest(x) for x in now}
            if gone := [x for x in was if text.digest(x) not in kept]:
                lost[key] = gone
        else:
            lost[key] = was
    return lost


def refresh_entry[R: Revised](old: Mapping[str, Any], value: R, timestamp: str) -> R:
    """Returns the current source with the parts each earlier revision held that a later one
    dropped, so the private record keeps edits and deletions."""
    previous = {k: v for k, v in old.items() if k not in DERIVED}
    changed = previous != value
    result = value.copy()
    result["updated_at"] = timestamp if changed else old.get("updated_at", timestamp)
    result["captured_at"] = timestamp
    result["source_hash"] = digest = text.digest(value)
    history = list(old.get("history", []))
    if changed and old.get("source_hash") and (lost := _lost(previous, value)):
        history.append(
            lost | {"updated_at": old.get("updated_at"), "source_hash": old["source_hash"]}
        )
    if history:
        result["history"] = history
    if old.get("source_hash") and old["source_hash"] != digest:
        result["edited"] = True
    return result


def _created(entry: Discussion) -> dt.datetime | None:
    comment = entry.get("comment")
    created = comment.get("created_at") if isinstance(comment, Mapping) else None
    if not isinstance(created, str):
        return None
    try:
        return clock.parse(created)
    except ValueError:
        return None


def refusal(entry: Discussion, *, bot: str) -> gate.Grounds | None:
    """Returns the grounds of the first human reply, in time order, that opens with a fixed
    refusal."""
    human = [r for r in entry["replies"] if r.get("user") != bot]
    for reply in sorted(human, key=lambda r: (not r.get("created_at"), r.get("created_at") or "")):
        body = (reply.get("body") or "").lower().replace("\u2019", "'")
        found = _REFUSAL.match(re.sub(r"^[^\w]+", "", body))
        if found:
            return REFUSALS[found.group(1)]
    return None


def derive_outcome(
    entry: Discussion,
    commits: Sequence[Pushed],
    current: dt.datetime,
    *,
    bot: str,
) -> Outcome:
    """Returns the outcome GitHub shows for an inline comment before any reading. A reply refusing
    the comment is `pushback`. A resolution by its author or a maintainer, with no reply, is
    `resolved`. A comment with no reply, no resolution and no later commit to its file is `stale`
    after `STALE_DAYS`."""
    if refusal(entry, bot=bot):
        return Outcome.PUSHBACK
    if entry.get("resolved_by_heard") and not entry["replies"]:
        return Outcome.RESOLVED
    touched = any(entry["path"] in c["files"] for c in commits)
    created = _created(entry)
    if created is None:
        return Outcome.NO_SIGNAL
    if (
        not entry["replies"]
        and not entry["thread_resolved"]
        and not touched
        and (current - created).days >= STALE_DAYS
    ):
        return Outcome.STALE
    return Outcome.NO_SIGNAL


def settle(
    entry: Discussion,
    raw: Mapping[str, Any],
    pr: Mapping[str, Any],
    content: Content,
    *,
    bot: str,
) -> Settled:
    """Reads a comment's outcome from GitHub alone: the commented line changed, someone agreed or
    objected, or it stayed as it was. A reply that `refusal` reads settles it as `pushback`. On an
    open pull request the outcome can still change; once the pull request merges it is final.
    Where the signals leave the outcome open, the comment is marked for a reading rather than
    guessed."""
    merged, final = bool(pr.get("merged_at")), pr.get("state") == "closed"

    def result(reading: interpretations.Reading, signals: interpretations.Signals) -> Settled:
        return {
            "outcome": reading.outcome,
            "merged": merged,
            "final": final,
            "at": pr.get("merged_at") or pr.get("closed_at"),
            "head": pr["head"]["sha"],
            "how": reading.reason,
            "needs_reading": reading.needs_reading,
            "signals": signals,
            "interpretation": interpretations.DEFAULT,
            "outcome_source": SettledBy.SIGNALS,
        }

    spoken = [r for r in entry["replies"] if r.get("user") != bot]
    words = Counter(questions.plain(r.get("body")) for r in spoken)
    signals: interpretations.Signals = {
        "line_changed": None,
        "thread_resolved": bool(entry["thread_resolved"]),
        "resolved_by_heard": bool(entry.get("resolved_by_heard")),
        "objected": bool(words["reject"] or entry["down"] > entry["up"]),
        "agreed": bool(words["approve"] or entry["up"] > entry["down"]),
        "replied": bool(spoken),
        "file_changed_after": raw.get("position") is None
        or any(entry["path"] in c.get("files", ()) for c in entry["commits_after"]),
        "merged": merged,
        "final": final,
    }
    if final and not merged:
        return result(interpretations.read(signals), signals)
    # The commented line as it was where the comment was made; GitHub cuts its excerpt short.
    path = entry["path"]
    then = (
        content(path, raw["original_commit_id"]) if path and raw.get("original_commit_id") else None
    )
    said = line_of(then, raw.get("original_line") or 0)
    if said and path:
        signals["line_changed"] = not still_in(said, content(path, pr["head"]["sha"]))
    if refusal(entry, bot=bot):
        # Neither reader reads a comment refused in fixed words, so the refusal settles it here.
        refused = interpretations.Reading(Outcome.PUSHBACK, "refused in fixed words", False)
        return result(refused, signals)
    return result(interpretations.read(signals), signals)


def review_outcome(
    entry: Discussion, body: str, present: Sequence[str], current: dt.datetime
) -> Outcome:
    """Returns the outcome of a review body. A notice about branch history is resolved once the
    commits it names leave the branch."""
    # Only notices about branch history name commits this way.
    cited = set(re.findall(r"`([0-9a-f]{7,40})`", body)) if "rebase" in body.casefold() else set()
    if cited and not any(sha.startswith(c) for c in cited for sha in present):
        return Outcome.RESOLVED
    created = _created(entry)
    if created is None:
        return Outcome.NO_SIGNAL
    if (
        not entry["replies"]
        and not entry["commits_after"]
        and (current - created).days >= STALE_DAYS
    ):
        return Outcome.STALE
    return Outcome.NO_SIGNAL


def annotate_entry(entry: Label, label: Mapping[str, Any] | None) -> None:
    """Sets the outcome of `entry` from a current human reading when there is one, and from the
    harvest otherwise, and binds the entry to its present revision."""
    entry["annotation"] = acceptance.interpretation(entry, label)
    annotation = entry["annotation"] or {}
    human = (
        annotation.get("status") == Standing.CURRENT and annotation.get("human_reviewed") is True
    )
    entry["outcome"] = annotation["outcome"] if human else entry["observed_outcome"]
    entry["outcome_src"] = DecidedBy.HUMAN if human else DecidedBy.HARVEST
    entry["source_revision"] = acceptance.revision(entry)


def due(
    key: str,
    labels: Mapping[str, Any],
    seen: Mapping[str, str],
    current: dt.datetime,
    every: dt.timedelta = dt.timedelta(days=1),
    quiet: dt.timedelta = dt.timedelta(days=30),
) -> bool:
    """Returns whether the pull request at `key` should be read this pass: it was not read within
    `every`, and it has an unsettled comment or changed within `quiet`."""
    last = seen.get(key)
    if last and current - dt.datetime.fromisoformat(last) < every:
        return False
    stamps = []
    for k, e in labels.items():
        if not k.startswith(key + ":"):
            continue
        settled = e.get("settled")
        if isinstance(settled, dict) and "signals" not in settled:
            return True
        if isinstance(e.get("updated_at"), str):
            with contextlib.suppress(ValueError):
                stamps.append(dt.datetime.fromisoformat(e["updated_at"]))
    latest = max(stamps, default=None)
    return latest is None or current - latest < quiet


def _put(store: Store, name: str, value: Mapping[str, Any]) -> None:
    with store.document(name).mutate({}) as saved:
        saved.clear()
        saved.update(value)


def forget(store: Store, known: set[str]) -> None:
    """Drops the thread copies and comment revisions of the pull requests the ledger forgot.

    Each comment's outcome stays for the measurements. A pull request that no label names leaves
    the harvest's bookkeeping too. Nothing is dropped while a harvest holds the labels."""

    def gone(label: str) -> bool:
        return label.split(":", 1)[0] not in known

    with contextlib.suppress(errors.Busy), store.lock("feedback"):
        labels = store.document(LABELS).read({})
        if any(gone(k) and ("::" in k or "history" in e) for k, e in labels.items()):
            with store.document(LABELS).mutate({}) as labels:
                for label in [k for k in labels if gone(k)]:
                    if "::" in label:
                        del labels[label]
                    else:
                        labels[label].pop("history", None)
        named = known | {k.split(":", 1)[0] for k in labels}
        for name in (SEEN, MARKS):
            if set(store.document(name).read({})) - named:
                with store.document(name).mutate({}) as kept:
                    for key in set(kept) - named:
                        del kept[key]


def _visible(body: str | None) -> bool:
    # No comment closes after the last `-->`, so none is looked for there.
    head, close, tail = (body or "").rpartition("-->")
    return bool(re.sub(r"<!--.*?-->", "", head + close, flags=re.S).strip() or tail.strip())


@dataclasses.dataclass(frozen=True)
class Pull:
    """One pull request as GitHub shows it: its comments, reviews and commits, and the commits
    pushed after the bot's first inline comment, with the files each changed."""

    key: str
    pr: Mapping[str, Any]
    inline: list[dict[str, Any]]
    conversation: list[dict[str, Any]]
    reviews: list[dict[str, Any]]
    commits: list[dict[str, Any]]
    # Who resolved each resolved thread, keyed by its first comment; empty when GitHub names no one.
    resolved: Mapping[int, str]
    own: list[dict[str, Any]]
    after: list[Pushed]
    authors: Mapping[str, Authorship]
    content: Content

    @functools.cached_property
    def associations(self) -> dict[str | None, str]:
        """Returns each login's association, as its comments and reviews here show it."""
        return {
            identity.author(item): item["author_association"]
            for item in (*self.inline, *self.conversation, *self.reviews)
            if item.get("author_association")
        }

    def heard(self, config: Config, login: str | None) -> bool:
        """Returns whether `login`'s replies and reactions count toward a comment's outcome. Only
        the pull request's author, someone the bot may ask and trusted people count, so a
        passer-by cannot label a comment."""
        author = identity.author(self.pr)
        return login is not None and (
            login == author
            or login in questions.people(config)
            or config.github.trusts_login(login, self.associations.get(login))
        )


def _fetched(ctx: Context, key: str) -> Pull:
    client = ctx.github
    repo, number = key.rsplit("#", 1)
    n = int(number)
    inline = client.pages(f"/repos/{repo}/pulls/{n}/comments")
    conversation = client.pages(f"/repos/{repo}/issues/{n}/comments")
    reviews = client.pages(f"/repos/{repo}/pulls/{n}/reviews")
    resolved = {
        t["comments"]["nodes"][0]["databaseId"]: (t.get("resolvedBy") or {}).get("login") or ""
        for t in client.threads(repo, n)
        if t["comments"]["nodes"] and t["isResolved"]
    }
    commits = client.pages(f"/repos/{repo}/pulls/{n}/commits")
    pr = client.get(f"/repos/{repo}/pulls/{n}")
    content = contents(client, repo)
    own = [c for c in inline if identity.is_self(c, ctx.identity) and not c.get("in_reply_to_id")]
    cutoffs = [c.get("created_at", "") for c in own if c.get("created_at")]
    after: list[Pushed] = []
    for c in commits:
        date = c.get("commit", {}).get("committer", {}).get("date", "")
        if not cutoffs or date <= min(cutoffs):
            continue
        changed = client.pages(f"/repos/{repo}/commits/{c['sha']}", "files")
        after.append({"sha": c["sha"], "at": date, "files": [f["filename"] for f in changed]})
    authors = {c["sha"]: authorship(c) for c in commits}
    return Pull(
        key, pr, inline, conversation, reviews, commits, resolved, own, after, authors, content
    )


def _commented(
    ctx: Context,
    pull: Pull,
    c: Mapping[str, Any],
    original: Mapping[str, Any],
    labels: Mapping[str, Any],
    categories: Mapping[tuple[Any, Any, Any], Any],
    current: dt.datetime,
) -> Commented:
    """Returns the label of one inline comment: its thread and reactions, the outcome they show,
    and the fate of its line, read again only when the head or the discussion moved."""
    client, bot, key, pr = ctx.github, ctx.config.identity.login, pull.key, pull.pr
    repo = key.rsplit("#", 1)[0]
    cid, label = c["id"], key + ":c" + str(c["id"])
    reactions = client.pages(f"/repos/{repo}/pulls/comments/{cid}/reactions")
    votes = [r for r in reactions if pull.heard(ctx.config, identity.author(r))]
    following = [x for x in pull.after if x["at"] > c.get("created_at", "")]
    discussion: Discussion = {
        "comment_id": cid,
        "review_id": c.get("pull_request_review_id"),
        "path": c.get("path"),
        "line": c.get("line") or c.get("original_line"),
        "comment": source(c),
        "replies": [
            {**source(r), "heard": pull.heard(ctx.config, identity.author(r))}
            for r in pull.inline
            if r.get("in_reply_to_id") == cid
        ],
        "commits_after": following,
        "thread_resolved": cid in pull.resolved,
        "up": sum(r["content"] == "+1" for r in votes),
        "down": sum(r["content"] == "-1" for r in votes),
        "reactions": dict(sorted(Counter(r["content"] for r in reactions).items())),
    }
    category = (
        categories.get(
            (
                c.get("pull_request_review_id"),
                c.get("path"),
                c.get("original_line") or c.get("line"),
            )
        )
        or labels.get(label, {}).get("category")
        or original.get(label, {}).get("category")
    )
    if category:
        discussion["category"] = category
    resolver = pull.resolved.get(cid)
    if resolver and resolver != bot and pull.heard(ctx.config, resolver):
        discussion["resolved_by_heard"] = True
    heard = _heard(ctx, pull, discussion)
    grounds = refusal(heard, bot=bot)
    if grounds:
        discussion["observed_grounds"] = grounds.value
        observed = Outcome.PUSHBACK
    else:
        observed = derive_outcome(heard, following, current, bot=bot)
    # The line is read again only when the head or the discussion moved.
    before = original.get(label, {}).get("settled") or {}
    mark = text.digest(
        [
            2,
            pr["head"]["sha"],
            pr.get("state"),
            acceptance.revision(discussion),
            discussion["up"],
            discussion["down"],
            # The field is present only when true, so the comments it does not concern keep their
            # mark.
            *(["resolved by someone heard"] if discussion.get("resolved_by_heard") else []),
        ]
    )
    # Once the pull request closes, the comment's outcome is settled for good; later words do not
    # change it.
    kept = before.get("final") and pr.get("state") == "closed"
    settled: Settled
    if "signals" in before and (kept or before.get("mark") == mark):
        settled = cast(Settled, before)
    else:
        settled = {**settle(heard, c, pr, pull.content, bot=bot), "mark": mark}
    if settled["final"] and not grounds:
        observed = settled["outcome"]
    entry: Commented = {
        **discussion,
        "observed_outcome": observed,
        # The authorship sits beside the commits, not in them, so the discussion's revision does not
        # change.
        "commit_authors": {x["sha"]: pull.authors[x["sha"]] for x in following},
        "settled": settled,
    }
    annotate_entry(entry, labels.get(label))
    return entry


def _heard(ctx: Context, pull: Pull, entry: Discussion) -> Discussion:
    """Returns the entry with only the replies of the people whose words count toward its
    outcome."""
    replies = [r for r in entry["replies"] if pull.heard(ctx.config, r.get("user"))]
    return {**entry, "replies": replies}


def _reviewed(
    ctx: Context,
    pull: Pull,
    r: Mapping[str, Any],
    original: Mapping[str, Any],
    labels: Mapping[str, Any],
    publications: Sequence[Mapping[str, Any]],
    current: dt.datetime,
) -> Label:
    """Returns the label of one review body: the replies and commits after it, and the outcome they
    show."""
    key = pull.key
    label = key + ":r" + str(r["id"])
    submitted = r.get("submitted_at") or ""
    replies = [
        source(x)
        for x in pull.conversation
        if not identity.is_self(x, ctx.identity) and (x.get("created_at") or "") > submitted
    ]
    later: list[Commit] = [
        {"sha": c["sha"]}
        for c in pull.commits
        if c.get("commit", {}).get("committer", {}).get("date", "") > submitted
    ]
    discussion: Discussion = {
        "comment_id": r["id"],
        "review_id": r["id"],
        "scope": "pr",
        "path": None,
        "line": None,
        "comment": {**source(r), "created_at": submitted, "updated_at": submitted},
        "replies": replies,
        "commits_after": later,
        "thread_resolved": False,
        "up": 0,
        "down": 0,
    }
    category = (
        next(
            (
                c.get("category")
                for p in publications
                if p["key"] == key
                for c in p.get("comments", [])
                if c.get("scope") == "pr" and c.get("body") in r["body"]
            ),
            None,
        )
        or labels.get(label, {}).get("category")
        or original.get(label, {}).get("category")
    )
    if category:
        discussion["category"] = category
    present = [c["sha"] for c in pull.commits]
    heard = _heard(ctx, pull, discussion)
    entry: Label = {
        **discussion,
        "observed_outcome": review_outcome(heard, r["body"], present, current),
    }
    annotate_entry(entry, labels.get(label))
    return entry


def _tombstone(entry: Label, label: Mapping[str, Any] | None) -> Label:
    """Returns a deleted comment's label, with its old active signals cleared."""
    tombstone: Label = {
        **entry,
        "deleted": True,
        "outcome": Outcome.NO_SIGNAL,
        "observed_outcome": Outcome.NO_SIGNAL,
        "observed_grounds": None,
        "outcome_src": DecidedBy.HARVEST,
    }
    for key in REFRESHED:
        tombstone.pop(key, None)
    tombstone["annotation"] = acceptance.interpretation(tombstone, label)
    return tombstone


def _harvest_one(
    ctx: Context,
    key: str,
    original: Mapping[str, Any],
    labels: Mapping[str, Any],
    categories: Mapping[tuple[Any, Any, Any], Any],
    publications: Sequence[Mapping[str, Any]],
    current: dt.datetime,
    timestamp: str,
) -> dict[str, Label | Thread]:
    """Returns every label of one pull request, refreshed against GitHub's current view."""
    pull = _fetched(ctx, key)
    local: dict[str, Label | Thread] = {}
    for c in pull.own:
        label = key + ":c" + str(c["id"])
        entry = _commented(ctx, pull, c, original, labels, categories, current)
        local[label] = refresh_entry(original.get(label, {}), entry, timestamp)
    for r in pull.reviews:
        # A typo list is a review too, but its outcome says nothing about findings.
        body = r.get("body") or ""
        if not identity.is_self(r, ctx.identity) or typos.MARKER in body or not _visible(body):
            continue
        label = key + ":r" + str(r["id"])
        entry = _reviewed(ctx, pull, r, original, labels, publications, current)
        local[label] = refresh_entry(original.get(label, {}), entry, timestamp)
    for suffix, items in (
        ("::_thread", pull.inline),
        ("::_issue", pull.conversation),
        ("::_reviews", pull.reviews),
    ):
        value: Thread = {"sources": [source(c) for c in items]}
        local[key + suffix] = refresh_entry(original.get(key + suffix, {}), value, timestamp)
    # Deleted comments invalidate their old active signals as well.
    for label, entry in original.items():
        if re.fullmatch(re.escape(key) + r":[cr]\d+", label) and label not in local:
            local[label] = refresh_entry(entry, _tombstone(entry, labels.get(label)), timestamp)
    private = context.visibility(pull.pr) is Visibility.PRIVATE
    for entry in local.values():
        entry["private"] = private
    return local


def harvest(
    ctx: Context, keys: Iterable[str] = (), updated: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Refreshes every bot review, keeping each comment's source identity and revisions."""
    store = ctx.store
    keys = set(keys)
    with store.lock("feedback"):
        original = store.document(LABELS).read({})
        labels = acceptance.annotations(store)
        changes: dict[str, Label | Thread] = {}
        current = dt.datetime.now(dt.UTC)
        timestamp = current.isoformat(timespec="seconds")
        seen = dict(store.document(SEEN).read({}))
        publications = ctx.ledger.publications()
        known = set(ctx.ledger.keys()) | {p["key"] for p in publications}
        known |= {m.group(1) for k in original if (m := re.fullmatch(r"(.+#\d+):[cr]\d+", k))}
        # Open pull requests are read every tick, others at most daily, and none after a month
        # without change.
        every = keys | {k for k in known - keys if due(k, original, seen, current)}
        failures: list[dict[str, str]] = []
        marks = dict(store.document(MARKS).read({}))
        done = False
        # The readings are kept even when the deadline cuts the pass, so the next pass goes on.
        try:
            # A pull request gone quiet before it closed is asked weekly for its state, and read
            # once closed.
            for key in sorted(known - every):
                last = seen.get(key)
                if not waiting(key, original) or (
                    last and current - dt.datetime.fromisoformat(last) < CHECK_EVERY
                ):
                    continue
                repo, number = key.rsplit("#", 1)
                try:
                    pr = ctx.github.get(f"/repos/{repo}/pulls/{number}")
                    closed = pr.get("state") == "closed"
                except errors.Fatal:
                    raise
                except errors.OPERATIONAL as error:
                    failures.append({"pr": key, "error": str(error)})
                    closed = False
                # A closed pull request is read now and keeps its place among the longest unread.
                if closed:
                    every.add(key)
                else:
                    seen[key] = timestamp
            # A pull request whose `updated_at` has not moved is read again every six hours;
            # reactions do not move it.
            updated = updated or {}
            quiet = {
                k
                for k in keys & set(updated)
                if marks.get(k) == updated[k]
                and seen.get(k)
                and current - dt.datetime.fromisoformat(seen[k]) < dt.timedelta(hours=6)
            }
            every -= quiet
            # The posted body carries a title and a footer; its review and anchor are as recorded.
            categories = {
                (post["review_id"], c.get("path"), c.get("line")): c.get("category")
                for post in publications
                for c in post.get("comments", [])
            }
            # The longest unread go first, so a pass the deadline cuts moves on by the next.
            for key in sorted(every, key=lambda k: (seen.get(k, ""), k)):
                try:
                    changes.update(
                        _harvest_one(
                            ctx, key, original, labels, categories, publications, current, timestamp
                        )
                    )
                    seen[key] = timestamp
                    if key in updated:
                        marks[key] = updated[key]
                except errors.Fatal:
                    raise
                except errors.OPERATIONAL as error:
                    failures.append({"pr": key, "error": str(error)})
                    # A pull request that cannot be read waits as a read one does, not a tick.
                    seen[key] = timestamp
                except Exception as error:
                    # A bug in one pull request's reading must not stop the others'.
                    log.crashed(f"feedback crashed: {key}", error)
                    failures.append({"pr": key, "error": f"{type(error).__name__}: {error}"})
                    seen[key] = timestamp
            done = True
        finally:
            with store.document(LABELS).mutate({}) as latest:
                latest.update(changes)
            _put(store, SEEN, seen)
            _put(store, MARKS, marks)
            seconds = round((dt.datetime.now(dt.UTC) - current).total_seconds(), 1)
            status = {
                "at": timestamp,
                "updated": len(changes),
                "failures": failures,
                "prs": len(every),
                "seconds": seconds,
                "completed": done,
            }
            _put(store, STATUS, status)
        return {"updated": len(changes), "failures": failures}

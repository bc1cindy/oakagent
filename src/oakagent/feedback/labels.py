"""The record of every posted comment's fate, and the file reading the harvest and the readers
share."""

import base64
import enum
from collections.abc import Callable, Mapping
from typing import Any, Literal, NotRequired, TypedDict
from urllib.parse import quote

from oakagent.basis import errors, github, text
from oakagent.basis.privacy import Visibility
from oakagent.review.context import Context

LABELS = "eval/auto-labels"
QUOTE_LIMIT = 500
# The harness writes these fields beside a discussion; they are not part of its revision.
REFRESHED = ("updated_at", "captured_at", "source_hash", "edited", "private")
DERIVED = (*REFRESHED, "history")
Content = Callable[[str, str], str | None]
Signals = dict[str, bool | None]


class Outcome(enum.StrEnum):
    """The fate of a posted comment, stored as its plain value."""

    ACK = "ack"
    PUSHBACK = "pushback"
    RESOLVED = "resolved"
    IGNORED = "ignored"
    NO_SIGNAL = "no-signal"
    STALE = "stale-unanswered"


class SettledBy(enum.StrEnum):
    """The source of a comment's settled outcome: GitHub's signals, the outcome reader or the
    replies reader."""

    SIGNALS = "signals"
    READER = "reader"
    REPLIES = "replies"


class DecidedBy(enum.StrEnum):
    """Whose outcome a label carries: a current human reading's, or the harvest's."""

    HUMAN = "human"
    HARVEST = "harvest"


class Standing(enum.StrEnum):
    """The standing of a human reading against the discussion it was bound to."""

    CURRENT = "current"
    STALE = "stale"
    UNVERIFIED = "unverified"
    DELETED = "deleted"


class Source(TypedDict):
    """A GitHub comment, reply or review, reduced to the fields a label stores."""

    id: int
    url: str | None
    user: str | None
    body: str
    created_at: str | None
    updated_at: str | None
    reply_to: int | None
    path: str | None
    line: int | None
    # On a reply: whether its author's words count toward the comment's outcome, as
    # `harvest.Pull.heard` decided when the reply was fetched. A label stored before has none.
    heard: NotRequired[bool]


class Commit(TypedDict):
    """A commit pushed after a review body."""

    sha: str


class Pushed(Commit):
    """A commit pushed after an inline comment: when, and the files it changed."""

    at: str
    files: list[str]


class Authorship(TypedDict):
    """Who wrote a commit, and whether it shows an agent's hand."""

    login: str | None
    bot: bool
    agent_marked: bool


class Settled(TypedDict):
    """Where an inline comment stands on its pull request, final once the pull request closed;
    `mark` tells when it must be read again."""

    outcome: Outcome
    merged: bool
    final: bool
    at: str | None
    head: str
    how: str
    needs_reading: bool
    signals: Signals
    interpretation: str
    outcome_source: SettledBy
    mark: NotRequired[str]
    reader: NotRequired[dict[str, Any]]
    read: NotRequired[dict[str, Any]]


class Revised(TypedDict, total=False):
    """The fields the harvest writes beside a record it refreshes: its revisions and when it saw
    them."""

    updated_at: str
    captured_at: str
    source_hash: str
    history: list[dict[str, Any]]
    edited: bool
    private: bool


class Discussion(Revised):
    """A posted comment's thread as GitHub shows it, before its outcome is read; `scope` is `pr`
    for a review body."""

    comment_id: int
    review_id: int | None
    scope: NotRequired[Literal["pr"]]
    path: str | None
    line: int | None
    comment: Source
    replies: list[Source]
    commits_after: list[Pushed] | list[Commit]
    thread_resolved: bool
    # The field is present when the pull request's author, someone the bot may ask or a trusted
    # person resolved the thread, never when the bot did.
    resolved_by_heard: NotRequired[bool]
    up: int
    down: int
    reactions: NotRequired[dict[str, int]]
    category: NotRequired[str]
    observed_grounds: NotRequired[str | None]
    deleted: NotRequired[bool]


class Label(Discussion):
    """The label of a posted comment, keyed `<repo>#<number>:c<id>` or `:r<id>` in `LABELS`. It
    holds the outcome its signals show and, once a person read it, theirs."""

    observed_outcome: Outcome
    annotation: NotRequired[dict[str, Any] | None]
    outcome: NotRequired[Outcome]
    outcome_src: NotRequired[DecidedBy]
    source_revision: NotRequired[str]


class Commented(Label):
    """The label of an inline comment, with the authors of the commits after it and where it
    stands."""

    commit_authors: dict[str, Authorship]
    settled: Settled


class Thread(Revised):
    """A copy of a pull request's thread, issue comments or reviews, keyed `<repo>#<number>::_*`
    in `LABELS`."""

    sources: list[Source]


def line_of(body: str | None, at: int) -> str | None:
    """Returns line `at` of a file, or None for a line too short to tell apart ("}", "else"),
    since such a line says nothing about whether it changed."""
    lines = (body or "").splitlines()
    said = lines[at - 1].strip() if 0 < at <= len(lines) else ""
    return said if len(said) >= 8 else None


def still_in(said: str, now: str | None) -> bool:
    """Returns whether the line `said` still appears, stripped, anywhere in `now`. A file gone at
    `now` holds no line."""
    return now is not None and said in {line.strip() for line in now.splitlines()}


def revised(entry: Label) -> str:
    """Returns the digest of `entry` without the fields in `DERIVED`, so refreshing those fields
    does not count as a revision."""
    return text.digest({k: x for k, x in entry.items() if k not in DERIVED})


def observe(entry: dict[str, Any], outcome: Outcome) -> None:
    """Sets the outcome a reader read for `entry`. It is the label's outcome too unless a current
    human reading decides that, as the harvest would set it on its next pass, which a closed pull
    request may wait a day or more for."""
    entry["observed_outcome"] = outcome
    if entry.get("outcome_src") != DecidedBy.HUMAN:
        entry["outcome"] = outcome


def visibilities(ctx: Context) -> Callable[[str, Label], Visibility]:
    """Returns a lookup of each repository's visibility, taken from its harvested entry or else
    asked once. A repository that cannot be read counts as private."""
    known: dict[str, Visibility] = {}

    def visibility(repo: str, entry: Label) -> Visibility:
        if "private" in entry:
            return Visibility.of(entry["private"])
        if repo not in known:
            try:
                known[repo] = Visibility.of(ctx.github.get(f"/repos/{repo}").get("private"))
            except errors.Error:
                known[repo] = Visibility.PRIVATE
        return known[repo]

    return visibility


def waiting(key: str, labels: Mapping[str, Any]) -> bool:
    """Returns whether a comment on this pull request is not yet final, since the pull request's
    close is still to be seen."""
    return any(
        k.startswith(key + ":")
        and isinstance(e.get("settled"), dict)
        and "signals" in e["settled"]
        and not e["settled"].get("final")
        and not e.get("deleted")
        for k, e in labels.items()
    )


def contents(client: github.Client, repo: str) -> Content:
    """Returns a cached lookup of a file at a commit in `repo`, `None` when the commit does not hold
    the file. The lookup fetches each path at each commit at most once."""
    files: dict[tuple[str, str], str | None] = {}

    def content(path: str, ref: str) -> str | None:
        """Returns a file at a commit, or None when the commit does not hold it."""
        if (path, ref) not in files:
            try:
                found = client.get(f"/repos/{repo}/contents/{quote(path)}?ref={ref}")
                data = found.get("content")
                # Files over a megabyte come without inline content.
                if not data and found.get("sha"):
                    data = client.get(f"/repos/{repo}/git/blobs/{found['sha']}").get("content")
                files[(path, ref)] = base64.b64decode(data or "").decode("utf-8", "replace")
            except github.APIError as error:
                if error.status != 404:
                    raise
                files[(path, ref)] = None
        return files[(path, ref)]

    return content

"""Questions about intent the code cannot show, put in a review to the people who can answer them,
within a weekly allowance per person."""

import datetime as dt
import re
from collections.abc import Mapping, Sequence
from typing import Any

from oakagent import ledger
from oakagent.basis import errors
from oakagent.config import Config
from oakagent.findings import Finding
from oakagent.review.context import Context

MENTION = re.compile(r"@([A-Za-z0-9-]+)")
WEEK_DAYS = 7
APPROVE = frozenset(
    {"yes", "y", "+1", "👍", "lgtm", "agree", "agreed", "approve", "approved", "ok"}
    | {"sounds good", "ship it"}
)
REJECT = frozenset({"no", "n", "-1", "👎", "drop", "drop it", "reject", "rejected"})


def people(config: Config) -> dict[str, str]:
    """Maps each login to its person, for everyone who opted in. One person may use several
    logins."""
    return {login: who for who, logins in config.ask.people.items() for login in logins}


def addressed(body: str | None) -> list[str]:
    """Returns the logins `body` mentions, in order."""
    return MENTION.findall(body or "")


def addressees(comment: Mapping[str, Any]) -> list[str]:
    """Returns the logins a review question asks. A published question keeps them beside it,
    since its body names nobody."""
    return comment.get("asks") or addressed(comment.get("body"))


def unmentioned(comment: Finding) -> Finding:
    """Returns the question as published, its addressees kept in `asks` and its body naming
    nobody. The question then reads as one about the change rather than one put to someone."""
    body = re.sub(r"^(?:@[A-Za-z0-9-]+(?:\s*,|\s+and)?\s*)+:?\s*", "", comment["body"].strip())
    body = re.sub(r"(?:,\s*|\s+)@[A-Za-z0-9-]+(?=\s*[?.,;:]|$)", "", body)
    body = re.sub(r"\s+([?.,;:])", r"\1", re.sub(r"@([A-Za-z0-9-]+)", r"\1", body))
    body = body[:1].upper() + body[1:]
    return {**comment, "body": body, "asks": addressed(comment["body"])}


def person(login: str, config: Config) -> str:
    """Returns the person a login belongs to. A login nobody listed is a person of its own."""
    return people(config).get(login, login)


def spent(ctx: Context, who: str, days: int = WEEK_DAYS) -> int:
    """Counts the questions `who` received in reviews in the last `days` days."""
    since = (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).isoformat()
    return sum(
        1
        for post in ctx.ledger.publications()
        if post.get("at", "") >= since
        for c in post.get("comments", [])
        if c.get("category") == "question"
        and any(person(login, ctx.config) == who for login in addressees(c))
    )


def remaining(ctx: Context, login: str) -> int:
    """Returns how many more questions the person behind `login` may receive this week."""
    return max(0, ctx.config.ask.per_week - spent(ctx, person(login, ctx.config)))


def participants(
    pr: Mapping[str, Any], comments: Mapping[str, Sequence[Any]], config: Config
) -> list[str]:
    """Returns the people already in this PR's conversation, its author among them. A review may
    address only these people."""
    bot = config.identity.login
    users = [pr.get("user") or {}] + [
        c.get("user") or {} for items in comments.values() for c in items
    ]
    return sorted(
        {
            u["login"]
            for u in users
            if u.get("login") and u.get("type") != "Bot" and u["login"] != bot
        }
    )


def check_review(post: Sequence[Mapping[str, Any]], eligible: Sequence[str]) -> None:
    """Raises `ContractError` unless each review question ends with "?" and names someone in the
    conversation."""
    for c in post:
        if c.get("category") != "question":
            continue
        body = c.get("body", "").strip()
        if not body.endswith("?") or not set(MENTION.findall(body)) & set(eligible):
            raise errors.ContractError(
                "a question must end with '?' and address a participant listed in ask.json"
            )


def plain(body: str | None) -> str | None:
    """Returns "approve" or "reject" when a reply is only an approval or a rejection, and None when
    it says more."""
    stripped = re.sub(r"^\s*(@[\w-]+\s*)+", "", body or "")
    word = re.sub(r"(?<![\s.!,])[\s.!,]+$", "", stripped).strip().lower()
    return "approve" if word in APPROVE else "reject" if word in REJECT else None


def summary(held: ledger.Ledger) -> dict[str, Any]:
    """Returns the number of questions in published reviews, as `review_asked`."""
    review = [
        c
        for post in held.publications()
        for c in post.get("comments", [])
        if c.get("category") == "question"
    ]
    return {"review_asked": len(review)}

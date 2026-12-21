"""The comments that name the bot or quote one of its comments, each kept with where it was
written, for a maintainer to read. Nothing is answered or done because of them."""

import datetime as dt
import re
from collections.abc import Iterable, Mapping
from typing import Any

from oakagent.basis import clock, identity
from oakagent.basis.identity import named
from oakagent.basis.store import Store
from oakagent.review.pipeline import Pipeline

DOCUMENT = "mentions"
BACK = dt.timedelta(days=30)
BODY_LIMIT = 4000
# The fewest characters a quoted line holds to count as quoting the bot, so a quoted "ok" does not.
QUOTED = 12
# A fenced block, closed or running to the end of the message, or a code span within a paragraph.
CODE = re.compile(
    r"^[ \t]*(`{3,}|~{3,}).*?(?:^[ \t]*\1|\Z)|(?<!`)(`++)(?:(?!\n\s*\n).)+?(?<!`)\2(?!`)",
    re.M | re.S,
)


def commands_fix(spoken: str, login: str) -> bool:
    """Returns whether the words say `@login fix`, the command that asks the fix for a change.
    Inside a code span or a fenced block it is shown, as when someone explains the command, not
    said."""
    said = CODE.sub(" ", spoken)
    return re.search(rf"(?<![\w-])@{re.escape(login)}\s+fix\b", said, re.I) is not None


def quoting(body: str, said: Iterable[str]) -> bool:
    """Returns whether a quoted line of `body` holds words of one of the comments `said`.
    Backticks and runs of whitespace are left out, since a quote copies the words as shown."""

    def plain(text: str) -> str:
        return " ".join(text.replace("`", "").split())

    shown = [plain(s) for s in said]
    quoted = (plain(line.lstrip()[1:]) for line in body.splitlines() if line.lstrip()[:1] == ">")
    return any(len(q) >= QUOTED and any(q in s for s in shown) for q in quoted)


def empty() -> dict[str, Any]:
    """Returns the `mentions` document before the first look: no cursor and no items."""
    return {"since": None, "items": {}}


def ledger(store: Store) -> dict[str, Any]:
    """Returns the `mentions` document, empty before the first look."""
    return store.document(DOCUMENT).read(empty())


def entry(
    repo: str, kind: str, item: Mapping[str, Any], number: int | None = None
) -> dict[str, Any]:
    """Returns the record of one mention. The body is cut at `BODY_LIMIT` characters, and the record
    starts unread."""
    return {
        "repo": repo,
        "number": number,
        "kind": kind,
        "author": identity.author(item),
        "at": item.get("created_at") or item.get("submitted_at"),
        "url": item.get("html_url"),
        "body": (item.get("body") or "")[:BODY_LIMIT],
        "read": False,
    }


def robot(item: Mapping[str, Any]) -> bool:
    """Returns whether `item` was written by a bot. A bot that quotes the name, as a range-diff of
    a file naming the bot does, says nothing to it."""
    user = item.get("user") or {}
    return user.get("type") == "Bot" or (user.get("login") or "").endswith("[bot]")


def number(item: Mapping[str, Any]) -> int | None:
    """Returns the issue or pull request number from a comment's `issue_url` or `pull_request_url`,
    or `None` when it has neither."""
    url = item.get("issue_url") or item.get("pull_request_url") or ""
    found = re.search(r"/(?:issues|pulls)/(\d+)$", url)
    return int(found.group(1)) if found else None


def stamp(moment: dt.datetime) -> str:
    """Formats `moment` as the UTC timestamp GitHub's `since` and `updated` filters accept."""
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def collect(pipeline: Pipeline) -> dict[str, dict[str, Any]]:
    """Records and returns the mentions written since the last look, wherever the bot reviews.
    Conversation and inline comments are read by repository; descriptions and review bodies come
    from the pull requests and issues a search finds. A conversation comment that quotes one of
    the bot's comments there, without naming it, is recorded too, marked `quoted`.

    The tick and `oakagent fix` both collect. GitHub is read without the lock, which is held only to
    merge, so neither waits on the other's reads. Each look covers from the cursor it read to its
    own start, and the cursor only moves forward, so overlapping looks miss nothing."""
    ctx = pipeline.ctx
    github, login = ctx.github, ctx.config.identity.login
    pattern = named(login)
    started = stamp(dt.datetime.now(dt.UTC))
    since = ledger(ctx.store)["since"] or stamp(dt.datetime.now(dt.UTC) - BACK)
    found: dict[str, dict[str, Any]] = {}
    for repo in pipeline.repositories():
        for kind, path in (("comment", "issues/comments"), ("inline", "pulls/comments")):
            for item in github.pages(f"/repos/{repo}/{path}?since={since}"):
                if not robot(item):
                    found[f"{repo}:{kind}:{item['id']}"] = entry(repo, kind, item, number(item))
    searches = [
        f"/search/issues?q={scope.replace(' ', '+')}+mentions:{login}+updated:%3E%3D{since}"
        for scope in pipeline.scopes()
    ]
    for item in (item for query in searches for item in github.pages(query, "items")):
        repo = "/".join(item["repository_url"].split("/")[-2:])
        if not robot(item):
            found[f"{repo}:body:{item['id']}"] = entry(repo, "description", item, item["number"])
        if "pull_request" in item:
            for review in github.pages(f"/repos/{repo}/pulls/{item['number']}/reviews"):
                if not robot(review):
                    found[f"{repo}:review:{review['id']}"] = entry(
                        repo, "review", review, item["number"]
                    )
    known = ledger(ctx.store)["items"]
    threads: dict[tuple[str, int], list[str]] = {}

    def quotes(key: str, value: Mapping[str, Any]) -> bool:
        repo, kind, _ = key.rsplit(":", 2)
        if kind != "comment" or not value["number"] or ">" not in value["body"] or key in known:
            return False
        if (place := (repo, value["number"])) not in threads:
            listed = github.pages(f"/repos/{repo}/issues/{value['number']}/comments")
            threads[place] = [c.get("body") or "" for c in listed if identity.author(c) == login]
        return quoting(value["body"], threads[place])

    for key, value in found.items():
        if value["author"] != login and not pattern.search(value["body"]) and quotes(key, value):
            value["quoted"] = True
    with ctx.store.document(DOCUMENT).mutate(empty()) as record:
        new = {
            key: value
            for key, value in found.items()
            if key not in record["items"]
            and value["author"] != login
            and (pattern.search(value["body"]) or value.get("quoted"))
        }
        record["items"] |= new
        record["since"] = max(record["since"] or started, started)
    return new


def mark_read(store: Store) -> int:
    """Marks every unread mention read, with the time, and returns how many it marked."""
    with store.document(DOCUMENT).mutate(empty()) as record:
        waiting = [value for value in record["items"].values() if not value.get("read")]
        for value in waiting:
            value.update(read=True, read_at=clock.now())
    return len(waiting)

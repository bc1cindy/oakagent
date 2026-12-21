"""Questions put to the bot by mention in an issue, read from the mentions `mentions` collected. A
mention in a pull request is left to `answers`, and a `@bot fix` command to the fix."""

from collections.abc import Collection, Mapping
from typing import Any

from oakagent import signature
from oakagent.basis import identity, once
from oakagent.chat import mode
from oakagent.chat.answer import Case
from oakagent.review.context import Context
from oakagent.threads import mentions
from oakagent.threads.answers import MENTION_CONTEXT, login, said, spoken

KINDS = ("comment", "body")


def cases(ctx: Context, trusted: Collection[str], taken: Collection[str]) -> list[Case]:
    """Returns the mentions in issues by trusted people whose key is not taken. `thread` reads
    their messages later, so a mention never answered costs no request."""
    pattern = mentions.named(ctx.config.identity.login)
    found = []
    for key, item in mentions.ledger(ctx.store)["items"].items():
        repo, kind, _ = key.rsplit(":", 2)
        body = spoken(item.get("body"))
        if (
            kind not in KINDS
            or item.get("number") is None
            or "/pull/" in (item.get("url") or "")
            or key in taken
            or item.get("author") not in trusted
            or not pattern.search(body)
            or mentions.commands_fix(body, ctx.config.identity.login)
        ):
            continue
        chosen, question = mode(pattern.sub("", body).strip(), ctx.config.chat.modes)
        found.append(
            Case(
                key=key,
                repo=repo,
                number=item["number"],
                where="issue",
                author=item["author"],
                at=item["at"],
                question=question,
                mode=chosen,
                messages=[],
                reply_to=None,
            )
        )
    return found


def thread(ctx: Context, case: Case) -> list[dict[str, Any]]:
    """Returns the issue's comments before the mention."""
    id = case["key"].rsplit(":", 1)[1]
    comments = ctx.github.pages(f"/repos/{case['repo']}/issues/{case['number']}/comments")
    before = [
        said(c["id"], login(c.get("user")), c.get("body"), c.get("created_at"))
        for c in sorted(comments, key=lambda c: c.get("created_at") or "")
        if str(c["id"]) != id and (c.get("created_at") or "") <= case["at"]
    ]
    return before[-MENTION_CONTEXT:]


def _comments(entry: Mapping[str, Any]) -> str:
    return f"/repos/{entry['repo']}/issues/{entry['number']}/comments"


def send(ctx: Context, case: Case, body: str) -> dict[str, Any]:
    """Comments on the issue as the bot, after checking the token belongs to it, and returns the
    comment id and URL. The comment carries a marker of the case, which `found` looks for."""
    identity.verify(ctx.identity, ctx.github)
    tag = once.marker("chat", case["key"])
    reply = f"@{case['author']} {body}\n\n{signature.footer(config=ctx.config)}\n{tag}"
    comment = ctx.github.post(_comments(case), {"body": reply})
    return {"comment_id": comment["id"], "url": comment.get("html_url")}


def found(ctx: Context, key: str, entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """Returns the comment id and URL of the answer to `key` that `send` posted, when the issue
    holds it, or None."""
    sending = {"listing": _comments(entry), "marker": once.marker("chat", key)}
    comment = once.landed(ctx, sending)
    return (
        None if comment is None else {"comment_id": comment["id"], "url": comment.get("html_url")}
    )

"""Questions put to the bot in a Discussion: a mention, a later message by the same person before
the bot has answered it, or any message in a Discussion the bot opened. Discussions are polled once
a tick, with their comments."""

from collections.abc import Collection, Sequence
from typing import Any

from oakagent import signature
from oakagent.basis import clock, identity, log
from oakagent.basis.github import APIError
from oakagent.chat import mode
from oakagent.chat.answer import Case
from oakagent.review.context import Context
from oakagent.threads import mentions
from oakagent.threads.answers import MENTION_CONTEXT, login, said, spoken

# A page holds at most 25 Discussions x the newest 100 comments x their newest 50 replies, inside
# GitHub's node limit. A mention past those caps is not seen.
RECENT = """query($owner:String!,$name:String!,$cursor:String){
  repository(owner:$owner,name:$name){
    discussions(first:25,after:$cursor,orderBy:{field:UPDATED_AT,direction:DESC}){
      pageInfo{hasNextPage endCursor}
      nodes{id number url body createdAt updatedAt author{login} category{name}
        comments(last:100){totalCount nodes{id body createdAt author{login}
          replies(last:50){totalCount nodes{id body createdAt author{login}}}}}}}}}"""
FIND = """query($owner:String!,$name:String!,$n:Int!){
  repository(owner:$owner,name:$name){discussion(number:$n){id}}}"""
REPLY = """mutation($discussion:ID!,$body:String!,$replyTo:ID){
  addDiscussionComment(input:{discussionId:$discussion,body:$body,replyToId:$replyTo}){
    comment{id url}}}"""


def graphql(ctx: Context, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    """Returns the data GitHub answers a GraphQL document with. Raises `APIError` with the errors
    GitHub names, in its own words, or when it answers no data."""
    data = ctx.github.post("/graphql", {"query": query, "variables": variables})
    if isinstance(data, dict) and isinstance(failed := data.get("errors"), list) and failed:
        said = "; ".join(str(e.get("message")) for e in failed if isinstance(e, dict))
        raise APIError(f"GraphQL Discussions failed: {said}")
    if not isinstance(data, dict) or data.get("errors") or not isinstance(data.get("data"), dict):
        raise APIError("GraphQL Discussions failed")
    return data["data"]


def _message(node: dict[str, Any], reply_to: str | None) -> dict[str, Any]:
    author = login(node.get("author"))
    return {k: node.get(k) for k in ("id", "body", "createdAt")} | {
        "author": author,
        "replyTo": reply_to,
    }


def recent(
    ctx: Context, repo: str, since: str, opened: Collection[str] = ()
) -> list[dict[str, Any]]:
    """Returns the Discussions of `repo` updated since `since` that are in `chat.categories` or
    whose node id is in `opened`, newest first, each with its comments and replies flattened oldest
    first."""
    categories = set(ctx.config.chat.categories)
    owner, name = repo.split("/")
    cursor: str | None = None
    found: list[dict[str, Any]] = []
    capped = False
    while True:
        data = graphql(ctx, RECENT, {"owner": owner, "name": name, "cursor": cursor})
        try:
            page = data["repository"]["discussions"]
            for node in page["nodes"]:
                if clock.parse(node["updatedAt"]) < clock.parse(since):
                    return found
                named = (node.get("category") or {}).get("name") in categories
                if not named and node["id"] not in opened:
                    continue
                threads = [node["comments"], *(c["replies"] for c in node["comments"]["nodes"])]
                if not capped and any(t["totalCount"] > len(t["nodes"]) for t in threads):
                    capped = True
                    log.info(f"chat: {repo}#{node['number']} has more comments than are read")
                comments = [
                    message
                    for comment in node["comments"]["nodes"]
                    for message in [
                        _message(comment, None),
                        *(_message(r, comment["id"]) for r in comment["replies"]["nodes"]),
                    ]
                ]
                found.append(
                    _message(node, None)
                    | {"repo": repo, "number": node["number"], "url": node["url"]}
                    | {"comments": sorted(comments, key=lambda m: m["createdAt"] or "")}
                )
            if not page["pageInfo"]["hasNextPage"]:
                return found
            following = page["pageInfo"]["endCursor"]
        except (KeyError, TypeError) as error:
            raise APIError("incomplete GraphQL Discussions") from error
        if not following or following == cursor:
            raise APIError("invalid GraphQL pagination cursor")
        cursor = following


def cases(
    ctx: Context,
    items: Sequence[dict[str, Any]],
    trusted: Collection[str],
    taken: Collection[str],
    opened: Collection[str] = (),
) -> list[Case]:
    """Returns the messages by trusted people that mention the bot, or follow their own earlier
    mention in the same Discussion with no answer from the bot after them. In a Discussion whose
    node id is in `opened`, every message by a trusted person is a case. Each case's context is
    the polled thread."""
    bot = ctx.config.identity.login
    pattern = mentions.named(bot)
    found = []
    for item in items:
        messages = [item, *item["comments"]]
        called: set[str] = set()
        for at, message in enumerate(messages):
            author, body = message["author"], spoken(message["body"])
            mentioned = bool(pattern.search(body))
            follows = author in called and not any(m["author"] == bot for m in messages[at + 1 :])
            if mentioned:
                called.add(author)
            key = f"{item['repo']}:discussion:{message['id']}"
            asked = mentioned or follows or item["id"] in opened
            if author not in trusted or key in taken or not asked:
                continue
            before = [said(m["id"], m["author"], m["body"], m["createdAt"]) for m in messages[:at]]
            modes = ctx.config.chat.modes
            chosen, question = mode(pattern.sub("", body).strip(), modes)
            found.append(
                Case(
                    key=key,
                    repo=item["repo"],
                    number=item["number"],
                    where="discussion",
                    author=author,
                    at=message["createdAt"],
                    question=question,
                    mode=chosen,
                    messages=before[-MENTION_CONTEXT:],
                    reply_to=None if message is item else message["replyTo"] or message["id"],
                )
            )
    return found


def thread(ctx: Context, case: Case) -> list[dict[str, Any]]:
    """Returns the polled messages before the case's message, with no further request."""
    return case["messages"]


def send(ctx: Context, case: Case, body: str) -> dict[str, Any]:
    """Replies to the case as the bot, after checking the token belongs to it, and returns the
    comment id and URL. Raises `APIError` when GitHub returns an incomplete GraphQL response."""
    identity.verify(ctx.identity, ctx.github)
    owner, name = case["repo"].split("/")
    found = graphql(ctx, FIND, {"owner": owner, "name": name, "n": case["number"]})
    reply = f"@{case['author']} {body}\n\n{signature.footer(config=ctx.config)}"
    try:
        discussion = found["repository"]["discussion"]["id"]
        variables = {"discussion": discussion, "body": reply, "replyTo": case["reply_to"]}
        comment = graphql(ctx, REPLY, variables)["addDiscussionComment"]["comment"]
        return {"comment_id": comment["id"], "url": comment.get("url")}
    except (KeyError, TypeError) as error:
        raise APIError("incomplete GraphQL Discussions") from error

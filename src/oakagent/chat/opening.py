"""The Discussion the bot opens from a text an operator wrote, at most once under each name.

Each opening is recorded in the `openings` document before it is posted, with a hidden marker in
its body, so one whose answer was lost is found again on GitHub rather than opened twice. It is
posted only when `opening.run` is live in a live run; otherwise the record holds what would be
posted. A posted opening is never edited."""

import re
from collections.abc import Mapping
from typing import Any

from oakagent import signature
from oakagent.basis import clock, errors, identity, once, text
from oakagent.basis.github import APIError
from oakagent.basis.store import Store
from oakagent.chat.discussions import graphql
from oakagent.config import Mode, Running
from oakagent.review.context import Context

DOCUMENT = "openings"
REPOSITORY = """query($owner:String!,$name:String!){
  repository(owner:$owner,name:$name){id discussionCategories(first:25){nodes{id name}}}}"""
CREATE = """mutation($repository:ID!,$category:ID!,$title:String!,$body:String!){
  createDiscussion(input:{repositoryId:$repository,categoryId:$category,title:$title,body:$body}){
    discussion{id number url}}}"""
LISTED = """query($owner:String!,$name:String!,$cursor:String){
  repository(owner:$owner,name:$name){
    discussions(first:100,after:$cursor,orderBy:{field:CREATED_AT,direction:DESC}){
      pageInfo{hasNextPage endCursor}
      nodes{id number url body author{login}}}}}"""
MENTION = re.compile(r"(?<![\w-])@[A-Za-z0-9]")


def opened(store: Store) -> set[str]:
    """Returns the node ids of the Discussions the bot opened."""
    entries = store.document(DOCUMENT).read({})
    return {e["id"] for e in entries.values() if e.get("verdict") == "posted"}


def landed(ctx: Context, entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """Returns the bot's Discussion in the entry's repository that carries the entry's marker, if
    GitHub has it."""
    bot = ctx.config.identity.login
    owner, name = entry["repo"].split("/")
    cursor: str | None = None
    while True:
        data = graphql(ctx, LISTED, {"owner": owner, "name": name, "cursor": cursor})
        try:
            page = data["repository"]["discussions"]
            for node in page["nodes"]:
                author = (node.get("author") or {}).get("login")
                if entry["marker"] in (node.get("body") or "") and author == bot:
                    return {"id": node["id"], "number": node["number"], "url": node["url"]}
            if not page["pageInfo"]["hasNextPage"]:
                return None
            following = page["pageInfo"]["endCursor"]
        except (KeyError, TypeError) as error:
            raise APIError("incomplete GraphQL Discussions") from error
        if not following or following == cursor:
            raise APIError("invalid GraphQL pagination cursor")
        cursor = following


def _place(ctx: Context, repo: str, category: str) -> tuple[str, str]:
    """Returns the node ids of `repo` and of its Discussion category named `category`."""
    owner, name = repo.split("/")
    found = graphql(ctx, REPOSITORY, {"owner": owner, "name": name})
    try:
        repository = found["repository"]["id"]
        categories = {
            c["name"]: c["id"] for c in found["repository"]["discussionCategories"]["nodes"]
        }
    except (KeyError, TypeError) as error:
        raise APIError("incomplete GraphQL Discussions") from error
    if category not in categories:
        has = ", ".join(sorted(categories)) or "none"
        raise errors.Error(f"{repo} has no Discussion category {category!r}; it has: {has}")
    return repository, categories[category]


def open(
    ctx: Context, name: str, title: str, written: str, *, mentions: bool = False
) -> dict[str, Any]:
    """Opens the Discussion `name` with `title` and the text `written`, at most once, and returns
    its record: `posted` with its URL, or `recorded` with the body that would be posted when
    `opening.run` or the run is not live. A name already posted returns its record and posts
    nothing.

    Raises `Error` when the title or the text is empty, when either mentions someone and
    `mentions` is false, when the repository lacks the category, and when the name was posted
    with another title or text, since a posted opening is not edited."""
    settings = ctx.config.opening
    if settings.run is Running.OFF:
        raise errors.ConfigError("opening.run is off")
    if not settings.repo:
        raise errors.ConfigError("opening.repo names no repository")
    title, written = title.strip(), written.strip()
    if not title or not written:
        raise errors.Error("an opening needs a title and a body")
    if not mentions and (MENTION.search(title) or MENTION.search(written)):
        raise errors.Error(
            "the opening mentions someone, which notifies them; "
            "it is posted only with mentions allowed"
        )
    repo = settings.repo
    tag = once.marker("opening", f"{repo}:{name}")
    entry: dict[str, Any] = {
        "repo": repo,
        "category": settings.category,
        "title": title,
        "body": f"{written}\n\n{signature.footer(config=ctx.config)}\n{tag}",
        "digest": text.digest({"title": title, "body": written}),
        "marker": tag,
        "verdict": "recorded",
        "at": clock.now(),
        "id": None,
        "number": None,
        "url": None,
    }
    document = ctx.store.document(DOCUMENT)

    def save(value: dict[str, Any]) -> dict[str, Any]:
        with document.mutate({}) as saved:
            saved[name] = value
        return value

    with ctx.store.lock("checks/openings", timeout=10):
        previous = document.read({}).get(name)
        if previous and previous["verdict"] == "sending" and (found := landed(ctx, previous)):
            # GitHub took the post though its answer was lost.
            previous = save(previous | found | {"verdict": "posted"})
        if previous and previous["verdict"] == "posted":
            if previous["digest"] != entry["digest"]:
                raise errors.Error(
                    f"the opening {name} differs from what was posted at {previous['url']}; "
                    "a posted opening is not edited"
                )
            return previous
        if settings.run is not Running.LIVE or ctx.mode is not Mode.LIVE:
            return save(entry)
        identity.verify(ctx.identity, ctx.github)
        repository, category = _place(ctx, repo, settings.category)
        # The entry is saved before the post, so a post whose answer is lost is looked for by its
        # marker on the next run.
        save(entry | {"verdict": "sending"})
        variables = {
            "repository": repository,
            "category": category,
            "title": title,
            "body": entry["body"],
        }
        try:
            made = graphql(ctx, CREATE, variables)["createDiscussion"]["discussion"]
            posted = {"id": made["id"], "number": made["number"], "url": made["url"]}
        except (KeyError, TypeError) as error:
            raise APIError("incomplete GraphQL Discussions") from error
        return save(entry | posted | {"verdict": "posted"})


def shown(entry: Mapping[str, Any]) -> str:
    """Returns what the command prints for an opening: its URL once posted, else the title and
    body that would be posted."""
    if entry["verdict"] == "posted":
        return entry["url"]
    return f"recorded (dry)\n\n{entry['title']}\n\n{entry['body']}"

"""Closed pull requests the ledger never saw, found through search and read like the tick's."""

import itertools
from urllib.parse import quote

from oakagent.basis import identity, log
from oakagent.feedback import harvest
from oakagent.feedback.outcomes import read_outcomes
from oakagent.review.pipeline import Pipeline


def closed(pipeline: Pipeline, since: str | None = None) -> list[str]:
    """Returns every closed pull request the bot commented on or reviewed in the reviewed
    repositories, from authors the queue admits, closed on `since` or later when given."""
    ctx = pipeline.ctx
    settings = ctx.config.github
    who = ctx.config.identity.login
    repositories = set(pipeline.repositories())
    keys: dict[str, None] = {}
    # A pull request with only review comments may not count the bot as a commenter.
    for role, scope in itertools.product(("commenter", "reviewed-by"), pipeline.scopes()):
        terms = [scope, "is:pr", "is:closed", f"{role}:{who}"]
        if since:
            terms.append(f"closed:>={since}")
        for item in ctx.github.pages(
            f"/search/issues?q={quote(' '.join(terms), safe='')}", "items"
        ):
            repo = "/".join(item["repository_url"].split("/")[-2:])
            key = f"{repo}#{item['number']}"
            login = identity.author(item)
            if (
                repo in repositories
                and key not in settings.skip_prs
                and login not in settings.skip_authors
            ):
                keys[key] = None
    return list(keys)


def backfill(
    pipeline: Pipeline, *, since: str | None = None, limit: int | None = None
) -> dict[str, str]:
    """Harvests and settles the closed pull requests the ledger never saw, then reads the fate of
    every closed comment whose line changed. It only reads from GitHub."""
    ctx = pipeline.ctx
    keys = closed(pipeline, since)
    stats = harvest.harvest(ctx, keys)
    log.info(f"backfill: {len(keys)} closed PRs; {stats['updated']} refreshed")
    return read_outcomes(ctx, limit)

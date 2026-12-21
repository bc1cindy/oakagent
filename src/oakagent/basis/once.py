"""Posts to GitHub made at most once, and found again after an answer that was lost.

An outbox holds a post before it is made, with a hidden marker its body carries and the listing
the post shows up in. A caller saves the outbox as tried before posting, so after a crash or a
lost answer the next attempt first looks for the marker and makes no second post when it finds
one. GitHub can list a post some time after taking it, so a post not found is made again only
once `never_made` settles it.
"""

import datetime as dt
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

from oakagent.basis import clock, errors, github, identity, log, text
from oakagent.basis.github import APIError, Delivery

# A post whose answer was lost counts as never made only once it was tried this long ago and two
# looks this far apart both missed it.
UNSEEN_AGE = 600
MISSES_APART = 300


class Unlisted(errors.Error):
    """An earlier try of the outbox is not listed, and is too recent to count as never made. The
    outbox is left for a later tick."""


def never_made(tried: str | None, misses: Sequence[str]) -> bool:
    """Returns whether a post not found settles as never made: it was tried at least `UNSEEN_AGE`
    ago, or at a time not recorded, and an earlier look, at least `MISSES_APART` ago, missed it
    too. A single look never settles it, since a post made twice says everything twice."""
    now = time.time()
    return (tried is None or _seconds(tried) <= now - UNSEEN_AGE) and any(
        _seconds(m) <= now - MISSES_APART for m in misses
    )


def _seconds(moment: str) -> float:
    return dt.datetime.fromisoformat(moment).timestamp()


class Poster(Protocol):
    """Where a post is made: the client and the account it acts as."""

    @property
    def github(self) -> github.Client: ...

    @property
    def identity(self) -> identity.Identity: ...


def marker(kind: str, key: str) -> str:
    """Returns a hidden tag that finds a post of `key` again."""
    return f"<!-- oakagent:{kind} {text.digest(key)} -->"


def carries(body: str | None, kind: str) -> bool:
    """Returns whether a post's body carries a tag `marker` made for `kind`."""
    return f"<!-- oakagent:{kind} " in (body or "")


def outbox(path: str, payload: Mapping[str, Any], listing: str, tag: str) -> dict[str, Any]:
    """Returns an outbox for a post to `path` whose body carries `tag`, found again under
    `listing`."""
    return {"path": path, "payload": dict(payload), "listing": listing, "marker": tag}


def landed(ctx: Poster, sending: Mapping[str, Any]) -> dict | None:
    """Returns the bot's post that carries the outbox's marker, if GitHub has it."""
    return next(
        (
            c
            for c in ctx.github.pages(sending["listing"])
            if sending["marker"] in (c.get("body") or "") and identity.is_self(c, ctx.identity)
        ),
        None,
    )


def unsettled(sending: dict[str, Any]) -> bool:
    """Returns whether the tried outbox `sending`, not found on a look, may still be listed later,
    and then records this miss in it for the caller to save. An outbox never tried was never
    posted, so it is settled."""
    tried = sending.get("tried")
    misses = sending.get("misses", [])
    # An outbox written before the time of a try was kept records the try as `True`.
    if not tried or never_made(tried if isinstance(tried, str) else None, misses):
        return False
    sending["misses"] = [*misses, clock.now()]
    return True


def deliver(ctx: Poster, sending: dict[str, Any], save: Callable[[], object]) -> dict | None:
    """Posts the `sending` outbox. The outbox is saved as tried before the post. An outbox tried
    before is first looked for by its marker, since GitHub may have taken the post though its
    answer was lost: a post found is not made again, and one not found is made again only once
    `never_made` settles it; until then this raises `Unlisted`. Returns None when GitHub refused
    the post for good; any other failure raises and leaves the outbox for the next tick."""
    if sending.get("tried"):
        if found := landed(ctx, sending):
            return found
        if unsettled(sending):
            save()
            raise Unlisted(f"an earlier try is not listed yet: {sending['path']}")
    sending.update(tried=clock.now(), misses=[])
    save()
    try:
        return ctx.github.post(sending["path"], sending["payload"])
    except APIError as error:
        if error.delivery is not Delivery.REJECTED:
            raise
        log.info(f"refused: {sending['path']}: {error}")
        return None

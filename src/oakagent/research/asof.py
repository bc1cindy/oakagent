"""A review of one head that reads the pull request's discussion as it stood at a moment, to
compare with a reviewer that read it then. It is research only: it changes no recipe and posts
nothing."""

import dataclasses
import datetime as dt
import re
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import clock, disk, errors, github
from oakagent.config import Mode
from oakagent.review import coverage
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline
from oakagent.snapshot import Snapshot

DISCUSSION = re.compile(r"/repos/[^/]+/[^/]+/(pulls/\d+/(comments|reviews)|issues/\d+/comments)")
PR = re.compile(r"/repos/[^/]+/[^/]+/pulls/\d+")
PULL = re.compile(r"/repos/(?P<repo>[^/]+/[^/]+)/pulls/\d+/(commits|files)")
ROUNDS = 6


def moment(value: str) -> dt.datetime:
    """Parses an ISO 8601 cutoff. A time without a zone is refused, since it would compare against
    GitHub's UTC stamps by guess."""
    when = dt.datetime.fromisoformat(value)
    if when.tzinfo is None:
        raise errors.Error(f"a cutoff needs a time zone: {value}")
    return when


def written(item: Mapping[str, Any]) -> dt.datetime | None:
    """Returns when a comment or review was written, or `None` when GitHub gives no time."""
    value = item.get("created_at") or item.get("submitted_at")
    return moment(value) if isinstance(value, str) else None


@dataclasses.dataclass(frozen=True)
class AsOf:
    """A view of the pull request whose discussion lists leave out the comments written at or after
    `cutoff`. Every other read is unchanged."""

    inner: github.Client
    cutoff: dt.datetime
    hidden: dict[tuple[str, Any], dict[str, Any]] = dataclasses.field(default_factory=dict)
    edited: set[int] = dataclasses.field(default_factory=set)
    # A past head and its base make the pull request read as it stood there: its commits and
    # files are the ones GitHub compares between the two.
    pinned: tuple[str, str] | None = None
    # Comments added to a discussion list, by its path, as if written before the cutoff.
    planted: Mapping[str, list[dict[str, Any]]] = dataclasses.field(default_factory=dict)
    # A paragraph added to the end of the pull request's description.
    described: str = ""

    def _compared(self, path: str) -> str | None:
        if self.pinned and (found := PULL.fullmatch(urllib.parse.urlsplit(path).path.rstrip("/"))):
            return f"/repos/{found['repo']}/compare/{self.pinned[1]}...{self.pinned[0]}"
        return None

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        """Lists `path`, leaving out discussion items written at or after `cutoff` and recording
        them in `hidden`. A kept item edited after `cutoff` is recorded in `edited`, since its body
        is the later one. With `pinned`, commits and files come from the comparison of base and
        head."""
        if (compared := self._compared(path)) and path.rstrip("/").endswith(("/commits", "/files")):
            return self.inner.get(compared)[path.rstrip("/").rsplit("/", 1)[1]]
        items = self.inner.pages(path, field)
        if not DISCUSSION.fullmatch(urllib.parse.urlsplit(path).path.rstrip("/")):
            return items
        kept = []
        for item in items:
            when = written(item)
            if when is not None and when >= self.cutoff:
                where = urllib.parse.urlsplit(path).path
                self.hidden[where, item.get("id")] = {
                    "path": where,
                    "id": item.get("id"),
                    "author": (item.get("user") or {}).get("login"),
                    "at": when.isoformat(),
                }
                continue
            changed = item.get("updated_at")
            if isinstance(changed, str) and moment(changed) >= self.cutoff:
                self.edited.add(item.get("id"))
            kept.append(item)
        return kept + self.planted.get(urllib.parse.urlsplit(path).path.rstrip("/"), [])

    def get(self, path: str) -> Any:
        """Reads `path`. With `pinned`, the pull request reads as open at the pinned head and
        base; with `described`, its description ends with that paragraph."""
        value = self.inner.get(path)
        if not PR.fullmatch(urllib.parse.urlsplit(path).path.rstrip("/")):
            return value
        if self.pinned:
            head, base = self.pinned
            value = {
                **value,
                "state": "open",
                "head": {**value["head"], "sha": head},
                "base": {**value["base"], "sha": base},
            }
        if self.described:
            value = {**value, "body": f"{value.get('body') or ''}\n\n{self.described}".lstrip()}
        return value

    def post(self, path: str, data: Any) -> Any:
        """Passes the post to the wrapped client unchanged."""
        return self.inner.post(path, data)

    def request(self, path: str, method: str = "GET", data: Any = None) -> Any:
        """Passes the request to the wrapped client unchanged."""
        return self.inner.request(path, method, data)

    def threads(self, repo: str, number: int) -> list[Any]:
        """Returns the review threads unfiltered, as the wrapped client gives them."""
        return self.inner.threads(repo, number)

    def resolve(self, thread: str) -> None:
        """Passes the resolution to the wrapped client unchanged."""
        self.inner.resolve(thread)

    def record(self, method: str, path: str, data: Any, outcome: str) -> None:
        """Passes the record to the wrapped client unchanged."""
        self.inner.record(method, path, data, outcome)

    def within(self, deadline: clock.Deadline) -> "AsOf":
        """Returns the same view over a client bound to `deadline`, sharing `hidden` and
        `edited`."""
        return dataclasses.replace(self, inner=self.inner.within(deadline))


def review(
    ctx: Context,
    repo: str,
    number: int,
    head: str,
    cutoff: str,
    *,
    force: bool = False,
    base: str | None = None,
    fresh: bool = False,
    planted: Mapping[str, list[dict[str, Any]]] | None = None,
    described: str = "",
) -> dict[str, Any]:
    """Reviews `repo#number` at `head` as of `cutoff`, finishing a cut review's chunks. Each run
    records the comments the view hid in its `as-of.json`. A head the configuration skips for its
    author, its repository's visibility or a listing is reviewed only with `force`, as by
    `run-one`. `fresh` starts over a head this home reviewed already; `planted` adds comments to
    the discussion the review reads, and `described` a paragraph to its description."""
    if ctx.mode is not Mode.DRY:
        raise errors.Error("an as-of review runs only in dry mode")
    view = AsOf(
        ctx.github,
        moment(cutoff),
        pinned=(head, base) if base else None,
        planted=planted or {},
        described=described,
    )
    seen = dataclasses.replace(ctx, github=view)
    pr = view.get(f"/repos/{repo}/pulls/{number}")
    if pr.get("state") != "open" or pr["head"]["sha"] != head:
        return {"result": "moved", "head": pr["head"]["sha"], "state": pr.get("state")}
    pipeline, snapshot = Pipeline(seen), Snapshot.from_pr(pr)
    outcomes, runs = [], []
    for _ in range(ROUNDS):
        outcome = pipeline.review(repo, number, waive=force, fresh=fresh and not outcomes)
        outcomes.append(outcome.value)
        entry = seen.ledger.entry(snapshot.key)
        folder = entry.get("run_dir")
        if folder and entry.get("head_sha") == head and folder not in runs:
            runs.append(folder)
            disk.write(
                Path(folder) / "as-of.json",
                {
                    "cutoff": cutoff,
                    "head": head,
                    "outcome": outcome.value,
                    "hidden": list(view.hidden.values()),
                    "edited_after_cutoff": sorted(i for i in view.edited if i is not None),
                },
            )
        if not coverage.owed(seen, snapshot):
            break
    return {"result": outcomes[-1], "outcomes": outcomes, "runs": runs, "hidden": len(view.hidden)}

"""The posts of the dismissed findings a review decided on proof: a blocking one as a finding, a
noted one as a note that holds no ACK. Each goes once per finding and head: the outbox is kept in
the run's `defer.json` before it is sent, so a post whose answer was lost is found again by its
marker. A finding the bot already said on the pull request, at any head, is not said again."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import ledger, signature
from oakagent.basis import clock, disk, identity, once, text
from oakagent.basis.markdown import code, inline
from oakagent.checks import acks, sweep
from oakagent.checks.service import Phase, Service, at
from oakagent.config import Config, Mode, Running
from oakagent.memory.privacy import Private
from oakagent.review import defer, publish, repro
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline
from oakagent.snapshot import Snapshot

LEAKS = "reproduces private corpus text"


def shown(config: Config, outcome: Mapping[str, Any], head: str) -> str:
    """Returns the comment a deferred finding is posted as: a noted one led by why it holds
    nothing and when that changes, an intended one closed by the line it disagrees with."""
    said = publish.rendered(outcome["finding"])
    if outcome["outcome"] == defer.NOTED:
        said = (
            f"Not blocking: real, but unreachable now ({inline(outcome['proof'])}). It becomes "
            f"live with {inline(outcome['live_when'])}.\n\n{said}"
        )
    elif other := outcome.get("other"):
        said += (
            f"\n\nThis was called intended, but {code(other)} says otherwise: which should change?"
        )
    return f"{said}\n\n{signature.footer(head[:7], config=config)}"


def earlier(ctx: Context, snapshot: Snapshot, finding: Mapping[str, Any]) -> dict | None:
    """Returns the bot's comment on the pull request that already says `finding`, or None: in the
    conversation, or on the finding's file."""
    base = f"/repos/{snapshot.repo}"
    # A finding GitHub refused on its file went to the conversation, so it is looked for there too.
    said = ctx.github.pages(f"{base}/issues/{snapshot.number}/comments")
    if finding.get("scope") != "pr":
        inline = ctx.github.pages(f"{base}/pulls/{snapshot.number}/comments")
        said = [c for c in inline if c.get("path") == finding.get("path")] + said
    return next(
        (
            c
            for c in said
            if publish.said_by_us(ctx, c)
            and text.similar(repro.without(c.get("body")), finding["body"])
        ),
        None,
    )


def outbox(snapshot: Snapshot, finding: Mapping[str, Any], body: str, tag: str) -> dict:
    """Returns the outbox of a finding's comment: on its line, on its whole file for one no line
    carries, or in the conversation for one on the whole pull request. A comment on a line or a
    file opens a thread its readers answer in."""
    base = f"/repos/{snapshot.repo}"
    if finding.get("scope") == "pr" or not finding.get("path"):
        path = f"{base}/issues/{snapshot.number}/comments"
        return once.outbox(path, {"body": f"{body}\n{tag}"}, path, tag)
    path = f"{base}/pulls/{snapshot.number}/comments"
    payload: dict[str, Any] = {"body": f"{body}\n{tag}", "commit_id": snapshot.head}
    if finding.get(defer.WHOLE_FILE) or not finding.get("line"):
        payload |= {"path": finding["path"], "subject_type": "file"}
    else:
        payload |= {k: finding[k] for k in ("path", "line", "side") if k in finding}
    return once.outbox(path, payload, path, tag)


def unplaced(snapshot: Snapshot, finding: Mapping[str, Any], body: str, sending: dict) -> dict:
    """Returns the outbox to try after GitHub refused `sending`: a comment refused on its line goes
    on its whole file, and one refused on its file goes to the conversation with its path."""
    tag = sending["marker"]
    if "line" in sending["payload"]:
        return outbox(snapshot, {**finding, defer.WHOLE_FILE: True}, body, tag)
    said = f"{code(str(finding.get('path')))}\n\n{body}"
    return outbox(snapshot, {"scope": "pr"}, said, tag)


def post(ctx: Context, snapshot: Snapshot, root: Path, secret: Private | None) -> int:
    """Posts the deferred findings of the live record at `root` not posted yet, and returns how
    many went out. Each post is recorded in the record as it lands."""
    record = defer.live(root)
    if record is None:
        return 0
    posts: dict[str, Any] = record.setdefault("posts", {})
    sending: dict[str, Any] = record.setdefault("sending", {})

    def save() -> None:
        disk.write(root / defer.RECORD, record)

    count = 0
    for outcome in record.get("outcomes", []):
        id, finding = outcome["id"], outcome["finding"]
        if outcome["outcome"] not in (defer.BLOCKING, defer.NOTED) or id in posts:
            continue
        if outcome["outcome"] == defer.NOTED and not ctx.config.ackloop.post_notes:
            # The finding is real and unreachable now: it stays in the record, and the ACK
            # counts it.
            posts[id] = {"withheld": defer.NOTES_OFF}
            save()
            continue
        body = shown(ctx.config, outcome, snapshot.head)
        if id not in sending:
            if secret and secret.leaks(body):
                posts[id] = {"withheld": LEAKS}
                save()
                continue
            if said := earlier(ctx, snapshot, finding):
                posts[id] = {"comment_id": said["id"], "url": said.get("html_url"), "repeats": True}
                save()
                continue
            tag = once.marker("defer", f"{snapshot.key}@{snapshot.head}:{id}")
            sending[id] = outbox(snapshot, finding, body, tag)
        identity.verify(ctx.identity, ctx.github)
        comment = once.deliver(ctx, sending[id], save)
        while comment is None and "path" in sending[id]["payload"]:
            sending[id] = unplaced(snapshot, finding, body, sending[id])
            comment = once.deliver(ctx, sending[id], save)
        del sending[id]
        posts[id] = (
            {"comment_id": comment["id"], "url": comment.get("html_url"), "at": clock.now()}
            if comment
            else {"refused": clock.now()}
        )
        save()
        count += bool(comment)
    return count


def run(pipeline: Pipeline, queue: Sequence[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Posts the deferred findings of each reviewed head in the queue, with `ackloop.run` live."""
    ctx = pipeline.ctx
    if ctx.config.ackloop.run is not Running.LIVE or ctx.mode is Mode.DRY:
        return []
    done = []
    with ctx.store.lock("checks/deferred", timeout=10):
        for pr in queue:
            snapshot = Snapshot.from_pr(pr)
            entry = ctx.ledger.entry(snapshot.key)
            root = ledger.reviewed_run(entry, snapshot.head)
            if root is None or identity.author(pr) in ctx.config.github.no_post_authors:
                continue
            runs = acks.covered(ctx, entry, snapshot.head) or [root]
            with sweep.attempted("deferred findings not posted", snapshot.key):
                if posted := sum(post(ctx, snapshot, r, pipeline.secret) for r in runs):
                    done.append((snapshot.key, {"head": snapshot.head, "posted": posted}))
    return done


def _line(key: str, entry: Mapping[str, Any]) -> str:
    return f"deferred findings posted: {at(key, entry)} ({entry['posted']})"


SERVICE = Service(
    "deferred findings", Phase.BEFORE, lambda pipeline, queue: run(pipeline, queue), _line
)

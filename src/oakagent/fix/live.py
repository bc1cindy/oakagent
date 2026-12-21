"""The live steps of a fix asked for outright as `@bot fix`, taken once its run ends with
`fix.run: live`. A ready change to an issue opens a draft pull request from a branch of the bot's
fork named for the change. A ready change to the bot's own pull request amends it, or goes on top
of it when the request asks for a commit of its own, and one to
anyone else's pull request is a reply with the change; each such reply also carries the answers
to the questions the request asked. A fork or push GitHub denies for good is not
tried again: the change goes in the reply instead, as a patch, or as the branch that holds it when
only the pull request is denied. So does one whose push or pull request failed `TRIES` times, and a
reply that failed as often is given up. A question, a tree that already
does the change, or a request given up gets one reply. Each step is written down before it is sent
and looked for before it is sent again, so nothing is pushed, opened or said twice."""

import dataclasses
import re
import shlex
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from itertools import accumulate
from pathlib import Path
from typing import Any

from oakagent import ledger, signature
from oakagent.basis import clock, diff, disk, errors, identity, log
from oakagent.basis.github import APIError, Delivery, credential
from oakagent.basis.markdown import code, inert, inline, led
from oakagent.basis.once import landed, marker, unsettled
from oakagent.basis.repository import Denied, Repository, Secret, read_patch
from oakagent.basis.store import Document
from oakagent.checks import sweep
from oakagent.fix import run
from oakagent.review.context import Context, clone
from oakagent.threads import answers

OPEN, AMEND, SUGGEST, REPLY = "open", "amend", "suggest", "reply"
DESCRIBED = run.DESCRIBED
PLANNED, DONE, REFUSED, ABANDONED = "planned", "done", "refused", "abandoned"
# A change whose push or pull request was denied, sent in the reply instead.
DELIVERED = "delivered"
# The kinds of message said in an inline thread. A reply to one goes under the thread's first
# comment.
INLINE = ("thread", "inline")
FORK_TRIES = 10
FORK_PAUSE = 6.0
# The tries a failing step gets, each after a longer wait, up to a day: about four days in all.
TRIES = 8
# The most of a patch a reply carries, well within what a GitHub comment holds.
PATCH_CHARS = 50_000

Save = Callable[[], None]


class Refused(errors.Error):
    """A write GitHub turned away for good, or a push that would carry a credential. The steps end
    without another try."""


def when(item: Mapping[str, Any]) -> str:
    """Returns the comment's `created_at`, empty when missing, as a key that sorts in time."""
    return item.get("created_at") or ""


def spoken(item: Mapping[str, Any], body: str | None = None) -> dict[str, Any]:
    """Returns a GitHub comment as a conversation message, with `body` in place of its own text
    when given."""
    text = item.get("body") if body is None else body
    return answers.said(item["id"], answers.login(item.get("user")), text, item.get("created_at"))


def locate(ctx: Context, case: run.Case) -> run.Case:
    """Returns the request with the thread it was said in, since the criteria are written from
    that thread. An inline request gets its thread up to it, from the comment the thread hangs
    from. A review gets its inline comments."""
    base = f"/repos/{case.repo}/pulls/{case.number}"
    if case.source == "inline":
        comments = ctx.github.pages(f"{base}/comments")
        this = next((c for c in comments if str(c["id"]) == case.id), None)
        if this is None:
            return case
        root = str(this.get("in_reply_to_id") or this["id"])
        thread = [c for c in comments if root in (str(c["id"]), str(c.get("in_reply_to_id")))]
        upto = sorted((c for c in thread if when(c) <= when(this)), key=when)
        return dataclasses.replace(
            case, root=root, conversation={"messages": [spoken(c) for c in upto]}
        )
    if case.source == "review":
        notes = [
            spoken(c, f"{c.get('path')}:{c.get('line') or c.get('original_line')}: {c.get('body')}")
            for c in ctx.github.pages(f"{base}/reviews/{case.id}/comments")
        ]
        messages = [*case.conversation.get("messages", []), *notes]
        return dataclasses.replace(case, conversation={**case.conversation, "messages": messages})
    return case


def place_reply(
    ctx: Context, case: run.Case, pr: Mapping[str, Any] | None, head: str | None
) -> dict[str, Any]:
    """Returns where the reply goes: under the inline thread the request was said in, else in the
    conversation. An inline reply carries the lines a suggestion there replaces, but only while the
    pull request's head is the one the fix ran on."""
    repo, number = case.repo, case.number
    conversation = f"/repos/{repo}/issues/{number}/comments"
    if pr is None or case.source not in INLINE or not case.root:
        return {"path": conversation, "listing": conversation, "anchor": None}
    root = ctx.github.get(f"/repos/{repo}/pulls/comments/{case.root}")
    right = (root.get("side") or "RIGHT") == (root.get("start_side") or "RIGHT") == "RIGHT"
    anchor = (
        {
            "path": root["path"],
            "first": root.get("start_line") or root["line"],
            "last": root["line"],
        }
        if root.get("line") and right and pr["head"]["sha"] == head
        else None
    )
    return {
        "path": f"/repos/{repo}/pulls/{number}/comments/{case.root}/replies",
        "listing": f"/repos/{repo}/pulls/{number}/comments",
        "anchor": anchor,
    }


def plan(ctx: Context, case: run.Case, outcome: Mapping[str, Any]) -> dict[str, Any]:
    """Returns the steps the outcome takes, to be written down before anything is sent: the
    action, where its reply goes and, for a ready change, the branch it goes to."""
    issue = ctx.github.get(f"/repos/{case.repo}/issues/{case.number}")
    pr = (
        ctx.github.get(f"/repos/{case.repo}/pulls/{case.number}")
        if "pull_request" in issue
        else None
    )
    entry = {
        "state": PLANNED,
        "at": clock.now(),
        "repo": case.repo,
        "number": case.number,
        "run": outcome["run"],
        "head": outcome.get("head"),
        "reply": place_reply(ctx, case, pr, outcome.get("head")),
    }
    if outcome.get("decision") != run.WOULD_OPEN:
        return entry | {"action": REPLY, "text": describe(outcome)}
    if said := answered(outcome):
        entry["answers"] = said
    if pr is None:
        pull = disk.read(Path(outcome["run"]) / "draft.json")
        return entry | {"action": OPEN, "branch": pull["branch"], "pull": pull}
    if run.own(ctx, case, pr):
        fork, branch = pr["head"]["repo"]["full_name"], pr["head"]["ref"]
        return entry | {"action": AMEND, "fork": fork, "branch": branch}
    return entry | {"action": SUGGEST}


def describe(outcome: Mapping[str, Any]) -> str:
    """Returns the one reply to an outcome that changes nothing: a question, why the request was
    given up or the pull request not run, or the quoted lines that already do the change."""
    if outcome["decision"] == run.QUESTION:
        return led("A question before changing anything:", inert(outcome["question"]))
    if outcome["decision"] == run.NOT_READY:
        return (
            "Not changed: the bot could not finish a change that passes every check, and has given"
            " up. Asking again starts over."
        )
    if outcome["decision"] == run.CLOSED:
        return "Not changed: this is closed. Once it is open, asking again starts over."
    if outcome["decision"] == run.HELD:
        # What waits on the bot's own setup is said in a line, without its sandbox.
        if outcome.get("uncontained"):
            return (
                "Not changed yet: this pull request changes files that run when the project is"
                " built or tested, which the bot does not run yet. The request is taken up again"
                " once it can."
            )
        said = "Not changed: a fix builds and tests the pull request's code"
        unblock = f" {outcome['unblock']}." if outcome.get("unblock") else ""
        return inert(f"{said}, and {outcome['reason']}.{unblock}")
    if outcome["decision"] == run.UNJUDGED:
        return (
            "Not changed: the bot acts on a change only after a second checker judged it, and"
            " that checker reads no pull request whose author the bot is not set to trust."
        )
    quotes = [f"- {code(d['evidence'])}: {code(d['quote'])}" for d in outcome.get("done", [])]
    return "\n".join([f"Nothing to change: {outcome['reason']}.", *quotes])


def proof(outcome: Mapping[str, Any]) -> str:
    """Returns the proof of the change's guard: its check, which fails without the rest of the
    change and passes with it, then the lines its failure printed. Empty without a proven
    guard."""
    held = outcome.get("guard") or {}
    if not (held.get("whole") is True and held.get("alone") is False):
        return ""
    found = (c["verify"] for c in outcome.get("criteria", []) if c["id"] == held["criterion"])
    check = next(found, None)
    if check is None:
        return ""
    named = f"$ {shlex.join(check['argv'])}" if check["kind"] == "command" else check["test"]
    said = f"{code(named)} fails without the rest of the change and passes with it"
    lines = held.get("failing", "").splitlines()
    return f"{said}:\n\n{fenced('text', lines)}" if lines else f"{said}."


def answered(outcome: Mapping[str, Any]) -> str:
    """Returns the proof of the change's guard, then the answers to the questions the request
    asked, each under the words that asked it with the lines and output it cites, then the one
    question the run left open. A run from before asks has none."""
    quotes = {a["id"]: a.get("quote") for a in outcome.get("asks", [])}
    parts = [shown] if (shown := proof(outcome)) else []
    for answer in outcome.get("answers", []):
        asked = quotes.get(answer["ask"])
        lines = [f"> {inline(asked)}"] if asked else []
        lines.append(inert(answer["says"]))
        for item in answer["evidence"]:
            where = item.get("evidence") or f"$ {shlex.join(item['argv'])}"
            lines.append(f"- {code(where)}: {code(item['quote'])}")
        parts.append("\n".join(lines))
    if left := outcome.get("open_question"):
        parts.append(inert(left))
    return "\n\n".join(parts)


def unfinished(entry: Mapping[str, Any]) -> bool:
    """Returns whether the fix has live steps planned and not yet done or refused."""
    return (entry.get("live") or {}).get("state") == PLANNED


def waiting(entry: Mapping[str, Any]) -> bool:
    """Returns whether the fix's last live step failed and is not due for another try."""
    return not sweep.due((entry.get("live") or {}).get("failing"))


def act(ctx: Context, document: Document, name: str) -> None:
    """Takes the live steps of the fix recorded under `name` from where they stopped; a step
    refused for good ends them, a denied push sends the change in the reply, and any other
    failure leaves them for a later run, at most `TRIES` times."""
    step = document.read({})[name]["live"]

    def save() -> None:
        with document.mutate({}) as latest:
            latest[name]["live"] = step

    if step["state"] != PLANNED:
        return
    identity.verify(ctx.identity, ctx.github)
    try:
        text = handed(ctx, step, save)
        if text is not None and step.get("answers"):
            text = f"{text}\n\n{step['answers']}"
        said = None if text is None else send_reply(ctx, step, save, name, text)
        if said is not None:
            step["reply"]["url"] = said.get("html_url")
            step["state"] = DELIVERED if "denied" in step else DONE
    except Refused as error:
        log.info(f"fix refused: {name}: {error}")
        step |= {"state": REFUSED, "reason": str(error)}
    except (errors.Expired, *errors.OPERATIONAL) as error:
        if not ctx.deadline.stopped:
            failed(ctx, step, name, error)
            save()
        raise
    save()


def failed(ctx: Context, step: dict[str, Any], name: str, error: Exception) -> None:
    """Records one more failure of the step, and after `TRIES` stops trying it: a change not
    delivered yet goes in the reply, and a reply is given up."""
    step["failing"] = sweep.failure(step.get("failing"), ctx.config.tick.interval_secs)
    if step["failing"]["failures"] < TRIES:
        return
    log.info(f"fix step given up after {TRIES} tries: {name}: {error}")
    delivery = {OPEN: "pr", AMEND: "pushed"}.get(step["action"])
    if delivery and delivery not in step and "denied" not in step:
        step["denied"] = (
            "the bot could not open a pull request"
            if step.get("pushed")
            else f"the push failed {TRIES} times"
        )
        del step["failing"]
    else:
        step |= {"state": ABANDONED, "reason": f"failed {TRIES} times: {error}"}


def handed(ctx: Context, step: dict[str, Any], save: Save) -> str | None:
    """Returns the reply of the step's action, or the change for the thread once GitHub denied its
    push or pull request. The denial is written down, so neither is tried again."""
    if "denied" not in step:
        try:
            return ACTIONS[step["action"]](ctx, step, save)
        except Denied as error:
            log.info(f"fix denied: {step['repo']}#{step['number']}: {error}")
            step["denied"] = str(error)
            if isinstance(error, Secret):
                step["secret"] = True
            save()
    return delivered(step)


def delivered(step: Mapping[str, Any]) -> str:
    """Returns the reply that carries a change GitHub denied: the branch that holds it once it was
    pushed, else why it was not and the patch folded away, with how to apply it. A patch past
    `PATCH_CHARS` is cut at a line and says so, and one that holds a secret is not shown."""
    if step.get("pushed"):
        branch = f"{code(step['branch'])} of {code(step['fork'])}"
        return f"The change is on the branch {branch}, but {step['denied']} from it."
    if step.get("secret"):
        return f"This change could not be pushed: {step['denied']}. So it is not shown here."
    lines = read_patch(Path(step["run"]) / "best.patch").splitlines()
    ends = accumulate(len(line) + 1 for line in lines)
    kept = [line for line, end in zip(lines, ends, strict=True) if end <= PATCH_CHARS]
    after = (
        "Save it as `fix.patch` and apply it with `git apply fix.patch`."
        if len(kept) == len(lines)
        else f"The patch is cut after {len(kept)} of its {len(lines)} lines to fit in a reply."
    )
    block = f"<details><summary>Patch</summary>\n\n{fenced('diff', kept)}\n\n</details>"
    return f"This change could not be pushed: {step['denied']}.\n\n{block}\n\n{after}"


def once(
    step: dict[str, Any], save: Save, found: Callable[[], Any], make: Callable[[], Any]
) -> Any:
    """Returns the object `make` writes, written at most once. The try is saved before it is made,
    and a write tried before is looked for with `found` first. A write not found is made again
    only once it settles as never made; until then this returns None. Raises `Refused` when GitHub
    rejected the write for good. Any other failure propagates, so the step is tried again on a
    later run."""
    if step.get("tried"):
        if hit := found():
            return hit
        if unsettled(step):
            save()
            return None
    step |= {"tried": clock.now(), "misses": []}
    save()
    try:
        return make()
    except APIError as error:
        if error.delivery is not Delivery.REJECTED:
            raise
        raise Refused(str(error)) from error


def send_reply(ctx: Context, step: dict[str, Any], save: Save, name: str, text: str) -> Any:
    """Sends the reply in the thread of the request. Its words are fixed the first time it is
    tried, so a retry finds the same body."""
    out = step["reply"]
    if "body" not in out:
        out["marker"] = marker("fix", name)
        out["body"] = f"{text}\n\n{signature.footer(config=ctx.config)}\n{out['marker']}"
        save()
    return once(
        out,
        save,
        lambda: landed(ctx, out),
        lambda: ctx.github.post(out["path"], {"body": out["body"]}),
    )


def fork(ctx: Context, repo: str) -> str:
    """Returns the bot's fork of `repo`, made when the bot has none, once the fork answers. Raises
    `Denied` when GitHub refuses it, so the change still reaches the person who asked."""
    try:
        made = ctx.github.post(f"/repos/{repo}/forks", {"default_branch_only": True})
    except APIError as error:
        if error.delivery is not Delivery.REJECTED:
            raise
        log.info(f"fix fork refused: {error}")
        raise Denied("GitHub did not let the bot fork the repository") from error
    name = made["full_name"]
    if identity.author({"user": made.get("owner")}) != ctx.config.identity.login:
        raise errors.Error(f"the fork of {repo} is {name}, not the bot's")
    for _ in range(FORK_TRIES):
        try:
            ctx.github.get(f"/repos/{name}")
            return name
        except APIError as error:
            if error.status != 404:
                raise
        time.sleep(FORK_PAUSE)
    raise errors.Error(f"the fork {name} is not available yet; try again later")


def push(ctx: Context, step: dict[str, Any], save: Save, was: str | None) -> bool:
    """Commits the change on the head the fix ran on and pushes it to the fork's branch, while that
    branch still points at `was`, or is absent when `was` is None. An amend folds the change into
    the head, under the new message the run wrote when the request asked for one, unless the run
    wrote the commits of the change's own to go on top of it. Returns False, with the steps
    abandoned, when the branch moved. Raises `Refused` before anything is pushed when the change
    adds a credential. The commits are the same on every try, so a push that
    landed is found by its last commit."""
    if step.get("pushed"):
        return True
    git = clone(ctx, step["repo"])
    head, amend = step["head"], step["action"] == AMEND
    git.fetch(step["number"] if amend else None, refs=(head,))
    patch, pull = read_patch(Path(step["run"]) / "best.patch"), step.get("pull") or {}
    if amend and (commits := disk.read(Path(step["run"]) / run.COMMITS, [])):
        planned, parents = [(c["patch"], c["message"]) for c in commits], [head]
    elif amend:
        message = disk.read(Path(step["run"]) / run.MESSAGE, {}).get("message") or git.message(head)
        planned, parents = [(patch, message)], git.parents(head)
    else:
        planned, parents = [(patch, pull.get("message", pull["title"]))], [head]
    # A line the change removes may hold one: that is how a leaked credential leaves the code.
    added = [ln for change, _ in planned for ln in change.splitlines() if ln.startswith("+")]
    said = "\n".join([step["branch"], *(message for _, message in planned), *added])
    if credential(said, ctx.identity.token()):
        raise Refused("the change adds a credential")
    made, author = [head], f"{ctx.config.identity.login}@users.noreply.github.com"
    for change, message in planned:
        made.append(git.commit(made[-1], change, parents, message + "\n", author, step["at"]))
        parents = made[-1:]
    sha = made[-1]
    url = git.url_of(step["fork"])
    if not amend and not step.get("named"):
        step |= {"branch": free(git, url, step["branch"]), "named": True}
        save()
    now = git.remote_head(url, step["branch"])
    if now != sha:
        if now != was:
            log.info(f"fix abandoned: {step['branch']} moved to {now}")
            step |= {"state": ABANDONED, "reason": f"{step['branch']} moved to {now}"}
            return False
        ref = f"/repos/{step['fork']}/git/refs/heads/{step['branch']}"
        sent = {"before": was, "after": sha}
        try:
            git.push(url, sha, step["branch"], was)
        except BaseException as error:
            # A push cut short, as by a stop, may have landed.
            said = str(error) or type(error).__name__
            ctx.github.record("PUSH", ref, sent, f"failed: {said}")
            raise
        ctx.github.record("PUSH", ref, sent, "sent")
    step |= {"pushed": sha, "pushed_at": clock.now()} | ({"commits": made[1:]} if made[2:] else {})
    step.pop("failing", None)
    save()
    return True


def free(git: Repository, url: str, wanted: str) -> str:
    """Returns `wanted`, or `wanted` with the first suffix of -2, -3, ... that names no branch of
    the fork. Only the fork's own branches can collide, and the name is written down before
    anything is pushed to it."""
    name, number = wanted, 2
    while git.remote_head(url, name) is not None:
        name, number = f"{wanted}-{number}", number + 1
    return name


def open_draft(ctx: Context, step: dict[str, Any], save: Save) -> str | None:
    """Opens a draft pull request from the bot's fork onto the default branch, and returns its
    reply. Raises `Denied` when GitHub refuses it, since the branch already holds the change."""
    if "fork" not in step:
        step["fork"] = fork(ctx, step["repo"])
        save()
    if not push(ctx, step, save, None):
        return None
    if "pr" not in step:
        pull, repo = step["pull"], step["repo"]
        named = f"{ctx.config.identity.login}:{step['branch']}"
        fields = {k: pull[k] for k in ("base", "title", "draft", "maintainer_can_modify")} | {
            "head": named,
            "body": f"{pull['body']}\n\n{signature.footer(config=ctx.config)}",
        }
        head = urllib.parse.quote(named, safe="")
        try:
            made = once(
                step.setdefault("opening", {}),
                save,
                lambda: next(
                    iter(ctx.github.pages(f"/repos/{repo}/pulls?state=all&head={head}")), None
                ),
                lambda: ctx.github.post(f"/repos/{repo}/pulls", fields),
            )
        except Refused as error:
            log.info(f"fix pull request refused: {error}")
            raise Denied("GitHub did not let the bot open a pull request") from error
        if made is None:
            return None
        step["pr"] = {"number": made["number"], "url": made.get("html_url")}
        step.pop("failing", None)
        save()
    return f"Opened #{step['pr']['number']} as a draft for this."


def amend(ctx: Context, step: dict[str, Any], save: Save) -> str | None:
    """Amends the last commit of the bot's own pull request to carry the change, or adds the
    change's own commits on top of it. Returns a one-line reply naming each commit by the title
    the describe stage wrote for it."""
    if not ledger.opened_for_fix(ctx.store, step["repo"], step["number"]):
        raise Refused("no fix opened this pull request")
    if not push(ctx, step, save, step["head"]):
        return None
    place = Path(step["run"])
    if "commits" in step:
        titles = [c["title"] for c in disk.read(place / run.COMMITS)]
    else:
        titles = [disk.read(place / DESCRIBED, {}).get("title", "")]
    said = [
        code(sha[:7]) + (f": {inline(title[:1].lower() + title[1:])}" if title else "")
        for sha, title in zip(step.get("commits", [step["pushed"]]), titles, strict=True)
    ]
    return f"Done in {', then '.join(said)}."


def suggest(ctx: Context, step: dict[str, Any], save: Save) -> str:
    """Returns the change for the author to apply: a suggestion when the thread's lines hold it,
    else the patch."""
    change = read_patch(Path(step["run"]) / "best.patch")
    anchor = step["reply"]["anchor"]
    lines = suggestion(change, anchor["path"], anchor["first"], anchor["last"]) if anchor else None
    block = fenced("diff", change.splitlines()) if lines is None else fenced("suggestion", lines)
    return f"A change that does this, checked against the request and the checks:\n\n{block}"


def answer(ctx: Context, step: dict[str, Any], save: Save) -> str:
    """Returns the step's reply text as written when the fix was planned. A reply has nothing to
    write on GitHub before it."""
    return step["text"]


ACTIONS: dict[str, Callable[[Context, dict[str, Any], Save], str | None]] = {
    OPEN: open_draft,
    AMEND: amend,
    SUGGEST: suggest,
    REPLY: answer,
}


def suggestion(change: str, path: str, first: int, last: int) -> list[str] | None:
    """Returns lines `first` to `last` of `path` as `change` leaves them. Returns None unless the
    change is one hunk of that file that shows all of those lines and changes nothing outside
    them."""
    files = list(diff.files(change))
    if len(files) != 1 or files[0].old != path or files[0].new != path or len(files[0].hunks) != 1:
        return None
    hunk = files[0].hunks[0]
    shown = [line.old for line in hunk if line.old is not None]
    if not shown or shown[0] > first or shown[-1] < last:
        return None
    kept, before = [], shown[0] - 1
    for line in hunk:
        if line.old is None:
            if not first - 1 <= before <= last:
                return None
            kept.append(line.text)
            continue
        if line.kind is diff.Kind.REMOVED and not first <= line.old <= last:
            return None
        if line.kind is diff.Kind.CONTEXT and first <= line.old <= last:
            kept.append(line.text)
        before = line.old
    return kept


def fenced(kind: str, lines: Sequence[str]) -> str:
    """Returns `lines` in a fenced block of `kind`, with a fence longer than any run of backticks
    in them."""
    ticks = "`" * max([3, *(len(r) + 1 for line in lines for r in re.findall("`+", line))])
    return "\n".join([f"{ticks}{kind}", *lines, ticks])

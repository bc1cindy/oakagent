"""Replies to the messages trusted people write to the bot in its threads or by mention. Each
message gets one reply, at a reviewed head. Each claim in a reply is cited from the tree or quoted
from the conversation, and a verifier and another model confirm it."""

import datetime as dt
import functools
import shutil
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import signature
from oakagent.basis import clock, disk, errors, identity, log, once, stage
from oakagent.basis.markdown import inert, led
from oakagent.basis.privacy import Visibility
from oakagent.basis.store import Document, Store
from oakagent.checks import claims, sweep
from oakagent.checks.service import Phase, Service
from oakagent.config import Config, Conversations, Mode, Running
from oakagent.ledger import reviewed_run
from oakagent.review import context, crosscheck, defer
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline
from oakagent.snapshot import Snapshot
from oakagent.threads import experiment, mentions, references

DOCUMENT = "conversations"
LABELS = "eval/auto-labels"
KINDS = ("question", "dispute", "request", "acknowledgement", "out-of-scope", "unsure")
ANSWERED = ("question", "dispute", "request")
REPLY_LIMIT = 1500
MENTION_CONTEXT = 20
CAPPED = "weekly cap"
# What the kickoff messages add for the runs that get experiments, so the rest read as before.
PROPOSING = "lab.json is present too: you may propose experiments instead of a reply.\n"
GIVEN = (
    "experiments/ is present too: the reply rests on experiments the harness ran in an isolated "
    "virtual machine. experiments/results.json gives each one's patch over repo/, steps, expected "
    "outcome, exit code and output, the log of every step's command, output and exit, "
    "and a claim citing run:<id> quotes that output.\n"
)
# What the writer of a reply in the thread of a finding that stood its checked ground is told.
DEFERRED = (
    "The finding in context.json stood after the harness checked the ground it was dropped on: "
    "{proof}. Words do not settle it: concede only when an experiment's output, cited as "
    "run:<id>, shows the code does not have the defect; otherwise hold, and the harness adds "
    "the check that would settle it.\n"
)
# Why a message in such a thread gets no reply: the bot has replied there as often as it may.
SPENT = "followup.max_rounds replies given in this thread"
# Why a dispute of a finding gets no reply: the bot held the finding against a dispute before.
ONE_ROUND = "the bot held this finding once already"
# Why a message that says `@bot fix` to a live fix gets no reply here.
COMMANDED = "the fix replies"
CROSSED = GIVEN.removesuffix("\n") + (
    " Dismiss the reply when an experiment does not test what was asked, such as a standalone "
    "copy that differs from the code in question or one the reply does not say it used and why, "
    "or when its output does not show what the claim says.\n"
)


def settings(config: Config) -> Conversations:
    """Returns the `conversations` section of the configuration, which governs these replies."""
    return config.conversations


def ledger(store: Store) -> dict[str, Any]:
    """Returns the `conversations` document by message key, empty before the first reply."""
    return store.document(DOCUMENT).read({})


def login(user: Any) -> str | None:
    """Returns the login of a GitHub user object, or `user` itself when it is already a login or
    `None`."""
    return user.get("login") if isinstance(user, dict) else user


def robot(user: Any, bot: str) -> bool:
    """Returns whether `user` is a bot account other than `bot`, judged by the `[bot]` login suffix
    or the `Bot` type."""
    name = login(user) or ""
    typed = isinstance(user, dict) and user.get("type") == "Bot"
    return name != bot and (name.endswith("[bot]") or typed)


def spoken(body: str | None) -> str:
    """Strips the quoted lines from a message, since a quoted mention was said to someone else."""
    lines = (body or "").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith(">"))


def commanded(config: Config, body: str | None) -> bool:
    """Returns whether the message says `@bot fix` to a live fix, whose reply is the only one."""
    live = config.fix.run is Running.LIVE
    return live and mentions.commands_fix(spoken(body), config.identity.login)


def said(id: Any, author: str | None, body: str | None, at: str | None) -> dict[str, Any]:
    """Returns a message in the shape the conversation context uses. The id becomes a string, so
    issue, review and Discussion ids compare alike."""
    return {"id": str(id), "author": author, "body": body or "", "at": at}


def answers(message: Mapping[str, Any], bot: str) -> bool:
    """Returns whether a message by the bot is a reply to what someone said to it. Its other
    notes, such as the one that resolves a thread, answer no one."""
    return message["author"] == bot and once.carries(message["body"], "reply")


def last_word(
    messages: Sequence[dict[str, Any]], trusted: Collection[str], bot: str
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Returns the last message written by a person or a reply by the bot, or `None` unless a
    trusted person wrote it, and the messages by people and the bot. Messages by accounts that
    `robot` flags are left out."""
    people = [m for m in messages if not robot(m["author"], bot)]
    spoke = [m for m in people if m["author"] != bot or answers(m, bot)]
    if spoke and spoke[-1]["author"] in trusted:
        return spoke[-1], people
    return None, people


def threads(
    store: Store, repo: str, number: int, trusted: Collection[str], bot: str
) -> list[dict[str, Any]]:
    """Returns the replies that end the thread of one of the bot's findings on this pull request,
    when a trusted person wrote them."""
    found = []
    for key, entry in store.document(LABELS).read({}).items():
        if (
            not key.startswith(f"{repo}#{number}:c")
            or (entry.get("comment") or {}).get("user") != bot
        ):
            continue
        replies = sorted(entry.get("replies", []), key=lambda r: r.get("created_at") or "")
        messages = [
            said(r["id"], login(r.get("user")), r.get("body"), r.get("created_at")) for r in replies
        ]
        last, people = last_word(messages, trusted, bot)
        if last:
            finding = entry["comment"]
            context = {
                "finding": {
                    "body": finding.get("body"),
                    "path": entry.get("path"),
                    "line": entry.get("line"),
                    "url": finding.get("url"),
                    "at": finding.get("created_at"),
                },
                "messages": people,
            }
            found.append(
                {
                    "source": "thread",
                    "message": last,
                    "root": entry["comment_id"],
                    "context": context,
                }
            )
    return found


def mentioned(
    ctx: Context, repo: str, number: int, trusted: Collection[str], taken: Collection[str]
) -> list[dict[str, Any]]:
    """Returns the mentions of the bot, and the comments quoting it, that the bot did not speak
    after, each with its conversation. A later one by the same person takes the place of an
    earlier one, so a person who speaks to the bot twice gets one reply that reads both."""
    bot = ctx.config.identity.login
    github, pattern = ctx.github, mentions.named(bot)
    items = [
        (kind, id, item.get("body"))
        for key, item in mentions.ledger(ctx.store)["items"].items()
        for kind, id in [key.rsplit(":", 2)[1:]]
        if (item.get("repo"), item.get("number")) == (repo, number)
        and kind in ("comment", "inline", "review")
        and item.get("author") in trusted
        and (pattern.search(spoken(item.get("body"))) or item.get("quoted"))
    ]
    # A command is the fix's to answer, so it answers for no earlier message.
    spoke = {id for _, id, body in items if not commanded(ctx.config, body)}
    found = []
    for kind, id, _ in items:
        if id in taken:
            continue
        if kind == "inline":
            inline = github.pages(f"/repos/{repo}/pulls/{number}/comments")
            this = next((c for c in inline if str(c["id"]) == id), None)
            if this is None:
                continue
            root = this.get("in_reply_to_id") or this["id"]
            thread = [c for c in inline if c["id"] == root or c.get("in_reply_to_id") == root]
        else:
            root, thread = None, github.pages(f"/repos/{repo}/issues/{number}/comments")
            if kind == "review":
                # A review's own text is no comment of the conversation: it is read from the
                # reviews and set among them by the time it was submitted.
                reviews = github.pages(f"/repos/{repo}/pulls/{number}/reviews")
                this = next((r for r in reviews if str(r["id"]) == id), None)
                if this is None:
                    continue
                thread = [*thread, this | {"created_at": this.get("submitted_at")}]
        messages = [
            said(c["id"], login(c.get("user")), c.get("body"), c.get("created_at"))
            for c in sorted(thread, key=lambda c: c.get("created_at") or "")
            if not robot(c.get("user"), bot)
        ]
        at = next((i for i, m in enumerate(messages) if m["id"] == id), None)
        if at is None:
            continue
        asked = messages[at]
        # Only the bot's reply answers for it; the asker speaking to it again is answered then.
        if any(
            answers(m, bot) or (m["author"] == asked["author"] and m["id"] in spoke)
            for m in messages[at + 1 :]
        ):
            continue
        # Outside a review thread, the comment of the bot's that the message quotes is what it is
        # about.
        quoted = [
            m["id"]
            for m in messages[:at]
            if m["author"] == bot and mentions.quoting(asked["body"], [m["body"]])
        ]
        found.append(
            {
                "source": "mention",
                "message": asked,
                "root": root,
                "quoted": quoted[-1] if quoted else None,
                "context": {"messages": messages[-MENTION_CONTEXT:]},
            }
        )
    return found


def finding(record: Mapping[str, Any], case: Mapping[str, Any]) -> str | None:
    """Returns the id of the bot's comment a message is about: the root of its review thread, or
    the comment of the bot's it quotes. A reply of the bot's stands for the finding it answered
    on."""
    named = case.get("quoted") or case["root"]
    if named is None:
        return None
    for entry in record.values():
        if str(entry.get("comment_id")) == str(named) and entry.get("finding"):
            return entry["finding"]
    return str(named)


def held_before(record: Mapping[str, Any], case: Mapping[str, Any], about: str) -> bool:
    """Returns whether the bot held the finding `about` against a dispute in a reply it gave or is
    about to give. A record from before findings were recorded stands for its thread's root."""
    return any(
        (e.get("repo"), e.get("number")) == (case["repo"], case["pr"]["number"])
        and (e.get("finding") or (str(e["root"]) if e.get("root") is not None else None)) == about
        and e.get("stance") == "hold"
        and (e.get("posted") or e.get("verdict") in ("sending", "held"))
        for e in record.values()
    )


def write_validator(
    context: Mapping[str, Any],
    room: int = 0,
    referred: Sequence[Mapping[str, Any]] = (),
    deferred: bool = False,
) -> Any:
    """Returns the validator for a drafted reply over `context`. Each claim of an answer must cite
    `path:line` in `repo/`, quote the conversation or what `referred` gives word for word, or cite
    `run:<id>` with a quote of that experiment's recorded output, and a concession must cite a line
    of `repo/` or an experiment; one of a `deferred` finding, which stood the check of its ground
    at this head, must cite an experiment. A draft may instead propose at most `room` experiments,
    to answer once they ran."""
    finding = (context.get("finding") or {}).get("body") or ""
    elsewhere = [r["title"] or "" for r in referred] + [
        m["body"] for r in referred for m in r["messages"]
    ]
    said = [m["body"] for m in context["messages"]] + [finding, *elsewhere]
    conversation = claims.flat(" ".join(said))

    def shown(claim: Mapping[str, Any], work: Path) -> bool:
        evidence = claim.get("evidence")
        return isinstance(evidence, str) and (
            claims.cited(evidence, work) or experiment.shows(evidence, claim.get("quote"), work)
        )

    def validate(value: Any, work: Path) -> Any:
        if not isinstance(value, dict) or value.get("kind") not in KINDS:
            raise errors.ContractError("comment-converse needs a kind")
        planned = experiment.proposed(value.get("experiments"), room)
        reply = value.get("reply")
        if value["kind"] not in ANSWERED:
            if reply or planned:
                raise errors.ContractError("only a question, a dispute or a request is answered")
            return value | {"reply": None, "claims": [], "stance": None}
        if planned:
            return value | {"reply": None, "claims": [], "experiments": planned}
        if not isinstance(reply, str) or not reply.strip() or len(reply) > REPLY_LIMIT:
            raise errors.ContractError("an answer is a reply of at most 1500 characters")
        stances = ("concede", "hold") if value["kind"] == "dispute" else ("answer",)
        if value.get("stance") not in stances:
            raise errors.ContractError(
                'stance must be "concede" or "hold" for a dispute, and "answer" otherwise'
            )
        made = value.get("claims")
        if not isinstance(made, list) or not made:
            raise errors.ContractError("an answer lists the claims it makes")
        for index, claim in enumerate(made):
            with errors.located(f"claims[{index}]"):
                if (
                    not isinstance(claim, dict)
                    or not isinstance(claim.get("says"), str)
                    or not claim["says"].strip()
                ):
                    raise errors.ContractError("each claim says what it claims")
                quote = claim.get("quote")
                quoted = (
                    isinstance(quote, str)
                    and bool(claims.flat(quote))
                    and claims.flat(quote) in conversation
                )
                if not (shown(claim, work) or quoted):
                    raise errors.ContractError(
                        "each claim cites path:line in repo/, quotes the conversation or "
                        "references.json word for word, or cites run:<id> with a quote of that "
                        "experiment's output"
                    )
        if value["stance"] == "concede" and not any(shown(c, work) for c in made):
            # Their message pressed for the concession, so it cannot also prove the concession.
            raise errors.ContractError(
                "a concession cites a line of repo/ or an experiment that shows the comment "
                "wrong, not only their message"
            )
        if (
            deferred
            and value["stance"] == "concede"
            and not any(
                isinstance(c.get("evidence"), str)
                and experiment.shows(c["evidence"], c.get("quote"), work)
                for c in made
            )
        ):
            raise errors.ContractError(
                "a concession of a finding that stood the check of its ground cites an "
                "experiment whose output shows the code does not have the defect"
            )
        return value

    return validate


def blind_validator(value: Any, work: Path) -> Any:
    """Checks the verdict of the checker that judges the comment without reading the dispute. The
    verdict must cite the line of `repo/` it rests on."""
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("holds"), bool)
        or not value.get("reason")
    ):
        raise errors.ContractError(
            "comment-converse-blind says whether the comment holds, with a reason"
        )
    evidence = value.get("evidence")
    if not (isinstance(evidence, str) and claims.cited(evidence, work)):
        raise errors.ContractError(
            "comment-converse-blind cites the line of repo/ its verdict rests on"
        )
    return value


def against(draft: Mapping[str, Any], judged: Mapping[str, Any]) -> str | None:
    """Returns the reason a dispute's stance contradicts the blind verdict, or None."""
    before = ", judged before reading the dispute: " + judged["reason"]
    if draft["stance"] == "concede" and judged["holds"]:
        return "concedes a comment that still holds at the head" + before
    if draft["stance"] == "hold" and not judged["holds"]:
        return "holds a comment that no longer holds at the head" + before
    return None


def tree(ctx: Context, run: Path) -> Path:
    """Returns a fresh input folder holding the run's head tree as `repo/` and its diff."""
    inputs = ctx.store.workdir(DOCUMENT) / "input"
    inputs.mkdir()
    shutil.copytree(run / "head", inputs / "repo")
    shutil.copy(run / "diff.patch", inputs / "diff.patch")
    return inputs


def echoes(
    draft: Mapping[str, Any],
    kept: Sequence[Mapping[str, Any]],
    outside: Sequence[Mapping[str, Any]],
) -> bool:
    """Returns whether a claim of `draft` quotes words that only a message in `outside` holds,
    those of people who are not trusted."""

    def said(messages: Sequence[Mapping[str, Any]]) -> str:
        return claims.flat(" ".join(str(m.get("body") or "") for m in messages))

    ours, theirs = said(kept), said(outside)
    quotes = [c.get("quote") for c in draft.get("claims") or [] if isinstance(c, dict)]
    flat = [claims.flat(q) for q in quotes if isinstance(q, str)]
    return any(q and q in theirs and q not in ours for q in flat)


def workspace(
    ctx: Context,
    run: Path,
    pr: Mapping[str, Any],
    case: Mapping[str, Any],
    draft: Mapping[str, Any] | None = None,
    objection: str | None = None,
    *,
    holds: Visibility,
    trusted_only: bool = False,
    ran: Path | None = None,
) -> Path:
    """Returns the input folder for one stage of a reply. Over a private repository, or with
    `trusted_only`, the context keeps only messages by the bot and trusted people, and the rest are
    held apart. The pull requests and issues the case refers to hold only those people's words
    already. `ran` is the folder of the experiments the reply may rest on."""
    inputs = tree(ctx, run)
    if ran is not None:
        shutil.copytree(ran, inputs / experiment.FOLDER)
    disk.write(
        inputs / "pr.json",
        {
            "repo": case["repo"],
            "number": pr["number"],
            "title": pr.get("title"),
            "author": login(pr.get("user")),
            # The tree is the reviewed head's, which a new head waiting for its review is not.
            "head": case["head"],
        },
    )
    disk.write(inputs / "message.json", case["message"])
    if holds is Visibility.PRIVATE or trusted_only:
        # Over a private repository, or for a checker holding a login, the session reads only the
        # messages the bot and trusted people wrote.
        kept, left = ctx.config.github.kept(
            case["context"]["messages"], ctx.identity.login, lambda m: (m["author"], None)
        )
        stage.hold_trusted(
            inputs, {"context.json": case["context"] | {"messages": kept}}, {"comments": left}
        )
    else:
        disk.write(inputs / "context.json", case["context"])
    if case.get("references"):
        disk.write(inputs / "references.json", case["references"])
    if draft is not None:
        disk.write(inputs / "draft.json", draft)
    if objection is not None:
        disk.write(inputs / "objection.json", {"reason": objection})
    return inputs


def referred(ctx: Context, pr: Mapping[str, Any], case: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Returns the other pull requests and issues of the repository that the message, or the
    bot's and trusted people's words in its thread, refer to, the latest words first, as
    `references.gathered` reads them."""
    bot, rules = ctx.identity.login, ctx.config.github
    spoken = [
        m["body"]
        for m in [case["message"], *reversed(case["context"]["messages"])]
        if rules.heard(m["author"], None, bot)
    ]
    found = references.found(spoken, case["repo"], pr["number"])
    return references.gathered(
        ctx.github,
        case["repo"],
        found,
        bot,
        lambda c: rules.heard(identity.author(c), c.get("author_association"), bot),
    )


def laboratory(ctx: Context, holds: Visibility) -> experiment.Lab:
    """Returns the lab for this reply's experiments. They run where the harness's own commands
    run, so a VM keeps them off the host."""
    agent = ctx.agent.over(holds)
    return experiment.Lab(
        agent.execute,
        ctx.store,
        settings(ctx.config).experiment_secs,
        prepare=agent.prefetch,
    )


def experimented(
    ctx: Context, run: Path, repo: str, holds: Visibility, planned: Sequence[Mapping[str, Any]]
) -> Path:
    """Runs the experiments a draft proposed and returns the folder of their logs and results. The
    folder outlasts the reply, as the record of what its claims quote."""
    folder = ctx.store.workdir(DOCUMENT) / experiment.FOLDER
    lab = laboratory(ctx, holds)
    experiment.record(folder, [lab.run(run / "head", spec, folder) for spec in planned])
    return folder


def answer(
    ctx: Context, run: Path, pr: Mapping[str, Any], case: Mapping[str, Any]
) -> tuple[dict[str, Any], str, str | None, str | None]:
    """Drafts the reply and returns it with the reason it stands or falls, as (draft, verdict,
    reason, by).

    With `conversations.experiments` on, a first draft may propose experiments instead of a reply;
    they run, and a second draft answers with their results. A reply the verifier drops is written
    once more with the verifier's reason and verified from scratch: a wrong line number should not
    cost a right answer. A dispute of a finding is first held to whether the finding holds, judged
    from the tree without the dispute. A finding that stood the check of its ground is conceded
    only on an experiment. Every stage but the blind one reads what the pull requests and issues
    the message refers to recorded."""
    holds, repo = context.visibility(pr), case["repo"]
    case = dict(case, references=referred(ctx, pr, case))
    finding = case["context"].get("finding")
    deferred = case.get("deferred")
    told = DEFERRED.format(proof=deferred["proof"]) if deferred else ""
    value = settings(ctx.config)
    ran: Path | None = None

    def write(
        draft: Mapping[str, Any] | None = None, objection: str | None = None, room: int = 0
    ) -> dict:
        inputs = workspace(ctx, run, pr, case, draft, objection, holds=holds, ran=ran)
        if room:
            disk.write(
                inputs / "lab.json", {"max_experiments": room, "seconds": value.experiment_secs}
            )
        written = claims.stage(
            ctx,
            inputs,
            "comment-converse",
            write_validator(case["context"], room, case["references"], deferred=bool(deferred)),
            repo=repo,
            holds=holds,
            note=(PROPOSING if room else "") + (GIVEN if ran else "") + told,
        )
        drafted = {k: written.get(k) for k in ("kind", "stance", "reply", "claims")}
        planned = {"experiments": written["experiments"]} if written.get("experiments") else {}
        return {"id": "reply"} | drafted | planned

    @functools.cache
    def judged() -> dict:
        inputs = tree(ctx, run)
        disk.write(inputs / "finding.json", finding)
        return claims.stage(
            ctx, inputs, "comment-converse-blind", blind_validator, repo=repo, holds=holds
        )

    def verify(draft: Mapping[str, Any]) -> dict:
        if draft["kind"] == "dispute" and finding and (wrong := against(draft, judged())):
            return {"verdict": "drop", "reason": wrong, "by": "blind"}
        return claims.stage(
            ctx,
            workspace(ctx, run, pr, case, draft, holds=holds, ran=ran),
            "comment-converse-verify",
            claims.posted_or_dropped("comment-converse-verify", "reply"),
            repo=repo,
            holds=holds,
            note=GIVEN if ran else "",
        ) | {"by": "verifier"}

    def decide(draft: dict[str, Any]) -> tuple[dict[str, Any], str, str | None, str | None]:
        if draft["kind"] not in ANSWERED:
            return draft, "silent", None, None
        checked, revised = verify(draft), None
        if checked["verdict"] != "post":
            revised = checked["reason"]
            draft = write(draft, revised)
            if draft["kind"] not in ANSWERED:
                return draft | {"revised": revised}, "silent", None, None
            checked = verify(draft)
            if checked["verdict"] != "post":
                return draft | {"revised": revised}, "dropped", checked["reason"], checked["by"]
        # The draft may quote any message of the conversation, word for word. One that quotes a
        # person who is not trusted is read only by a checker that holds no login.
        said = case["context"]["messages"]
        kept, _ = ctx.config.github.kept(said, ctx.identity.login, lambda m: (m["author"], None))
        outside = [m for m in said if m not in kept]
        echoed = echoes(draft, kept, outside)
        crossed = claims.crossed(
            ctx,
            workspace(ctx, run, pr, case, draft, holds=holds, trusted_only=True, ran=ran),
            "comment-converse-crosscheck",
            {"reply"},
            repo=repo,
            holds=holds,
            untrusted=crosscheck.untrusted(run) or echoed,
            note=CROSSED if ran else "",
        )["reply"]
        draft |= {"revised": revised}
        if crossed["verdict"] != "confirm":
            return draft, "dropped", crossed["reason"], crossed["by"]
        return draft, "recorded", None, crossed["by"]

    draft = write(room=value.max_experiments if value.experiments == "on" else 0)
    if not draft.get("experiments"):
        return decide(draft)
    ran = experimented(ctx, run, repo, holds, draft["experiments"])
    draft, verdict, reason, by = decide(write())
    return draft | {"experiments": experiment.summary(ran)}, verdict, reason, by


def silent(case: Mapping[str, Any], kind: str | None, reason: str) -> dict[str, Any]:
    """Returns the record of a message that gets no reply, and why."""
    return {
        "repo": case["repo"],
        "number": case["pr"]["number"],
        "source": case["source"],
        "root": case["root"],
        "author": case["message"]["author"],
        "at": case["message"]["at"],
        "checked_at": clock.now(),
        "kind": kind,
        "verdict": "silent",
        "reason": reason,
        "posted": False,
    }


def rounds(record: Mapping[str, Any], case: Mapping[str, Any]) -> int:
    """Returns how many replies the bot gave, or is about to give, in the thread of `case`."""
    return sum(
        1
        for e in record.values()
        if (e.get("repo"), e.get("number"), e.get("root"))
        == (case["repo"], case["pr"]["number"], case["root"])
        and (e.get("posted") or e.get("verdict") in ("sending", "held"))
    )


def posted_this_week(record: Mapping[str, Any]) -> int:
    """Returns how many replies were posted in the last seven days, counted against `per_week`."""
    week = dt.datetime.now(dt.UTC) - dt.timedelta(days=7)
    return sum(
        1
        for e in record.values()
        if e.get("posted") and clock.parse(e.get("posted_at") or e["checked_at"]) > week
    )


def withheld(ctx: Context, record: Mapping[str, Any], case: Mapping[str, Any]) -> str | None:
    """Returns the reason the reply may not go out now, or None. Only `CAPPED` can change on a
    later tick."""
    value = settings(ctx.config)
    age = dt.datetime.now(dt.UTC) - clock.parse(case["message"]["at"])
    if value.run is not Running.LIVE:
        return "not live"
    if age > dt.timedelta(hours=value.fresh_hours):
        return "stale"
    silent = ctx.config.github.no_post_authors
    if case["message"]["author"] in silent or identity.author(case.get("pr") or {}) in silent:
        return "author gets no posts"
    if posted_this_week(record) >= value.per_week:
        return CAPPED
    return None


def outbox(ctx: Context, key: str, number: int, case: Mapping[str, Any]) -> dict[str, Any]:
    """Returns the outbox for the reply to `case`: a reply in the review thread when it has a root
    comment, else an issue comment. The marker lets a later tick find a post that landed before its
    record was saved. The footer names the commit the reply read, as a finding's does."""
    repo, tag = case["repo"], once.marker("reply", key)
    draft = case["draft"]
    shown = experiment.evidence(draft.get("claims") or [], draft.get("experiments") or [])
    footer = signature.footer(case["head"][:7], config=ctx.config)
    reply = inert(draft["reply"]) + shown + "\n\n" + footer + "\n" + tag
    if case["root"] is not None:
        path = f"/repos/{repo}/pulls/{number}/comments/{case['root']}/replies"
        listing = f"/repos/{repo}/pulls/{number}/comments"
        return once.outbox(path, {"body": reply}, listing, tag)
    path = f"/repos/{repo}/issues/{number}/comments"
    body = led(f"@{case['message']['author']}", reply)
    return once.outbox(path, {"body": body}, path, tag)


def held(
    ctx: Context,
    document: Document,
    record: dict[str, Any],
    heads: Mapping[str, str],
) -> list[tuple[str, dict[str, Any]]]:
    """Sends or records the replies the week's cap held, and returns their records. A held reply
    stays held while its pull request is at the head the reply was checked against and its
    message is fresh. Once either stops being true, the reply is only recorded."""
    done: list[tuple[str, dict[str, Any]]] = []
    for key, entry in list(record.items()):
        if entry.get("verdict") != "held":
            continue
        case = {
            "repo": entry["repo"],
            "root": entry["root"],
            "head": entry["head"],
            "message": {"author": entry["author"], "at": entry["at"]},
            "draft": {k: entry.get(k) for k in ("reply", "claims", "experiments")},
        }
        current = heads.get(key.rsplit(":", 1)[0])
        if current is None:
            continue
        why = "head moved" if current != entry["head"] else withheld(ctx, record, case)
        if why == CAPPED:
            continue
        if why is None:
            entry.update(
                verdict="sending", reason=None, sending=outbox(ctx, key, entry["number"], case)
            )
        else:
            entry.update(verdict="recorded", reason=why)
        record[key] = entry
        done.append(sweep.record(document, key, entry))
        if why is None:
            send(ctx, document, record, key, entry)
    return done


def send(
    ctx: Context, document: Document, record: dict[str, Any], key: str, entry: dict[str, Any]
) -> None:
    """Posts the entry's reply once. The entry is saved as sending before the post, so a later
    tick that finds it sending resumes this post rather than writing a new reply. A posted
    concession of a finding that stood the check of its ground settles it at that head."""

    def save() -> None:
        record[key] = entry
        sweep.record(document, key, entry)

    identity.verify(ctx.identity, ctx.github)
    with sweep.attempted("conversation not sent", key):
        comment = once.deliver(ctx, entry["sending"], save)
        del entry["sending"]
        if comment is None:
            entry["verdict"] = "refused"
        else:
            entry.update(
                verdict="posted",
                posted=True,
                posted_at=clock.now(),
                comment_id=comment["id"],
                url=comment.get("html_url"),
            )
            # A concession of a finding that stood its checked ground rests on an experiment.
            if (deferred := entry.get("deferred")) and entry.get("stance") == "concede":
                defer.settle(Path(deferred["run"]), deferred["id"], key)
        save()


def _unanswered(
    ctx: Context, record: Mapping[str, Any], queue: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Returns the messages to answer, oldest first, on the pull requests of `queue` whose head was
    reviewed."""
    bot = ctx.config.identity.login
    trusted = ctx.config.github.trusted_authors.without(bot)
    oldest = dt.datetime.now(dt.UTC) - dt.timedelta(days=settings(ctx.config).max_age_days)
    cases: list[dict[str, Any]] = []
    for pr in queue:
        snapshot = Snapshot.from_pr(pr)
        repo, number = snapshot.repo, snapshot.number
        entry = ctx.ledger.entry(snapshot.key)
        source = reviewed_run(entry, snapshot.head, ("head",))
        # Every message waits for the review of the head: an earlier review's tree may no
        # longer have what the message is about, nor still lack it.
        if not source:
            continue
        prefix = f"{repo}#{number}:"

        def fresh(c: Mapping[str, Any], prefix: str = prefix) -> bool:
            message, entry = c["message"], record.get(prefix + c["message"]["id"])
            return sweep.pending(entry) and sweep.due(entry) and clock.parse(message["at"]) > oldest

        found = [c for c in threads(ctx.store, repo, number, trusted, bot) if fresh(c)]
        taken = {c["message"]["id"] for c in found} | {
            k.rsplit(":", 1)[1]
            for k, e in record.items()
            if k.startswith(prefix) and not (sweep.pending(e) and sweep.due(e))
        }
        found += [c for c in mentioned(ctx, repo, number, trusted, taken) if fresh(c)]
        cases += [c | {"repo": repo, "pr": pr, "run": source, "head": snapshot.head} for c in found]
    return sorted(cases, key=lambda c: c["message"]["at"])


def _entry(
    case: Mapping[str, Any], draft: Mapping[str, Any], verdict: str, reason: str | None, by: Any
) -> dict[str, Any]:
    """Returns the record of the answer `draft` to a message, not posted yet."""
    entry = {
        "repo": case["repo"],
        "number": case["pr"]["number"],
        "source": case["source"],
        "root": case["root"],
        "author": case["message"]["author"],
        "at": case["message"]["at"],
        "checked_at": clock.now(),
        "head": case["head"],
        "finding": case["finding"],
        "kind": draft["kind"],
        "stance": draft["stance"],
        "reply": draft["reply"],
        "claims": draft["claims"],
        "verdict": verdict,
        "reason": reason,
        "by": by,
        "revised": draft.get("revised"),
        "posted": False,
        "comment_id": None,
        "url": None,
    }
    if "experiments" in draft:
        entry["experiments"] = draft["experiments"]
    if deferred := case.get("deferred"):
        entry["deferred"] = {"id": deferred["id"], "run": str(case["run"])}
    return entry


def _handled(
    ctx: Context, document: Any, record: dict[str, Any], case: dict[str, Any]
) -> tuple[str, dict[str, Any]] | None:
    """Answers one message, or records why it gets none, and returns its record under its key.
    Returns None when the answer failed and is tried again later."""
    repo, pr = case["repo"], case["pr"]
    key = f"{repo}#{pr['number']}:{case['message']['id']}"
    case["finding"] = finding(record, case)
    if commanded(ctx.config, case["message"]["body"]):
        # The record hands the request to the fix, which reads it with its thread.
        record[key] = silent(case, "request", COMMANDED)
        return sweep.record(document, key, record[key])
    if case["source"] == "thread" and (stood := defer.linked(case["run"], case["root"])):
        case["deferred"] = stood
        if rounds(record, case) >= ctx.config.followup.max_rounds:
            record[key] = silent(case, None, SPENT)
            return sweep.record(document, key, record[key])
    # As in `sweep.attempted`, only an operational error is caught: the deadline and a
    # configuration error end the tick.
    try:
        answered = answer(ctx, case["run"], pr, case)
    except errors.OPERATIONAL as error:
        log.info(f"conversation skipped: {key}: {error}")
        # A message that keeps failing waits longer each time, then is left. The reason
        # stays with it, since the attempt's folder does not.
        failed = {
            "repo": repo,
            "number": pr["number"],
            "source": case["source"],
            "root": case["root"],
            "author": case["message"]["author"],
            "at": case["message"]["at"],
        } | sweep.failure(record.get(key), ctx.config.tick.interval_secs)
        failed["reason"] = str(error)
        record[key] = failed
        sweep.record(document, key, failed)
        return None
    draft, verdict, reason, by = answered
    # One round of disagreement per finding: a dispute the bot would hold again is left.
    if (
        (about := case.get("finding"))
        and draft["kind"] == "dispute"
        and draft["stance"] == "hold"
        and held_before(record, case, about)
    ):
        verdict, reason = "silent", ONE_ROUND
    if case.get("deferred") and draft.get("stance") == "hold":
        draft["reply"] += "\n\n" + defer.standing(case["deferred"])
    entry = _entry(case, draft, verdict, reason, by)
    sending = None
    if verdict == "recorded" and ctx.mode is Mode.LIVE:
        why = withheld(ctx, record, case)
        if why is None:
            sending = outbox(ctx, key, pr["number"], case | {"draft": draft})
        elif why == CAPPED:
            entry.update(verdict="held", reason=CAPPED)
    if sending:
        entry.update(verdict="sending", sending=sending)
    record[key] = entry
    told = sweep.record(document, key, entry)
    if sending:
        send(ctx, document, record, key, entry)
    return told


def run(pipeline: Pipeline, queue: Sequence[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Answers at most `per_tick` messages, oldest first, on pull requests whose head was
    reviewed. In the thread of a finding that stood the check of its ground, the bot gives at
    most `followup.max_rounds` replies, then stays silent and the finding stays blocking."""
    ctx = pipeline.ctx
    value = settings(ctx.config)
    if value.run is Running.OFF:
        return []
    done: list[tuple[str, dict[str, Any]]] = []
    document = ctx.store.document(DOCUMENT)
    live = value.run is Running.LIVE and ctx.mode is Mode.LIVE
    with ctx.store.lock("checks/conversations", timeout=10):
        record = ledger(ctx.store)
        # A reply left sending by an earlier tick goes out before any new one is written.
        for key, entry in list(record.items()):
            if entry.get("sending") and live:
                send(ctx, document, record, key, entry)
        if live:
            heads = {Snapshot.from_pr(pr).key: pr["head"]["sha"] for pr in queue}
            done += held(ctx, document, record, heads)
        for case in _unanswered(ctx, record, queue)[: value.per_tick]:
            if handled := _handled(ctx, document, record, case):
                done.append(handled)
    return done


def _line(key: str, entry: Mapping[str, Any]) -> str:
    return f"conversation {entry['verdict']}: {key} ({entry['kind']})"


SERVICE = Service("conversations", Phase.TALK, lambda pipeline, queue: run(pipeline, queue), _line)

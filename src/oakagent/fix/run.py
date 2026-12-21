"""One fix, end to end, recorded in its run folder. The request is agreed as criteria and the
failing check reproduced. Then rounds of a change made in the sandbox are held to the hard
barriers and scored by blind judges, until the gate passes or progress stalls. This module posts
and pushes nothing; `live` acts on the outcome."""

import dataclasses
import re
import shlex
import shutil
import threading
import urllib.parse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import ledger, prompts
from oakagent.basis import clock, diff, disk, errors, events, identity, stage, store
from oakagent.basis import schema as schemas
from oakagent.basis.agents import codex
from oakagent.basis.privacy import Visibility
from oakagent.basis.repository import Repository, read_patch
from oakagent.basis.stage import Agent
from oakagent.config import ChatMode, Config, Running
from oakagent.fix import barriers, criteria, draft, gate
from oakagent.fix.bench import Bench, applied, ci, configured, patch, suite
from oakagent.fix.criteria import Contract, Criterion
from oakagent.review import context, crosscheck, guard, run
from oakagent.review.context import Context
from oakagent.runners import select
from oakagent.threads import experiment

REQUEST = "fix-request"
CHECK = "fix-request-check"
GENERATE = "fix-generate"
JUDGE = "fix-judge"
ADVERSARY = "fix-adversary"
DESCRIBE = "fix-describe"
# A judge on this runtime runs through its own command line and login, not a stage session.
CODEX = "codex"
WOULD_OPEN = "would open a draft PR"
# The file beside a run that holds the describe stage's account of a change to the bot's own pull
# request.
DESCRIBED = "described.json"
# The file beside a run that holds the commits, each a patch with its message and title, that go
# on top of the bot's own pull request when the request asks for a commit of the change's own.
COMMITS = "commits.json"
# The file beside a run that holds the new message of the last commit of the bot's own pull
# request, when the request asks for one.
MESSAGE = "message.json"
# The feedback that makes a round judge `start` again as it is, with the evidence it pointed at.
REJUDGE = "rejudge"
QUESTION = "question"
NOTHING = "nothing to fix"
# A pull request the guard stops from running is not changed, since a fix runs its code.
HELD = "held"
# A pull request by an author who is not trusted, which a live fix has no judge for.
UNJUDGED = "not judged"
STRANGER = "the pull request's author is not trusted"
NOT_READY = "not ready"
# A request on an issue or pull request closed since, which a live fix leaves alone.
CLOSED = "closed"
# A request by someone who gets no posts, or on their pull request, which a live fix neither makes
# nor answers.
SILENT = "author gets no posts"
SUPERSEDED = "superseded"
UPSTREAM = "upstream"
# A file in the home's state that stops the fixes running before their next round, so a deploy
# need not wait hours for one. A stopped run resumes from its last round.
STOP = "stop-fix"


class Stopped(Exception):
    """A fix stopped before a round because `STOP` was in the home's state, or in one because the
    service was stopped. It is no operational error, so no sweep swallows it and the whole fix
    service ends."""


def stopping(home: Path) -> None:
    """Raises `Stopped` when `STOP` is in `home`'s state."""
    if (home / "state" / STOP).exists():
        raise Stopped(f"state/{STOP} stops the fixes; each resumes from its last round")


HISTORY_CHARS = 60_000
SHORT = (
    "\nYour last reply was cut off at the output limit. Read only what the criteria need, keep"
    " every reply and tool call short, and write result.json once, with your finished judgement:"
    " each defect in one short sentence, at most 8 of them."
)
NOTED = (
    "\nA judge of this same change was cut off at the output limit while deliberating, and"
    " notes.md holds the end of what it worked out. Take what it settled as a lead, not as fact:"
    " confirm in the diff or the repository anything your judgement rests on, settle only what it"
    " left open, keep every reply and tool call short, and write result.json once, with your"
    " finished judgement: each defect in one short sentence, at most 8 of them."
)
# The most characters of a cut judge's reasoning handed on, about 10,000 tokens, kept from its end.
MAX_NOTES = 40_000
OUTPUT = "result.json"
# The fresh turns a command-line judge gets after a reply refused for its shape.
REPAIRS = 2
REFUSED = (
    "\n\nYour previous reply was refused: {error}. Reply again with the whole JSON, corrected,"
    " as your last message, alone."
)


@dataclasses.dataclass(frozen=True)
class Case:
    """A change a trusted person asked for: where, by whom, in which words, and the conversation it
    was asked in, as `messages` and, in a finding's thread, the `finding`. `source` is the kind of
    message, and `root` is the first comment of the inline thread it was said in."""

    repo: str
    number: int
    author: str
    body: str
    conversation: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    source: str = "research"
    id: str = ""
    at: str = ""
    root: str = ""


@dataclasses.dataclass(frozen=True)
class Target:
    """The commit a change applies to: a pull request's head, or an issue's default branch."""

    sha: str
    holds: Visibility
    title: str
    base: str
    pr: Mapping[str, Any] | None
    closed: bool = False


def subject(
    settings: Config,
    bot: str,
    item: Mapping[str, Any],
    comments: Sequence[Mapping[str, Any]],
    case: Case,
) -> dict[str, Any]:
    """Returns the issue or pull request the request was made in: its title, and its description
    and earlier comments by the bot and trusted people only, since their words shape a change the
    bot may push."""

    def heard(said: Mapping[str, Any]) -> bool:
        login = (said.get("user") or {}).get("login")
        return settings.github.heard(login, said.get("author_association"), bot)

    earlier = [
        {"author": c["user"]["login"], "body": c.get("body") or "", "at": c.get("created_at")}
        for c in comments
        if heard(c)
        and str(c.get("id")) != case.id
        and (not case.at or c.get("created_at", "") < case.at)
    ]
    return {
        # A title is its author's words as much as the description is.
        "title": (item.get("title") or "") if heard(item) else "",
        "author": (item.get("user") or {}).get("login"),
        "description": (item.get("body") or "") if heard(item) else None,
        "comments": earlier,
    }


def with_subject(ctx: Context, case: Case) -> Case:
    """Returns `case` with the issue or pull request it was made in added to its conversation, as
    `subject` reads it."""
    item = ctx.github.get(f"/repos/{case.repo}/issues/{case.number}")
    comments = ctx.github.pages(f"/repos/{case.repo}/issues/{case.number}/comments")
    found = subject(ctx.config, ctx.identity.login, item, comments, case)
    return dataclasses.replace(case, conversation={**case.conversation, "subject": found})


def target(ctx: Context, case: Case) -> Target:
    """Returns the commit the change applies to, read from GitHub now: the pull request's current
    head, or the tip of the default branch for an issue."""
    issue = ctx.github.get(f"/repos/{case.repo}/issues/{case.number}")
    closed = issue.get("state") == "closed"
    if "pull_request" in issue:
        pr = ctx.github.get(f"/repos/{case.repo}/pulls/{case.number}")
        return Target(
            pr["head"]["sha"],
            context.visibility(pr),
            pr.get("title") or "",
            pr["head"]["ref"],
            pr,
            closed,
        )
    meta = ctx.github.get(f"/repos/{case.repo}")
    branch = urllib.parse.quote(meta["default_branch"], safe="")
    sha = ctx.github.get(f"/repos/{case.repo}/commits/{branch}")["sha"]
    return Target(
        sha,
        Visibility.of(meta.get("private")),
        issue.get("title") or "",
        meta["default_branch"],
        None,
        closed,
    )


def checkout(ctx: Context, case: Case, found: Target, root: Path) -> Repository:
    """Snapshots the tree the change applies to at `root/base`, with the pull request's diff
    beside it and, at `root/upstream`, the tree it branched from, where a guard must fail alone.
    Returns the clone that holds their history."""
    git = context.clone(ctx, case.repo)
    if found.pr:
        base = found.pr["base"]["sha"]
        git.fetch(case.number, refs=(base, found.sha))
        forked = git.merge_base(base, found.sha)
        disk.put(root / "diff.patch", git.diff(forked, found.sha))
        git.snapshot(forked, root / UPSTREAM)
    else:
        git.fetch(refs=(found.sha,))
    git.snapshot(found.sha, root / "base")
    return git


def capped(text: str, most: int = HISTORY_CHARS) -> str:
    """Returns `text` cut to its first `most` characters, with a marker saying it was cut."""
    return text if len(text) <= most else text[:most] + "\n[... cut ...]\n"


class Fixer:
    """The stages and the harness runs of one fix, all written under `root`. A `live` fixer acts on
    its outcome, so it needs a cross-provider judge. `answers` are the current contract's answers,
    which the judges read with its criteria."""

    answers: Sequence[criteria.Answer] = ()

    def __init__(
        self,
        ctx: Context,
        case: Case,
        found: Target,
        root: Path,
        git: Repository,
        *,
        live: bool = False,
    ) -> None:
        self.ctx, self.case, self.found, self.root, self.git = ctx, case, found, root, git
        self.live = live
        self.base = base = root / "base"
        # A pull request's own commits may already fix what a guard stops, so the guard is proven
        # alone on the tree the pull request branched from.
        self.upstream = root / UPSTREAM if (root / UPSTREAM).is_dir() else base
        self.lock = threading.Lock()
        self.settings = ctx.config.fix
        runner = select(
            base, jobs=ctx.config.runners.cargo_jobs, repo=case.repo, repos=ctx.config.runners.repos
        )
        commands = configured(self.settings.checks, case.repo)
        chosen = suite(runner, base) if commands is None else commands
        agent = ctx.agent.over(found.holds)
        # A tree with a change a model just wrote is code nobody trusts yet, and the base's checks
        # are compared with that tree's, so both run where the harness's commands do.
        self.bench = Bench(
            agent.execute,
            runner,
            [*chosen, *(c for c in ci(base) if c not in chosen)],
            self.settings.check_secs,
            prepare=agent.prefetch,
        )
        disk.write(
            root / "bench.json",
            {
                "runner": runner.name if runner else None,
                "checks": [list(c) for c in self.bench.commands],
            },
        )
        self.labels: dict[str, int] = {}

    def agent(self, mode: ChatMode | None, name: str) -> Agent:
        """Returns the agent for stage `name` on the mode's runtime, set for the target's
        visibility."""
        return self.ctx.agent_for(mode, {name}).over(self.found.holds)

    def prepare(
        self,
        name: str,
        files: Mapping[str, Any],
        trees: Mapping[str, Path],
        *,
        trusted_only: bool = False,
    ) -> Path:
        """Writes a stage's inputs under `stages/`: the request, its conversation, `files` and
        copies of `trees`."""
        with self.lock:
            self.labels[name] = self.labels.get(name, 0) + 1
            inputs = self.root / "stages" / f"{name}-{self.labels[name]}" / "input"
        inputs.mkdir(parents=True)
        disk.write(inputs / "meta.json", {"repo": self.case.repo})
        disk.write(inputs / "request.json", {"author": self.case.author, "body": self.case.body})
        if (self.root / "diff.patch").is_file() and "diff.patch" not in files:
            shutil.copyfile(self.root / "diff.patch", inputs / "diff.patch")
        self.conversation(inputs, trusted_only=trusted_only)
        for file, value in files.items():
            (disk.put if isinstance(value, str) else disk.write)(inputs / file, value)
        for folder, tree in trees.items():
            shutil.copytree(tree, inputs / folder, symlinks=True)
        return inputs

    def ask(
        self,
        name: str,
        mode: ChatMode | None,
        files: Mapping[str, Any],
        trees: Mapping[str, Path],
        validate: Any,
        note: str = "",
    ) -> tuple[Any, Path]:
        """Runs one stage over its inputs, with `note` closing its message. The copies of `trees`
        are removed once it ends, and its record stays."""
        inputs = self.prepare(name, files, trees)
        prompt = prompts.message(name, bot=self.ctx.config.identity.login) + note
        try:
            return self.agent(mode, name).run(
                inputs,
                name,
                prompt,
                validate,
                with_references=False,
                repo=self.case.repo,
                schema=name,
            )
        finally:
            for place in [inputs, *inputs.parent.glob("attempt-*")]:
                for folder in trees:
                    disk.remove_tree(place / folder)

    def codex(
        self, mode: ChatMode, name: str, files: Mapping[str, Any], tree: Path, validate: Any
    ) -> Any:
        """Runs a judge of `fix.judges` on the Codex command line."""
        settings = self.ctx.config
        checker = crosscheck.Checker(
            codex.Codex(settings.crosscheck, reasoning=settings.models.crosscheck_reasoning),
            "codex",
            mode.model,
            hosts=settings.crosscheck.codex_hosts,
        )
        value, _, failures = self.external(name, files, tree, validate, [checker])
        if value is None:
            raise errors.ProviderError("; ".join(failures) or "codex gave no judgement")
        return value

    def external(
        self,
        name: str,
        files: Mapping[str, Any],
        tree: Path,
        validate: Any,
        checkers: Sequence[crosscheck.Checker],
    ) -> tuple[Any, dict[str, Any] | None, list[str]]:
        """Runs a judge on a command line holding its own login, as the review's crosscheck does.
        Returns the first judgement of `checkers` that the schema and `validate` accept, from a
        read-only turn that reaches only its provider, with the tool and model that gave it; else
        None and each failure. A reply refused for its shape is asked for again in a fresh turn
        told why, at most `REPAIRS` times. The judge holds a login, so it reads only trusted
        people's words, and judges no pull request whose author is not trusted: its tree and its
        history are that person's words."""
        if strangers(self.ctx.config, self.found.pr):
            return None, None, [STRANGER]
        inputs = self.prepare(name, files, {"repo": tree}, trusted_only=True)
        bot = self.ctx.config.identity.login
        shape = prompts.schema(name)
        disk.write(inputs / stage.schema_file(OUTPUT), schemas.shown(shape))
        prompt = (
            prompts.contract(name, bot=bot).rstrip()
            + "\n\n"
            + prompts.message(name, bot=bot).replace("write result.json", "reply")
            + f"\nReply with the JSON that {OUTPUT} would hold, as your last message, alone; it"
            f" conforms to the JSON Schema in {stage.schema_file(OUTPUT)}."
        )

        def accept(value: Any) -> Any:
            fixed, _ = schemas.normalize(value, shape)
            if failed := schemas.check(fixed, shape):
                raise errors.SchemaError(failed)
            return validate(fixed, inputs)

        failures: list[str] = []
        try:
            for checker in checkers:
                told = ""
                for _ in range(REPAIRS + 1):
                    refused: list[str] = []
                    value, failed = crosscheck.check(
                        self.ctx,
                        inputs,
                        prompt + told,
                        lambda v, refused=refused: refusing(accept, v, refused),
                        [checker],
                        repo=self.case.repo,
                        holds=self.found.holds,
                        schema=name,
                        stage_name=name,
                    )
                    if value is not None:
                        tag = value.pop("checker")
                        return accept(value), tag, failures
                    failures += failed
                    slips = refused or [f for f in failed if "invalid JSON" in f]
                    if not slips:
                        break
                    told = REFUSED.format(error=slips[-1])
        finally:
            disk.remove_tree(inputs / "repo")
        return None, None, failures

    def conversation(self, inputs: Path, *, trusted_only: bool = False) -> None:
        """Writes only the messages the bot and trusted people wrote, as `subject` keeps only
        theirs, because the conversation shapes a change the bot may push. Over private code, or
        for a session holding a login, the inputs are held as trusted."""
        given = dict(self.case.conversation)
        kept, left = self.ctx.config.github.kept(
            given.get("messages", []), self.ctx.identity.login, lambda m: (m["author"], None)
        )
        heard = given | {"messages": kept}
        if self.found.holds is Visibility.PRIVATE or trusted_only:
            stage.hold_trusted(inputs, {"context.json": heard}, {"comments": left})
        else:
            disk.write(inputs / "context.json", heard)

    def history(self, paths: Sequence[str]) -> str:
        """Returns the recent commits that touched `paths`, with their diffs. Without `paths`, it
        returns the tree's recent commits with the files each changed."""
        sha = self.found.sha
        if not paths:
            return capped(self.git.git("log", "-n", "15", "--stat", "--date=short", sha))
        return capped(self.git.git("log", "-n", "12", "-p", "--date=short", sha, "--", *paths))

    def since_request(self) -> str:
        """Returns the diff between the head the request was written on and the tree now."""
        if not self.case.at:
            return ""
        then = self.git.git("rev-list", "-1", f"--before={self.case.at}", self.found.sha)
        return (
            capped(self.git.diff(then, self.found.sha)) if then and then != self.found.sha else ""
        )

    def context(self) -> dict[str, str]:
        """Returns the tree's past for a request stage: recent commits, and the change since the
        request was written, when there is one."""
        found = {"history.txt": self.history([])}
        if since := self.since_request():
            found["since-request.patch"] = since
        return found

    def contract(
        self, revising: Mapping[str, Any] | None = None
    ) -> tuple[Contract, dict[str, Any] | None]:
        """Returns the criteria, checked once by an independent stage and written again once when
        that stage objects. Criteria still read as beyond the request are left out. A request with
        a part still missing becomes a question in the criteria's own words. `revising` gives
        criteria written before and an objection to them, to write them again from."""
        past = self.context()
        said = criteria.words(self.case.body, self.case.conversation.get("subject"))

        def validate(value: Any, work: Path) -> Contract:
            return self.answered(criteria.contract(value, work, said))

        written, _ = self.ask(
            REQUEST,
            self.settings.request,
            {**past, **(revising or {})},
            {"repo": self.base},
            validate,
        )
        checked = None
        for again in (False, True):
            if written["outcome"] != "criteria":
                return written, checked
            ids = [c["id"] for c in written["criteria"]]
            asked = explicit(written)
            checked, _ = self.ask(
                CHECK,
                self.settings.request_check,
                {"criteria.json": written["criteria"], **asking(written), **past},
                {"repo": self.base},
                lambda v, w, ids=ids, asked=asked: criteria.check(v, ids, asked),
            )
            if criteria.agreed(checked):
                return written, checked
            if not again:
                written, _ = self.ask(
                    REQUEST,
                    self.settings.request,
                    {
                        "criteria.json": written["criteria"],
                        **asking(written),
                        "objection.json": checked,
                        **past,
                    },
                    {"repo": self.base},
                    validate,
                )
        extra = set(checked["extra"])
        kept = [c for c in written["criteria"] if c["id"] not in extra]
        if not checked["missing"] and extra and kept:
            # The checker read these criteria as beyond the request, so the change leaves them
            # out.
            return written | {"criteria": kept, "dropped": sorted(extra)}, checked
        says = {c["id"]: c["says"] for c in written["criteria"]}
        question = " ".join(
            [
                *checked["missing"],
                *(f"Should the change also do this: {says[i]}" for i in sorted(extra)),
            ]
        )
        return {
            "outcome": QUESTION,
            "criteria": written["criteria"],
            "question": question or checked["reason"],
            "reproduce": None,
        }, checked

    def answered(self, contract: Contract) -> Contract:
        """Returns `contract` once each command its answers cite, run again in the bench on a copy
        of the base, printed the words its answer quotes. Raises `ContractError` otherwise, so the
        request stage answers again."""
        answers = contract.get("answers", [])
        commands = [(a["ask"], e) for a in answers for e in a["evidence"] if "argv" in e]
        if not commands:
            return contract
        place = self.root / "answers"
        disk.remove_tree(place)
        tree = place / "bench" / "repo"
        applied(self.base, "", tree)
        try:
            self.bench.prepare(tree)
            for number, (ask, item) in enumerate(commands, 1):
                done = self.bench.output(item["argv"], tree, place / f"run-{number}.log")
                if done is None or not criteria.spoken(item["quote"], done.out + done.err):
                    raise errors.ContractError(
                        f"the answer to {ask} quotes words {shlex.join(item['argv'])} did not print"
                    )
        finally:
            disk.remove_tree(place / "bench")
        return contract

    def generate(
        self,
        listed: Sequence[Criterion],
        start: str,
        feedback: Mapping[str, Any] | None,
        place: Path,
    ) -> tuple[str, dict[str, Any]]:
        """Returns a change as a diff from the base, with the evidence the generator points at.
        The generator works in the base with `start`, the last attempt, applied, or in the bare
        base when `start` does not apply. Its own account goes to the record, never to a judge."""
        current = place / "start"
        if not applied(self.base, start, current):
            applied(self.base, "", current)
        ids = [c["id"] for c in listed]
        made: list[str] = []

        def validate(value: Any, work: Path) -> Any:
            found = {
                "summary": str(value.get("summary", "")),
                "evidence": gate.pointers(value, ids),
            }
            made[:] = [patch(self.base, work / "checkout", place)]
            return found

        named = sorted({p for c in listed for p in c["paths"] if not set("*?[") & set(p)})
        files: dict[str, Any] = {"criteria.json": list(listed), "history.txt": self.history(named)}
        if feedback:
            files["feedback.json"] = feedback
        try:
            value, _ = self.ask(
                GENERATE, self.settings.generate, files, {"checkout": current}, validate
            )
        finally:
            disk.remove_tree(current)
        return made[0], value

    def judge(
        self, listed: Sequence[Criterion], change: str, results: Mapping[str, Any], tree: Path
    ) -> tuple[list, dict[str, Any], list[dict[str, Any]]]:
        """Returns each judge's scores, the cross-provider judge's last, then that judge's record
        and the model each stage judge ran on. Each judge is blind to the generator's account and to
        the other judges."""
        modes: Sequence[ChatMode | None] = self.settings.judges or (None,)
        stages = [(mode, JUDGE) for mode in modes]
        if self.settings.adversary:
            stages.append((self.settings.adversary, ADVERSARY))
        made = [self.judged(mode, listed, change, results, tree, name) for mode, name in stages]
        scores, crossed = self.cross(listed, change, results, tree)
        found = [score for score, _ in made] + ([scores] if scores is not None else [])
        return found, crossed, [by for _, by in made]

    def describe(self, change: str) -> dict[str, Any]:
        """Returns the title, why and `closes` of the change the pull request carries, written from
        its code by `fix.generate`'s model. A description about anything but the code is refused,
        then repaired."""
        touched = sorted(f.path for f in diff.files(change) if f.path)
        files = {"diff.patch": change, "history.txt": self.history(touched)}

        def validate(value: Any, work: Path) -> Any:
            return draft.described(value)

        return self.ask(DESCRIBE, self.settings.generate, files, {}, validate)[0]

    def panel(self) -> list[str]:
        """Returns the stage judges a round is judged by now, without the cross-provider judge."""
        modes = self.settings.judges or (None,)
        return [JUDGE] * len(modes) + ([ADVERSARY] if self.settings.adversary else [])

    def judging(
        self, listed: Sequence[Criterion], change: str, results: Mapping[str, Any]
    ) -> tuple[dict[str, Any], Any]:
        """Returns the files every judge reads, with the history of the files the change touches
        and the answers to the request's questions, and the check of a judge's scores."""
        touched = sorted(f.path for f in diff.files(change) if f.path)
        files = {
            "criteria.json": list(listed),
            "diff.patch": change,
            "results.json": results,
            "history.txt": self.history(touched),
        }
        if self.answers:
            files["answers.json"] = list(self.answers)
        ids = [c["id"] for c in listed]

        def validate(value: Any, work: Path) -> Any:
            return gate.scores(value, ids)

        return files, validate

    def judged(
        self,
        mode: ChatMode | None,
        listed: Sequence[Criterion],
        change: str,
        results: Mapping[str, Any],
        tree: Path,
        name: str = JUDGE,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Returns one judge's scores and the model that gave them. A judge that gives no usable
        judgement after its retries and the fallback judges the same change again. A failure to
        judge says nothing about the change, so it never becomes a score. Only the run's deadline
        ends the retrying, and the interrupted round is made again when the run resumes."""
        unjudged = 0
        while True:
            by: dict[str, Any] = {"stage": name, "model": mode.model if mode else None}
            try:
                found = self.judge_one(mode, listed, change, results, tree, name, by)
            except errors.ContractError:
                unjudged += 1
                deadline = self.ctx.deadline
                deadline.stop.wait(min(60.0, 10.0 * unjudged, deadline.left()))
                deadline.remaining()
                continue
            return found, by | ({"unjudged": unjudged} if unjudged else {})

    def judge_one(
        self,
        mode: ChatMode | None,
        listed: Sequence[Criterion],
        change: str,
        results: Mapping[str, Any],
        tree: Path,
        name: str = JUDGE,
        by: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Returns one judge's scores of `change`. `name` is the judge's stage, the adversary's
        included. A reply cut off at the output limit is asked for again in a fresh session, then
        given to `fix.judge_fallback`'s model. Each retry gets the reasoning of the cut replies in
        notes.md, so it goes on from there instead of deliberating again. A reply still refused
        after its repair turns, such as a placeholder written before the judging, also goes to the
        fallback. `by` records which of these happened."""
        files, validate = self.judging(listed, change, results)
        if mode and mode.runtime == CODEX:
            return self.codex(mode, name, files, tree, validate)
        by = {} if by is None else by
        notes, note = "", ""
        for _ in range(2):
            given = {**files, "notes.md": notes} if notes else files
            try:
                return self.ask(name, mode, given, {"repo": tree}, validate, note)[0]
            except errors.CutOff as error:
                by["cut_off"] = by.get("cut_off", 0) + 1
                notes = noted(notes, error.stage)
            except errors.ContractError as error:
                by["refused"] = str(error)
            note = NOTED if notes else SHORT
        fallback = self.settings.fallback()
        by |= {"model": fallback.model if fallback else None, "fallback": True}
        given = {**files, "notes.md": notes} if notes else files
        return self.ask(name, fallback, given, {"repo": tree}, validate, note)[0]

    def cross(
        self, listed: Sequence[Criterion], change: str, results: Mapping[str, Any], tree: Path
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Runs the judge on a provider other than the stages': the review crosscheck's command
        lines in their order, Codex and then the Claude fallback. When none can judge, a fix that
        would act tries once more, then fails, to be made again on the next run. A dry fix records
        the failure and goes on."""
        files, validate = self.judging(listed, change, results)
        checkers = crosscheck.external(self.ctx.config)
        scores, checker, failures = self.external(JUDGE, files, tree, validate, checkers)
        if scores is None and self.live:
            # The judge is tried once more, since failing here loses the whole run and every
            # round it made.
            scores, checker, again = self.external(JUDGE, files, tree, validate, checkers)
            failures += [failure for failure in again if failure not in failures]
        if scores is None:
            reason = "; ".join(failures) or "no command-line checker is configured"
            if self.live:
                raise errors.ProviderError(f"no cross-provider judge: {reason}")
            return None, {"status": "unavailable", "reason": reason}
        return scores, {"status": "judged", **(checker or {})}

    def baseline(
        self, reproduce: criteria.Verify | None
    ) -> tuple[dict[str, bool | None], bool | None]:
        """Runs the suite on the base, and the reproducing check there."""
        place = self.root / "baseline"
        bench = place / "bench"
        tree = bench / "repo"
        applied(self.base, "", tree)
        try:
            checks = self.bench.checks(tree, place / "checks")
            failing = None
            if reproduce:
                # As in `round`: the suite may have written anywhere in `bench`.
                disk.remove_tree(bench)
                applied(self.base, "", tree)
                ran = self.bench.run(tree, place / "reproduce", [reproduce])
                failing = ran[gate.key(reproduce)]
        finally:
            disk.remove_tree(bench)
        return checks, failing

    def round(
        self,
        number: int,
        contract: Contract,
        start: str,
        feedback: Mapping[str, Any] | None,
        before: Mapping[str, bool | None],
    ) -> dict[str, Any]:
        """Makes and checks one attempt from scratch. The barriers come first, and only a change
        that holds every one of them goes to the judges."""
        listed = contract["criteria"]
        self.answers = contract.get("answers", [])
        place = self.root / "rounds" / f"{number:02d}"
        place.mkdir(parents=True)
        entry: dict[str, Any] = {"round": number}
        try:
            if feedback and REJUDGE in feedback:
                change, generated = start, feedback[REJUDGE]
            else:
                change, generated = self.generate(listed, start, feedback, place)
        except errors.OPERATIONAL as error:
            if self.ctx.deadline.stopped:
                raise
            change, generated = "", {"summary": "", "evidence": {}, "error": str(error)}
        disk.put(place / "patch.diff", change)
        disk.write(place / "generated.json", generated)
        held: dict[str, barriers.Barrier] = {
            barriers.SCOPE: barriers.scope(
                change, listed, self.settings.max_patch_lines, cited(feedback, self.base)
            ),
            barriers.TESTS_KEPT: barriers.tests_kept(change),
        }
        # The checks may write anywhere in `bench`, so each new copy of the tree starts in a fresh
        # one: the host's own git never runs in a folder a pull request's code wrote.
        bench = place / "bench"
        tree = bench / "repo"
        bench.mkdir()
        ran: dict[str, bool | None] = {}
        after: dict[str, bool | None] = {}
        if not change.strip() or not applied(self.base, change, tree):
            held[barriers.APPLIES] = barriers.broken("the change is empty or does not apply")
        else:
            held[barriers.APPLIES] = barriers.held()
            reproduce = contract["reproduce"]
            wanted = gate.runs(listed, generated["evidence"]) + ([reproduce] if reproduce else [])
            after = self.bench.checks(tree, place / "checks")
            disk.remove_tree(bench)
            applied(self.base, change, tree)
            ran = self.bench.run(tree, place / "verify", wanted)
            held |= logged(barriers.regressions(before, after), self.bench, place / "checks")
            if reproduce:
                held[barriers.REPRODUCED] = barriers.reproduced(ran.get(gate.key(reproduce)))
            if guard := next((c for c in listed if c.get("guard")), None):
                entry["guard"] = self.proven(guard, change, ran, place)
                held[barriers.GUARD] = barriers.guarded(
                    entry["guard"]["whole"], entry["guard"]["alone"]
                )
        found = gate.evidence(listed, generated["evidence"], ran, change)
        results = {
            "checks_before": before,
            "checks_after": after,
            "barriers": held,
            "evidence": found,
        }
        judged: list = []
        if not barriers.failed(held):
            disk.remove_tree(bench)
            applied(self.base, change, tree)
            judged, entry["cross"], entry["judged_by"] = self.judge(listed, change, results, tree)
            entry["judged_with"] = rules()
        disk.remove_tree(bench)
        decided = gate.decide(found, judged, held)
        entry |= {
            "patch": change,
            "met": sorted(id for id, e in found.items() if e["met"]),
            "failed": barriers.failed(held),
            "passed": sorted(barriers.passed(held)),
            "barriers": held,
            "evidence": found,
            "checks": after,
            "ran": ran,
            "judges": judged,
            "lowest": gate.lowest(judged),
            "decision": decided,
            "changed": changes(start, change),
        }
        disk.write(place / "round.json", {k: v for k, v in entry.items() if k != "patch"})
        events.emit(
            self.ctx.store.root,
            "fix-round",
            repo=self.case.repo,
            number=self.case.number,
            request=self.case.id,
            run=self.root.name,
            round=number,
            lowest=entry["lowest"],
            passed=decided["passed"],
        )
        return entry

    def proven(
        self, guard: Criterion, change: str, ran: Mapping[str, bool | None], place: Path
    ) -> dict[str, Any]:
        """Returns the guard's check with the whole change, as `ran` holds it, and with only the
        change's edits to the guard's paths applied to the upstream tree, run in a fresh folder.
        A check that fails there keeps the lines its failure printed, for the reply."""
        key, tree = gate.key(guard["verify"]), place / "alone" / "repo"
        only, alone = barriers.alone(change, guard), None
        try:
            if only.strip() and applied(self.upstream, only, tree):
                alone = self.bench.run(tree, place / "guard", [guard["verify"]])
        finally:
            disk.remove_tree(place / "alone")
        found = {
            "criterion": guard["id"],
            "whole": ran.get(key),
            "alone": None if alone is None else alone[key],
        }
        if found["alone"] is False:
            found["failing"] = failure(disk.peek(place / "guard" / "run-1.log") or "", tree)
        return found

    def iterate(
        self,
        contract: Contract,
        before: Mapping[str, bool | None],
        earlier: Sequence[dict[str, Any]] = (),
        told: Sequence[dict[str, Any]] = (),
    ) -> dict[str, Any]:
        """Runs rounds until the gate passes or the ceiling is reached. Each round starts from the
        best attempt so far, with the judges' critique of it, so a worse round is dropped. The
        first round of a resumed or continued run starts the same way.
        After `fix.stall_rounds` rounds in a row without progress, the run starts again from the
        best attempt, with every fault every round so far found. The `earlier` rounds of an
        interrupted or continued run, with its `told` progress, count as this run's first ones,
        and a continued run gets `fix.max_rounds` more."""
        listed = contract["criteria"]
        progress, entries, log = gate.Progress(), list(earlier), list(told)
        start, feedback, reason = "", None, None
        restarted = {item["after_round"] for item in log if "restart" in item}
        most = self.settings.max_rounds + max(
            (item["at_round"] - 1 for item in log if "continued" in item), default=0
        )
        for entry in entries:
            entry["progress"] = progress.advance(
                set(entry["met"]), set(entry["passed"]), entry["judges"]
            )
            if entry["round"] in restarted:
                progress.still = 0
        if entries:
            # The progress is written before any round, so a run stopped before its first round
            # still hands the next run the origin of its rounds, and with it the ceiling.
            disk.write(self.root / "progress.json", log)
            best = max(entries, key=gate.rank)
            start = best["patch"] if usable(best) else ""
            feedback = critique(best, listed)
            judged_by = [by.get("stage") for by in best.get("judged_by", [])]
            changed = judged_by != self.panel() or best.get("judged_with") != rules()
            if start and judged_by and changed:
                # The judges or their rules changed since the best attempt was judged, so its
                # critique may hold faults no judge finds now. The attempt is judged again as it is
                # before anything new is made.
                place = self.root / "rounds" / f"{best['round']:02d}" / "generated.json"
                feedback = {REJUDGE: disk.read(place, {"summary": "", "evidence": {}})}
            reason = gate.stop(entries[-1]["decision"]["passed"], len(entries), most=most)
        since, short = 0, 0
        seen: set[tuple[str, str]] = set()
        declined: set[tuple[str, str]] = set()
        while reason is None:
            stopping(self.ctx.home)
            entry = self.round(len(entries) + 1, contract, start, feedback, before)
            entry["progress"] = progress.advance(
                set(entry["met"]), set(entry["passed"]), entry["judges"]
            )
            entries.append(entry)
            log.append(summary(entry))
            reason = gate.stop(entry["decision"]["passed"], len(entries), most=most)
            missing = [d for d in gate.beyond(entry, listed) if part(d) not in declined]
            named = {part(d) for d in missing}
            short, seen = (short + 1 if named & seen else int(bool(named))), named
            stalled = progress.still >= self.settings.stall_rounds
            revised = None
            if reason is None and short >= 2:
                short, revised = 0, self.revise(contract, missing)
                # A part the check left out is never asked for again in this run.
                declined |= set() if revised else named
            if revised:
                revisions = sum("revised" in item for item in log)
                old, contract, listed = listed, revised, revised["criteria"]
                best = max(entries[since:], key=gate.rank)
                start = best["patch"] if usable(best) else ""
                feedback = critique(best, old)
                progress, since, short = gate.Progress(), len(entries), 0
                log.append(revision(revisions + 1, old, listed, len(entries)))
                disk.write(self.root / "criteria.json", contract)
            elif stalled:
                best = max(entries[since:], key=gate.rank)
                restart = sum("restart" in item for item in log) + 1
                start = best["patch"] if usable(best) else ""
                feedback = gathered([best, *reversed(entries[since:])], listed) | {
                    "restart": "best"
                }
                progress.still = 0
                log.append({"restart": restart, "from": "best", "after_round": len(entries)})
            else:
                best = max(entries[since:], key=gate.rank)
                start = best["patch"] if usable(best) else ""
                feedback = critique(best, listed)
            disk.write(self.root / "progress.json", log)
        best = entries[-1] if reason == gate.READY else max(entries[since:], key=gate.rank)
        return {
            "stop": reason,
            "rounds": len(entries),
            "best": best,
            "last": entries[-1],
            "contract": contract,
        }

    def revise(self, contract: Contract, missing: Sequence[Mapping[str, str]]) -> Contract | None:
        """Returns the criteria written again, with the defects the judges found outside them as the
        objection, and checked as at first. Returns None when nothing changes or the answer has no
        criteria at all."""
        objection = {
            "covers": False,
            "missing": [f"{d['what']} ({d['where']})" for d in missing],
            "extra": [],
            "reason": "the judges found these missing, outside every criterion's paths",
        }
        revised, _ = self.contract(
            {"criteria.json": contract["criteria"], **asking(contract), "objection.json": objection}
        )
        if revised["outcome"] != "criteria" or said(revised["criteria"]) == said(
            contract["criteria"]
        ):
            return None
        return revised


def asking(contract: Mapping[str, Any]) -> dict[str, Any]:
    """Returns the asks and answers of a contract as the files a stage reads beside its criteria,
    none for a contract from before asks."""
    return {f"{k}.json": contract[k] for k in ("asks", "answers") if contract.get(k) is not None}


def explicit(contract: Mapping[str, Any]) -> list[str]:
    """Returns the criteria serving an ask the request makes in its own words, a change or a
    question, as against a gap ask the request stage adds."""
    quoted = {a["id"] for a in contract.get("asks", []) if a["kind"] != "gap"}
    return [c["id"] for c in contract["criteria"] if quoted & set(c.get("asks", []))]


def part(defect: Mapping[str, str]) -> tuple[str, str]:
    """Returns the key that identifies a defect across rounds: its `where` and `what` fields."""
    return defect["where"], defect["what"]


def said(listed: Sequence[Criterion]) -> list[tuple[str, list[str]]]:
    """Returns the criteria without their ids and checks, so two lists compare by their statements
    and paths."""
    return [(c["says"], c["paths"]) for c in listed]


def revision(
    number: int, old: Sequence[Criterion], new: Sequence[Criterion], after: int
) -> dict[str, Any]:
    """Returns the criteria a revision added and removed, each by its `says`."""
    before, now = {c["says"] for c in old}, {c["says"] for c in new}
    return {
        "revised": number,
        "added": [c["says"] for c in new if c["says"] not in before],
        "removed": [c["says"] for c in old if c["says"] not in now],
        "after_round": after,
    }


def usable(entry: Mapping[str, Any]) -> bool:
    """Returns whether a round's change is one a next round can start from."""
    return bool(entry["patch"].strip()) and barriers.APPLIES not in entry["failed"]


def gathered(entries: Sequence[Mapping[str, Any]], listed: Sequence[Criterion]) -> dict[str, Any]:
    """Returns every distinct fault `entries` found, in their order, each once. The first entry,
    the best attempt, always counts. Another counts only with a change that applies, since an
    empty or broken change shows only that nothing was made, not the gaps of the best attempt."""
    found: dict[str, Any] = {"unmet": [], "barriers": {}, "critiques": []}
    seen: set[tuple[Any, ...]] = set()
    for entry in [*entries[:1], *(e for e in entries[1:] if usable(e))]:
        said = critique(entry, listed)
        for item in said["unmet"]:
            if ("unmet", item["id"]) not in seen:
                seen.add(("unmet", item["id"]))
                found["unmet"].append(item)
        for name, detail in said["barriers"].items():
            found["barriers"].setdefault(name, detail)
        for item in said["critiques"]:
            if (named := (item["judge"], item["dimension"], item["reason"])) not in seen:
                seen.add(named)
                found["critiques"].append(item)
    return found


# The most characters of a failing check's log a barrier carries to the next round, from its end.
CHECK_LOG = 4_000
# The most lines of a guard's failure on the base the reply quotes, and the lines it prefers.
FAILURE_LINES = 6
FAILED = re.compile(r"error|fail", re.I)


def logged(
    held: dict[str, barriers.Barrier], bench: Bench, logs: Path
) -> dict[str, barriers.Barrier]:
    """Adds the end of its log to each check in `held` that broke, so the next round reads why it
    failed and not only that it did. The checks log in the order `bench` runs them."""
    for number, command in enumerate(bench.commands, 1):
        name = barriers.CHECK + shlex.join(command)
        if name in held and not held[name]["passed"]:
            log = disk.peek(logs / f"run-{number}.log") or ""
            if log:
                held[name] = barriers.broken(f"{held[name]['detail']}:\n{log[-CHECK_LOG:]}")
    return held


def commits(change: str, listed: Sequence[Criterion]) -> list[str]:
    """Returns the patches a change is committed as, in order: the fix, then the guard's rule, so
    each commit passes and the rule lands on a tree it holds on. A change without a guard, or all
    fix or all rule, is one commit."""
    guard = next((c for c in listed if c.get("guard")), None)
    split = [barriers.rest(change, guard), barriers.alone(change, guard)] if guard else []
    return split if split and all(p.strip() for p in split) else [change]


def failure(log: str, tree: Path) -> str:
    """Returns the lines of a check's log, between its command line and its exit code, that say
    why it failed: the first `FAILURE_LINES` distinct ones naming an error or a failure, else its
    last ones. The tree's own path reads `.`, so no folder of the host is shown."""
    said = experiment.masked(log, tree).splitlines()[1:-1]
    lines = list(dict.fromkeys(line.strip() for line in said if line.strip()))
    named = [line for line in lines if FAILED.search(line)]
    return "\n".join(named[:FAILURE_LINES] or lines[-FAILURE_LINES:])


# A file a judge names in its reason, as `path` or `path:line`.
NAMED_FILE = re.compile(r"(?<![\w/.-])([\w.-]+(?:/[\w.-]+)*\.[A-Za-z0-9]+)(?::\d+(?:-\d+)?)?")


def cited(feedback: Mapping[str, Any] | None, tree: Path) -> list[str]:
    """Returns the files of `tree` the judges' critiques in `feedback` name. A round may touch them
    though no criterion names them, since a file independent judges say the change must update is
    not beyond the request."""
    reasons = [str(c.get("reason", "")) for c in (feedback or {}).get("critiques", [])]
    named = {m.group(1) for reason in reasons for m in NAMED_FILE.finditer(reason)}
    found = []
    for path in sorted(named):
        if ".." not in Path(path).parts and (opened := disk.under(tree, path)) is not None:
            opened.close()
            found.append(path)
    return found


def rules() -> str:
    """Returns a digest of the judges' prompts, so a round judged under other rules is known."""
    return prompts.digest([JUDGE, f"messages/{JUDGE}", ADVERSARY, f"messages/{ADVERSARY}"])


def own(ctx: Context, case: Case, pr: Mapping[str, Any]) -> bool:
    """Returns whether a fix opened the pull request from a repository of the bot's own. The
    account may be a person's, so its login alone does not make a pull request the bot's."""
    bot, head = ctx.config.identity.login, pr["head"].get("repo") or {}
    return (
        identity.author(pr) == bot
        and (head.get("owner") or {}).get("login") == bot
        and ledger.opened_for_fix(ctx.store, case.repo, case.number)
    )


def noted(notes: str, stage: Path | None) -> str:
    """Returns `notes` followed by the reasoning and text of every reply cut in `stage`, oldest
    first, kept to the last `MAX_NOTES` characters. The next judge goes on from that reasoning."""
    said = [notes] if notes else []
    kept = sorted(stage.glob("attempt-*/truncated-reply.json")) if stage else []
    for reply in (disk.read(path, {}) for path in kept):
        parts = reply.get("parts", []) if isinstance(reply, dict) else []
        said += [
            part["text"]
            for part in parts
            if isinstance(part, dict)
            and part.get("type") in ("reasoning", "text")
            and isinstance(part.get("text"), str)
            and part["text"].strip()
        ]
    return "\n\n".join(said)[-MAX_NOTES:]


def refusing(accept: Any, value: Any, refused: list[str]) -> Any:
    """Returns `accept(value)`, and appends the reason to `refused` when it refuses the reply's
    shape."""
    try:
        return accept(value)
    except errors.ContractError as error:
        refused.append(str(error))
        raise


def changes(before: str, after: str) -> dict[str, Any]:
    """Returns the files a round changed in the attempt it started from, and its patch's size in
    lines."""

    def counted(text: str) -> dict[str, str]:
        return {f.path or "": f.text for f in diff.files(text)}

    old, new = counted(before), counted(after)
    return {
        "files": sorted(p for p in old.keys() | new.keys() if old.get(p) != new.get(p)),
        "lines": sum(
            line.kind is not diff.Kind.CONTEXT for f in diff.files(after) for line in f.lines()
        ),
    }


def critique(entry: Mapping[str, Any], listed: Sequence[Criterion]) -> dict[str, Any]:
    """Returns every failure of a round for the next one: unmet criteria, failing barriers and
    checks, and every judge's reason for a score below 10."""
    says = {c["id"]: c["says"] for c in listed}
    return {
        "unmet": [
            {"id": id, "says": says.get(id, ""), "evidence": e["evidence"]}
            for id, e in entry["evidence"].items()
            if not e["met"]
        ],
        "barriers": {name: entry["barriers"][name]["detail"] for name in entry["failed"]},
        "critiques": [
            {"judge": number, "dimension": name, "score": item["score"], "reason": item["reason"]}
            for number, judged in enumerate(entry["judges"], 1)
            for name, item in judged.items()
            if item["score"] < 10 and not gate.said(item.get("reason"))
        ],
    }


def summary(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Returns the round's line in the run log: its scores, met criteria, failed barriers and why
    it did not pass, without the patch."""
    return {
        "round": entry["round"],
        "met": entry["met"],
        "failed": entry["failed"],
        "scores": [{n: s["score"] for n, s in j.items()} for j in entry["judges"]],
        "changed": entry["changed"],
        "cross": entry.get("cross"),
        "progress": entry.get("progress"),
        "missing": entry["decision"]["missing"],
    }


def unjudged(settings: Config) -> str | None:
    """Returns why no cross-provider judge can run, or None when one is installed and set up."""
    reasons = []
    for checker in crosscheck.external(settings):
        if not crosscheck.installed(settings, checker):
            reasons.append(f"{checker.binary} missing")
            continue
        try:
            checker.ready()
            return None
        except errors.ConfigError as error:
            reasons.append(f"{checker.binary}: {error}")
    return "; ".join(reasons) or "no command-line checker is configured"


def interrupted(root: Path, case: Case, head: str) -> Path | None:
    """Returns the run before `root` of the same request on the same head, when it agreed its
    criteria and then either ended before its outcome, was cut, failed, or reached its ceiling not
    ready. A superseded run is passed over. A run that ended otherwise, or whose criteria the rules
    of today refuse, is never taken up again, so the request is agreed afresh."""
    for old in sorted((p for p in root.parent.iterdir() if p.is_dir() and p != root), reverse=True):
        asked = disk.read(old / "request.json", {})
        ended = disk.read(old / "outcome.json", {})
        if ended.get("decision") == SUPERSEDED:
            continue
        if (asked.get("repo"), asked.get("number"), asked.get("id")) != (
            case.repo,
            case.number,
            case.id,
        ):
            continue
        if (disk.read(old / "target.json", {}).get("head") or ended.get("head")) != head:
            return None
        cut = ended.get("decision") in (None, "error", NOT_READY)
        return old if cut and agreed(old) else None
    return None


def agreed(old: Path) -> bool:
    """Returns whether the run at `old` wrote criteria that today's rules still accept."""
    contract = disk.read(old / "criteria.json", None)
    if not isinstance(contract, dict):
        return False
    asks = [str(a.get("id")) for a in contract.get("asks", []) if isinstance(a, dict)] or None
    try:
        for number, item in enumerate(contract.get("criteria", []), 1):
            criteria.criterion(item, number, asks)
    except errors.ContractError:
        return False
    return True


def resumed(old: Path, root: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Copies the rounds `old` completed under `root` and returns them in order, with the progress
    `old` recorded for them, closed by the round where this run takes them up."""
    entries: list[dict[str, Any]] = []
    while (old / "checks-before.json").is_file():
        place = old / "rounds" / f"{len(entries) + 1:02d}"
        if not (place / "round.json").is_file():
            break
        shutil.copytree(place, root / "rounds" / place.name)
        patch = read_patch(place / "patch.diff") if (place / "patch.diff").is_file() else ""
        entries.append(disk.read(place / "round.json") | {"patch": patch})
    if not entries:
        return [], []
    told = [
        item
        for item in disk.read(old / "progress.json", [])
        if item.get("round", item.get("after_round", item.get("at_round", 1) - 1)) <= len(entries)
    ]
    how = (
        "continued"
        if disk.read(old / "outcome.json", {}).get("decision") == NOT_READY
        else "resumed"
    )
    return entries, [*told, {how: str(old), "at_round": len(entries) + 1}]


def runs(ctx: Context, case: Case) -> Path:
    """Returns the folder of the runs made for the request's issue or pull request."""
    return ctx.home / "runs" / "fix" / run.folder(case.repo, case.number)


def begun(ctx: Context, case: Case) -> tuple[Path, dict[str, Any]]:
    """Makes a new run's folder, with the request in it, and returns it with an outcome that names
    only the run."""
    root = runs(ctx, case) / store.uuid7()
    root.mkdir(parents=True)
    disk.write(root / "request.json", dataclasses.asdict(case))
    return root, {"run": str(root), "repo": case.repo, "number": case.number}


def give_up(ctx: Context, case: Case) -> dict[str, Any]:
    """Records a run that ends the request without another try, and returns its outcome."""
    root, outcome = begun(ctx, case)
    outcome["decision"] = NOT_READY
    disk.write(root / "outcome.json", outcome)
    return outcome


def fix(ctx: Context, case: Case, *, live: bool = False) -> dict[str, Any]:
    """Runs one fix, records it in its own run folder and returns its outcome. A `live` fix, whose
    outcome is acted on, fails at once when no cross-provider judge can run."""
    root, outcome = begun(ctx, case)
    try:
        if live and (reason := unjudged(ctx.config)):
            raise errors.ProviderError(f"no cross-provider judge: {reason}")
        outcome |= _fix(ctx, case, root, outcome, live)
    except BaseException as error:
        outcome |= {"decision": "error", "error": str(error)}
        raise
    finally:
        disk.remove_tree(root / "base")
        disk.write(root / "outcome.json", outcome)
    return outcome


def strangers(settings: Config, pr: Mapping[str, Any] | None) -> bool:
    """Returns whether `pr` is a pull request whose author is not trusted. Its tree and its
    history are that person's words, which no session holding a login reads, the judge of a
    live fix among them."""
    return pr is not None and not settings.github.heard(
        identity.author(pr), pr.get("author_association"), settings.identity.login
    )


def contained(settings: Config) -> bool:
    """Returns whether a pull request that changes an entry point may be fixed: `ackloop.run`
    is live and no stage runs on Codex, whose login reaches its provider past the key proxy."""
    return settings.ackloop.run is Running.LIVE and all(
        m.runtime != CODEX for m in settings.fix.modes()
    )


def _fix(
    ctx: Context, case: Case, root: Path, outcome: dict[str, Any], live: bool
) -> dict[str, Any]:
    case = with_subject(ctx, case)
    found = target(ctx, case)
    outcome["head"] = found.sha
    disk.write(root / "target.json", {"head": found.sha})
    if live and found.closed:
        return {"decision": CLOSED}
    silent = ctx.config.github.no_post_authors
    if live and (case.author in silent or identity.author(found.pr or {}) in silent):
        return {"decision": SILENT}
    if live and strangers(ctx.config, found.pr):
        # A live fix acts only on a change its judge passed, and the judge would refuse this one
        # after every round was made. It is said before any is.
        return {"decision": UNJUDGED, "reason": STRANGER}
    git = checkout(ctx, case, found, root)
    if found.pr:
        review = ctx.config.review
        held = guard.check(
            read_patch(root / "diff.patch"),
            entry=review.entry_points,
            exclude=review.hidden_code_exclude,
            tree=root / "base",
        )
        held = dataclasses.replace(held, contained=contained(ctx.config))
        guard.record(root, held)
        if not held.runs:
            # Held only for want of the VM, the request is made again once one is set up.
            waits = not held.contained and dataclasses.replace(held, contained=True).runs
            return {
                "decision": HELD,
                "reason": held.why(),
                "unblock": held.unblock(theirs=True),
                "uncontained": waits,
            }
    fixer = Fixer(ctx, case, found, root, git, live=live)
    old = interrupted(root, case, found.sha)
    if old:
        contract, checked = disk.read(old / "criteria.json"), disk.read(old / "criteria-check.json")
    else:
        contract, checked = fixer.contract()
    disk.write(root / "criteria.json", contract)
    disk.write(root / "criteria-check.json", checked)
    outcome["criteria"] = contract["criteria"]
    if contract["outcome"] == QUESTION:
        return {"decision": QUESTION, "question": contract["question"]}
    if contract["outcome"] == "done":
        return {
            "decision": NOTHING,
            "reason": "the tree already does it",
            "done": contract.get("done", []),
        }
    if not contract["criteria"]:
        # Only a new message is asked for, so no round runs and the tree stays as it is.
        if not (found.pr and own(ctx, case, found.pr)):
            return {"decision": NOTHING, "reason": "only the bot's own commits can be reworded"}
        outcome |= {k: v for k in ("asks", "answers", "open_question") if (v := contract.get(k))}
        disk.put(root / "best.patch", "")
        reword(fixer, git, found.sha, "", root)
        return {"decision": WOULD_OPEN}
    earlier, told = resumed(old, root) if old else ([], [])
    if earlier and old:
        outcome["resumed"] = {"from": str(old), "at_round": len(earlier) + 1}
        before = disk.read(old / "checks-before.json")
        failing = disk.read(old / "reproduction.json")["on_base"]
    else:
        before, failing = fixer.baseline(contract["reproduce"])
    reproduction = {"check": contract["reproduce"], "on_base": failing}
    disk.write(root / "reproduction.json", reproduction)
    disk.write(root / "checks-before.json", before)
    outcome["reproduction"] = reproduction
    if failing:
        return {"decision": NOTHING, "reason": "the check the request names already passes"}
    if failing is None and contract["reproduce"]:
        # A check that gave no result on the base was not seen to fail, so its passing with
        # the change would show nothing.
        return {"decision": NOTHING, "reason": "the check the request names did not run"}
    done = fixer.iterate(contract, before, earlier, told)
    if done["contract"] is not contract:
        contract = done["contract"]
        disk.write(root / "criteria.json", contract)
        outcome["criteria"] = contract["criteria"]
    outcome |= {k: v for k in ("asks", "answers", "open_question") if (v := contract.get(k))}
    best = done["best"]
    disk.put(root / "best.patch", best["patch"])
    outcome |= {
        "stop": done["stop"],
        "rounds": done["rounds"],
        "best_round": best["round"],
        "evidence": best["evidence"],
        "barriers": best["barriers"],
        "judges": best["judges"],
        "cross": best.get("cross"),
        "missing": best["decision"]["missing"],
    }
    if "guard" in best:
        outcome["guard"] = best["guard"]
    if done["stop"] != gate.READY:
        return {"decision": NOT_READY}
    drafted(fixer, git, contract, best["patch"])
    return {"decision": WOULD_OPEN}


def drafted(fixer: Fixer, git: Repository, contract: criteria.Contract, patch: str) -> None:
    """Writes to the run folder what publishing `patch` would send: a pull request of its own, or
    on the bot's own pull request the commits the request asks for."""
    ctx, case, found, root = fixer.ctx, fixer.case, fixer.found, fixer.root
    if found.pr is None:
        said = fixer.describe(patch)
        payload = draft.request(
            case.repo,
            case.number,
            ctx.config.identity.login,
            found.base,
            said,
            draft.branch(contract.get("branch"), said["title"]),
        )
        disk.write(root / "draft.json", payload)
    elif own(ctx, case, found.pr):
        said = fixer.describe(patch)
        disk.write(root / DESCRIBED, said)
        if criteria.separate(contract):
            split = commits(patch, contract["criteria"])
            told = [said] if len(split) == 1 else [fixer.describe(p) for p in split]
            disk.write(
                root / COMMITS,
                [
                    {"patch": p, "message": draft.message(t), "title": t["title"]}
                    for p, t in zip(split, told, strict=True)
                ],
            )
        elif criteria.reworded(contract):
            reword(fixer, git, found.sha, patch, root)


def reword(fixer: Fixer, git: Repository, head: str, change: str, root: Path) -> None:
    """Writes the new message of the last commit of the bot's own pull request, `head` with
    `change` folded into it, described afresh from the whole commit, and the reply's title."""
    parent, folded = git.parents(head)[0], head
    if change:
        author = f"{fixer.ctx.config.identity.login}@users.noreply.github.com"
        folded = git.commit(head, change, [parent], "\n", author, clock.now())
    said = fixer.describe(git.diff(parent, folded))
    disk.write(root / DESCRIBED, said)
    disk.write(root / MESSAGE, {"message": draft.message(said)})

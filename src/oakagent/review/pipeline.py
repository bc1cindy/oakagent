"""The review of one pull request, from the queue of trusted work to its publication."""

import base64
import copy
import dataclasses
import datetime as dt
import enum
import functools
import traceback
import urllib.parse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import config, findings, ledger, prompts
from oakagent.basis import (
    clock,
    corpora,
    disk,
    errors,
    github,
    identity,
    log,
    repository,
    stage,
    text,
)
from oakagent.basis.privacy import Visibility
from oakagent.basis.stage import Agent
from oakagent.findings import Finding, Review
from oakagent.ledger import Status
from oakagent.memory.privacy import Private
from oakagent.review import (
    authorship,
    context,
    coverage,
    crosscheck,
    entry,
    gate,
    generate,
    guard,
    history,
    pack,
    proofs,
    publish,
    reconcile,
    refuted,
    run,
    triage,
)
from oakagent.review.context import Context
from oakagent.review.pack import Pack
from oakagent.review.publish import Outcome
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

__all__ = ["Outcome", "Pipeline", "Skip"]

# Repositories named in one search query.
SEARCHED = 20
CUT_SECONDS = 5
# The most of a vouch file read: it is one login per line.
VOUCH_BYTES = 65536
OVER = "review finding cap reached"


def reviewed_prompts() -> list[str]:
    """Returns the prompts a published review reads after generation. Other checks have their
    own."""
    return [
        name
        for name in prompts.names()
        if (stage := prompts.stages.of(name)) is not None and stage.recipe is prompts.Recipe.REVIEW
    ]


def reviewed_behavior(settings: config.Config) -> dict[str, Any]:
    """Returns the behaviour settings a published review reads, leaving out the models of
    other checks."""
    behavior = settings.behavior()
    reviewed = set(reviewed_prompts()) | prompts.GENERATION
    stages = behavior["models"]["stages"]
    behavior["models"]["stages"] = {k: v for k, v in stages.items() if k in reviewed}
    return behavior


def within(final: Review) -> Review:
    """Returns `final` with the findings past `findings.MAX_FINDINGS` set aside, in the order the
    review gave them. The curator is told no limit, so a review that kept more is cut here instead
    of failing on every try."""
    kept, over = final["post"][: findings.MAX_FINDINGS], final["post"][findings.MAX_FINDINGS :]
    if not over:
        return final
    aside = [
        {"id": c["id"], "finding": c["body"], "reason": OVER, "cause": gate.Cause.OVER_BUDGET.value}
        for c in over
    ]
    return {**final, "post": kept, "suppressed": [*final["suppressed"], *aside]}


def proven(
    ctx: Context,
    run: Run,
    guarded: guard.Guard,
    seen: Mapping[str, Any],
    patch: str,
    commits: Sequence[Mapping[str, Any]],
) -> guard.Guard:
    """Records in `proofs.RECORD` the proofs that settle the guard's rules for the run with no
    person, from `seen`, the identities reviewed before, and the head's `patch` and `commits`, and
    returns the guard they leave. Unless `ackloop.run` is live, that is the guard as it was.

    Live, the rule on hidden code is released once every hit is proven inert. A change of
    identity every new commit's verified signature vouches for is no change; any other is
    released for this review alone, which no later recipe adopts. A moved dependency that fails
    the source rule holds the ACK."""
    tree = run.root / "head"
    inert = tuple(h for h in guarded.hidden if proofs.inert(h, tree))
    vouched = bool(guarded.identity) and authorship.vouched(seen, commits)
    packages = proofs.sources(patch, guarded.sources, tree, ctx.github) if guarded.sources else []
    live = ctx.config.ackloop.run is config.Running.LIVE
    disk.write(
        run.root / proofs.RECORD,
        {
            "live": live,
            "inert": [dataclasses.asdict(h) for h in inert],
            "identity": {"changes": list(guarded.identity), "vouched": vouched},
            "sources": packages,
        },
    )
    if not live:
        return guarded
    moved = {guard.HIDDEN: ""} if guarded.hidden and len(inert) == len(guarded.hidden) else {}
    if guarded.identity and not vouched:
        moved[guard.IDENTITY] = ""
    if packages:
        unproven = any(p["problem"] for p in packages)
        moved[guard.SOURCE] = guard.SOURCE_UNPROVEN if unproven else ""
    return dataclasses.replace(
        guarded,
        identity=() if vouched else guarded.identity,
        contained=True,
        moved=moved,
    )


def kind(error: Exception, cut: bool = False) -> str:
    """Returns how a run that raised `error` ended: one of `run.DEFERRED`, or `failed`."""
    if cut:
        return "cut"
    if isinstance(error, errors.Moved):
        return "moved"
    if isinstance(error, errors.Busy):
        return "busy"
    if isinstance(error, github.Limited):
        return "rate-limit"
    if isinstance(error, errors.Unavailable):
        return "outage"
    return "failed"


def departed(ctx: Context, snapshot: Snapshot) -> bool:
    """Returns whether the pull request, as GitHub has it now, closed or left `snapshot`'s head."""
    now = ctx.github.get(f"/repos/{snapshot.repo}/pulls/{snapshot.number}")
    return now.get("state") != "open" or now["head"]["sha"] != snapshot.head


def still(ctx: Context, snapshot: Snapshot) -> None:
    """Raises `errors.Moved` when a live review's pull request closed or left the head under
    review. The samples are done by then and the checks of each candidate, the longer part, are
    not: a result for a head that is gone is never posted, so none is made. A pull request that
    cannot be read is reviewed on, since the post reads it again."""
    if ctx.mode is not config.Mode.LIVE:
        return
    try:
        gone = departed(ctx, snapshot)
    except github.APIError:
        return
    if gone:
        raise errors.Moved(f"{snapshot.key} left {snapshot.head[:7]} during its review")


class Skip(enum.Enum):
    """Why a review was skipped."""

    CLOSED = "the pull request is not open"
    EXCLUDED = "author or pull request in github.skip_authors or github.skip_prs"
    UNTRUSTED = "untrusted author"
    PRIVATE = "private repository not in github.private_repos"
    REVIEWED = "already reviewed at this head and recipe"


def _updated(pr: Mapping[str, Any]) -> dt.datetime:
    """Returns when a pull request last changed. One with no time counts as just changed."""
    value = pr.get("updated_at")
    if not value:
        return dt.datetime.now(dt.UTC)
    return clock.parse(value)


def _repo(pr: Mapping[str, Any]) -> str:
    return pr["base"]["repo"]["full_name"]


def owned(
    client: github.Client, owner: str, organization: bool | None = None
) -> tuple[list[dict[str, Any]], bool]:
    """Returns an organization's repositories, or for a user, those of theirs the token can
    see, and whether `owner` is an organization. A known `organization` skips asking."""
    if organization is not False:
        try:
            found = client.pages(f"/orgs/{owner}/repos")
        except errors.Error as error:
            if getattr(error, "status", None) != 404:
                raise
        else:
            return found, True
    # The user's own token, or a collaborator's, sees private ones; anyone, public ones.
    seen = client.pages("/user/repos?affiliation=owner,collaborator&visibility=all")
    seen += client.pages(f"/users/{owner}/repos?type=owner")
    mine = {r["full_name"]: r for r in seen if r["owner"]["login"].lower() == owner.lower()}
    return list(mine.values()), False


def anchored(root: Path) -> bool:
    """Returns whether every inline finding of the run's stored result is on a line of the run's
    diff."""
    try:
        repository.validate_anchors(
            disk.read(root / "final.json"), repository.read_patch(root / "diff.patch")
        )
    except (errors.ContractError, OSError):
        return False
    return True


class Pipeline:
    """The reviews of one tick. Its `recipe` digests the generator, the reviewed behaviour, the
    prompts and the approved weights, so a change to any of them makes every pull request due again.
    Its `budget` caps the posts of the whole tick."""

    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self.budget = publish.Budget()
        self.generator_recipe = text.digest(generate.recipe(ctx.config))
        # The corpus definitions are part of the behaviour; a new note in one re-reviews nothing.
        self.recipe = text.digest(
            [
                self.generator_recipe,
                reviewed_behavior(ctx.config),
                prompts.digest(reviewed_prompts()),
                reconcile.weights(ctx),
            ]
        )
        self.skipped: dict[str, Skip] = {}
        self.organization: bool | None = None
        self.vouches: dict[str, frozenset[str]] = {}
        # A scoped pipeline's tick is about the pull requests it was given alone, so no check
        # forgets the state of a pull request outside them.
        self.scoped = False

    def within(self, deadline: clock.Deadline) -> "Pipeline":
        """Returns the same pipeline under another deadline, sharing its budget and skips."""
        bounded = copy.copy(self)
        bounded.ctx = self.ctx.within(deadline)
        return bounded

    @functools.cached_property
    def secret(self) -> Private | None:
        """The guard over the private corpora, built once per pipeline since it reads every private
        file."""
        return publish.private(self.ctx)

    def sweep(self) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
        """Lists the open pull requests of the owner's repositories. Returns those the tick would
        review and the others with why each is left out, both oldest first."""
        settings = self.ctx.config.github
        days = settings.updated_within_days
        since = dt.datetime.now(dt.UTC) - dt.timedelta(days=days) if days else None
        repos, listed, left, failed = [], [], [], None
        # A repository GitHub cannot list waits for a later tick; one that all fail ends the tick.
        for repo, reason in self.screened():
            try:
                found = self.ctx.github.pages(f"/repos/{repo}/pulls?state=open")
            except errors.Error as error:
                log.info(f"{repo} not listed: {error}")
                if not reason:
                    failed = error
            else:
                if reason:
                    left += [(pr, reason) for pr in found]
                else:
                    repos.append(repo)
                    listed += found
        if failed and not repos:
            raise failed
        # Upkeep forgets the pull requests no listing found open, so the filters below must not hide
        # them.
        self.ctx.ledger.listed(repos, (f"{_repo(pr)}#{pr['number']}" for pr in listed))
        prs = []
        for pr in listed:
            if reason := self.left_out(pr, since):
                left.append((pr, reason))
            else:
                prs.append(pr)

        def oldest(pr: Mapping[str, Any]) -> tuple[str, str, int]:
            return pr["created_at"], _repo(pr), pr["number"]

        return sorted(prs, key=oldest), sorted(left, key=lambda item: oldest(item[0]))

    def left_out(self, pr: dict[str, Any], since: dt.datetime | None) -> str | None:
        """Returns why the queue leaves out a pull request of a reviewed repository: `skip-author`,
        `untrusted` or `other`; None when it is queued."""
        settings = self.ctx.config.github
        if identity.author(pr) in settings.skip_authors:
            return "skip-author"
        if self.excluded(pr):
            return "other"
        if not self.admits(pr):
            return "untrusted"
        if settings.skip_drafts and pr.get("draft"):
            return "other"
        recent = (
            since is None
            or _updated(pr) >= since
            or self.waiting(pr)
            # A clean chunk posts nothing, so nothing else would bring the pull request back.
            or (self.ctx.config.review.coverage and coverage.owed(self.ctx, Snapshot.from_pr(pr)))
        )
        return None if recent else "other"

    def waiting(self, pr: Mapping[str, Any]) -> bool:
        """Returns whether a validated result for this pull request still waits to be posted."""
        entry = self.ctx.ledger.entry(f"{_repo(pr)}#{pr['number']}")
        return entry.get("status") == Status.PENDING.value and not entry.get("dry_run")

    def repositories(self) -> list[str]:
        """Returns the owner's repositories whose pull requests are reviewed."""
        return [repo for repo, reason in self.screened() if reason is None]

    def screened(self) -> list[tuple[str, str | None]]:
        """Returns each repository of the listing with why its pull requests are not reviewed:
        `excluded-repo` for an archived one or, unless `github.repos` names it, a fork; `private`
        for a private one `github.private_repos` leaves out; None for one reviewed."""
        settings = self.ctx.config.github

        def reason(repo: Mapping[str, Any]) -> str | None:
            if repo.get("archived") or (repo.get("fork") and not settings.repos):
                return "excluded-repo"
            # A private repository is reviewed only when listed: its code goes to the models.
            if not self.allowed(repo["full_name"], visibility=Visibility.of(repo.get("private"))):
                return "private"
            return None

        return [(repo["full_name"], reason(repo)) for repo in self.listing]

    @functools.cached_property
    def listing(self) -> list[dict[str, Any]]:
        """Returns the owner's repositories, narrowed to `github.repos`; with no owner, the named
        ones. The listing is read once per pipeline, so once a tick."""
        settings = self.ctx.config.github
        if settings.owner is None:
            return [found for repo in settings.repos if (found := self.named(repo))]
        found = self.owned(settings.owner)
        if not settings.repos:
            return found
        named = {repo.lower() for repo in settings.repos}
        kept = [repo for repo in found if repo["full_name"].lower() in named]
        missing = named - {repo["full_name"].lower() for repo in kept}
        if missing:
            log.info(f"github.repos not among {settings.owner}'s repositories: {sorted(missing)}")
        return kept

    def named(self, repo: str) -> dict[str, Any] | None:
        """Returns a repository `github.repos` names, or None when GitHub cannot show it. Such a
        repository is skipped this tick."""
        try:
            return self.ctx.github.get(f"/repos/{repo}")
        except errors.Error as error:
            log.info(f"github.repos: {repo} skipped: {error}")
            return None

    def owned(self, owner: str) -> list[dict[str, Any]]:
        """Returns an organization's repositories, or for a user, those of theirs this account
        can see."""
        found, self.organization = owned(self.ctx.github, owner, self.organization)
        return found

    def scopes(self) -> list[str]:
        """Returns search qualifiers that cover the reviewed repositories, one string per query."""
        settings = self.ctx.config.github
        if settings.repos:
            named = [f"repo:{repo}" for repo in settings.repos]
            return [" ".join(named[i : i + SEARCHED]) for i in range(0, len(named), SEARCHED)]
        if self.organization is None:
            self.repositories()
        return [f"{'org' if self.organization else 'user'}:{settings.owner}"]

    def allowed(self, repo: str, *, visibility: Visibility) -> bool:
        """Returns whether a repository's code may go to the models: a private one only when
        `github.skip_private` is off or `github.private_repos` names it."""
        settings = self.ctx.config.github
        return not (
            settings.skip_private
            and visibility is Visibility.PRIVATE
            and repo not in settings.private_repos
        )

    def excluded(self, pr: Mapping[str, Any]) -> bool:
        """Returns whether `github.skip_authors` or `github.skip_prs` leaves the pull request
        out."""
        settings = self.ctx.config.github
        login = identity.author(pr)
        return login in settings.skip_authors or f"{_repo(pr)}#{pr['number']}" in settings.skip_prs

    def admits(self, pr: Mapping[str, Any]) -> bool:
        """Returns whether the pull request is a trusted author's, or one the bot opened for a fix.
        The gate matters because the agents have tools and network."""
        ctx = self.ctx
        return not self.excluded(pr) and (
            ctx.config.github.trusts(pr) or self.fixed_by_bot(pr) or self.vouched(pr)
        )

    def vouched(self, pr: Mapping[str, Any]) -> bool:
        """Returns whether the vouch file on the repository's default branch lists the pull
        request's author. Logins are compared in any case, as GitHub's are."""
        login = identity.author(pr)
        return bool(login) and login.casefold() in self.vouchers(_repo(pr))

    def vouchers(self, repo: str) -> frozenset[str]:
        """Returns the logins the vouch file on the default branch of `repo` lists, read once per
        pipeline, folded to lowercase. The base a pull request names is the author's choice, so
        it may be a branch the author pushed the file to. A missing file, or one GitHub cannot
        serve, lists none."""
        path = self.ctx.config.github.vouch_file
        if not path:
            return frozenset()
        if repo not in self.vouches:
            # With no `ref`, GitHub reads the default branch.
            where = f"/repos/{repo}/contents/{urllib.parse.quote(path)}"
            try:
                found = self.ctx.github.get(where)
                raw = base64.b64decode(found.get("content") or "")[:VOUCH_BYTES]
                listed = raw.decode("utf-8", "replace").splitlines()
            except (errors.Error, ValueError) as error:
                if getattr(error, "status", 404) != 404:
                    log.info(f"{repo}: {path} not read: {error}")
                listed = []
            logins = (line.split("#", 1)[0].strip() for line in listed)
            self.vouches[repo] = frozenset(login.casefold() for login in logins if login)
        return self.vouches[repo]

    def fixed_by_bot(self, pr: Mapping[str, Any]) -> bool:
        """Returns whether the bot opened the pull request for a fix from its own fork, as the fixes
        record holds. No other pull request of the bot's counts."""
        bot = self.ctx.identity.login
        fork = pr["head"].get("repo") or {}
        return (
            identity.author(pr) == bot
            and (fork.get("owner") or {}).get("login") == bot
            and ledger.opened_for_fix(self.ctx.store, _repo(pr), pr["number"])
        )

    def review(
        self,
        repo: str,
        number: int,
        *,
        force: bool = False,
        waive: bool = False,
        fresh: bool = False,
    ) -> Outcome:
        """Reviews the head now. `force` reviews it from the start whoever wrote it, past
        `github.skip_authors`, `github.skip_prs` and `github.private_repos`; a private repository
        still needs a sandbox that cuts the network. `waive` only admits it, so a cut review goes on
        covering it. `fresh` only starts it over, though it was reviewed."""
        ctx = self.ctx
        if ctx.references:
            ctx.references.assert_intact()
        initial = ctx.github.get(f"/repos/{repo}/pulls/{number}")
        admitted, waive, fresh = self.admits(initial), waive or force, fresh or force
        if reason := self.refusal(repo, initial, admitted=admitted, waive=waive):
            return self.skip(repo, number, reason)
        visibility = context.visibility(initial)
        snapshot = Snapshot.from_pr(initial)
        with ctx.store.lock("pr-" + text.digest(snapshot.key)):
            entry = ctx.ledger.entry(snapshot.key)
            recipe = self.recipe
            # A reviewed head of a cut pull request is visited again for the rest of its changes.
            covering = not fresh and ctx.ledger.reviewed(snapshot, recipe, mode=ctx.mode)
            if covering:
                publish.amend(ctx, snapshot)
                if not coverage.owed(ctx, snapshot):
                    return self.skip(repo, number, Skip.REVIEWED)
            if not fresh and (waiting := self.pending(entry, snapshot)):
                return self.publish(waiting, disk.read(waiting.root / "final.json"))
            started = run.start(ctx, snapshot, recipe)
            runs = coverage.runs(entry, snapshot.head, started.root) if covering else []
            if not admitted:
                manifest = disk.read(started.root / "manifest.json")
                disk.write(started.root / "manifest.json", manifest | {crosscheck.UNTRUSTED: True})
            # Every stage of a private repository's review holds its code, blind samples included.
            held = ctx.agent.over(visibility)
            try:
                captured = pack.capture(ctx, started, snapshot)
                if captured.corpora:
                    ctx, held = self.pinned(ctx, held, started, captured)
                planned, changes = (
                    coverage.plan(entry.get("coverage") or {}, runs, captured, snapshot, ctx.config)
                    if covering
                    else ({}, [])
                )
                if covering and not changes:
                    ctx.ledger.cover(snapshot, planned)
                    publish.amend(ctx, snapshot)
                    return self.skip(repo, number, Skip.REVIEWED)
                final = self.analyze(
                    dataclasses.replace(ctx, agent=held), started, captured, changes
                )
                self.settle(started, final, planned | {"runs": runs} if covering else None)
            except Exception as error:
                self.failed(started, error, runs=runs if covering else None)
                raise
            finally:
                stage.strip_all(started.root / "stages")
            # A publication failure leaves the validated result pending, not failed.
            outcome = self.publish(started, final)
            if covering:
                publish.amend(ctx, snapshot)
            return outcome

    def refusal(
        self, repo: str, pr: Mapping[str, Any], *, admitted: bool, waive: bool
    ) -> Skip | None:
        """Returns why the pull request is not reviewed now, or None. `waive` admits it past the
        authors, the pull requests and the private repositories the configuration skips."""
        visibility = context.visibility(pr)
        if pr.get("state") != "open":
            return Skip.CLOSED
        if not waive and self.excluded(pr):
            return Skip.EXCLUDED
        if not waive and not admitted:
            return Skip.UNTRUSTED
        if not waive and not self.allowed(repo, visibility=visibility):
            return Skip.PRIVATE
        return None

    def pending(self, entry: Mapping[str, Any], snapshot: Snapshot) -> Run | None:
        """Returns the run whose validated result waits to be published at this head, under the
        recipe that made it, or None. A recipe change, an approved weight among them, does not
        send it back for review: it was checked end to end already, and a re-review would wait on
        the daily recipe cap until a push. A dry run's result is published only when approved,
        never by a later tick. A result with an anchor its diff refuses would fail every publish,
        so it is reviewed again."""
        if (
            entry.get("status") == Status.PENDING.value
            and not entry.get("dry_run")
            and entry.get("snapshot") == snapshot.as_dict()
            # A result whose run left with an earlier runner is reviewed again.
            and (folder := entry.get("run_dir"))
            and (Path(folder) / "final.json").is_file()
            and anchored(Path(folder))
        ):
            return Run(Path(folder), snapshot, entry["recipe"])
        return None

    def pinned(
        self, ctx: Context, held: Agent, started: Run, captured: Pack
    ) -> tuple[Context, Agent]:
        """Returns the context and agent with the repository's own corpora pinned beside the
        operator's."""
        given = ctx.references.manifest() if ctx.references else {}
        references = corpora.Pinned({**given, **captured.corpora})
        disk.write(started.root / "reference-manifest.json", references.manifest())
        return dataclasses.replace(ctx, references=references), held.bound(references)

    def failed(self, started: Run, error: Exception, *, runs: list[Any] | None) -> None:
        """Records why the run failed, and its `kind`: `failed` for the pull request's own
        failure, or one of `run.DEFERRED` for a run that ended through no fault of it. A cut by the
        tick raises `errors.Expired` instead. A rate limit, a busy host or a model endpoint that is
        down records nothing in the ledger, so the pull request waits for a later tick. `runs` is
        given when the run covered a cut review."""
        ctx, snapshot = self.ctx, started.snapshot
        cut = (
            isinstance(error, errors.Expired)
            or ctx.deadline.left() < CUT_SECONDS
            or ctx.deadline.stopped
        )
        failure: dict[str, Any] = {"at": clock.now(), "error": str(error), "kind": kind(error, cut)}
        if not isinstance(error, (errors.Fatal, *errors.OPERATIONAL)):
            failure["traceback"] = traceback.format_exception(error)
        disk.write(started.root / "failure.json", failure)
        if cut:
            # The tick cut the run off through no fault of this pull request, so the tick decides
            # when to retry it.
            raise errors.Expired(f"cut off by the tick deadline: {error}") from error
        # A rate limit is GitHub's, not this pull request's: it ends the tick.
        # A model endpoint that is down is not its fault either: the tick ends, and the pull
        # request waits.
        if isinstance(error, (errors.Busy, github.Limited, errors.Unavailable)):
            return
        try:
            if runs is not None:
                # A failed chunk run covered nothing; its files wait for the next one. The head
                # was reviewed before it, and that review stands.
                ctx.ledger.chunk_failed(snapshot, str(error))
                ctx.ledger.cover(snapshot, {"runs": runs[:-1]})
            else:
                ctx.ledger.failed(
                    snapshot,
                    str(error),
                    recipe=started.recipe,
                    run_dir=started.root,
                    host=isinstance(error, errors.OutOfMemory),
                    final=isinstance(error, errors.TooLarge),
                )
        except errors.Error as state_error:
            log.info(f"failure not recorded: {state_error}")

    def skip(self, repo: str, number: int, reason: Skip) -> Outcome:
        """Records why the pull request was skipped, for `run-one` to report."""
        self.skipped[f"{repo}#{number}"] = reason
        return Outcome.SKIPPED

    def history(self, ctx: Context, run: Run, captured: Pack) -> list[Finding]:
        """Returns the findings on commits already landed on the base in another form, or none when
        `review.rebase_gate` is off."""
        if not ctx.config.review.rebase_gate:
            return []
        return history.candidates(ctx, run, captured.git, run.snapshot, captured.pool, captured.tip)

    def analyze(
        self, ctx: Context, run: Run, captured: Pack, changes: Sequence[generate.Change] = ()
    ) -> Review:
        """Runs triage, generation, history and reconciliation, and returns the validated result.
        A chunk run, given its `changes`, samples only those, with neither triage nor history.
        The guard over the whole pull request is recorded first, since it decides what runs; what
        it found is never posted. With `ackloop.run` on, the proofs that settle its rules are
        recorded too, and a changed entry point is reviewed once the agents are done; live, what
        they find out of policy holds the ACK."""
        snapshot = run.snapshot
        review = ctx.config.review
        seen = ctx.ledger.entry(snapshot.key).get("identities") or {}
        guarded = guard.check(
            captured.patch,
            entry=review.entry_points,
            exclude=review.hidden_code_exclude,
            identity=authorship.changes(seen, captured.commits),
            tree=run.root / "head",
        )
        loop = ctx.config.ackloop.run
        live = loop is config.Running.LIVE
        if loop is not config.Running.OFF:
            guarded = proven(ctx, run, guarded, seen, captured.patch, captured.commits)
        guard.record(run.root, guarded)
        final = self.examined(ctx, run, captured, changes)
        if loop is not config.Running.OFF and guarded.entry_points:
            becomes = entry.review(ctx, run, captured.patch, guarded)
            if live:
                moved = {**guarded.moved, guard.ENTRY: becomes}
                guarded = dataclasses.replace(guarded, moved=moved)
                guard.record(run.root, guarded)
        return final

    def examined(
        self, ctx: Context, run: Run, captured: Pack, changes: Sequence[generate.Change]
    ) -> Review:
        """Returns the agents' validated result: triage, generation, history and
        reconciliation."""
        snapshot = run.snapshot
        if not changes:
            decision = triage.decide(captured)
            triage.record(run, decision)
            if decision.depth is triage.Depth.SKIP:
                pr = findings.PR(repo=snapshot.repo, number=snapshot.number, head_sha=snapshot.head)
                final: Review = {
                    "pr": pr,
                    "post": [],
                    "suppressed": [{"finding": "trivial diff", "reason": decision.reason}],
                }
                findings.validate(final, run.root, snapshot=snapshot)
                return final
        sampled = changes or generate.newest(ctx.config, captured)
        candidates = generate.combined(generate.samples(ctx, run, snapshot, captured, sampled))
        if not changes:
            candidates["post"].extend(self.history(ctx, run, captured))
        sampled_candidates = candidates
        if ctx.config.review.refuted_memory:
            candidates = refuted.screen(ctx.store, snapshot, candidates, captured.git)
        disk.write(run.root / "candidates.json", candidates)
        still(ctx, snapshot)
        final = reconcile.run(ctx, run, snapshot, candidates)
        if ctx.config.review.refuted_memory:
            refuted.remember(ctx.store, snapshot, sampled_candidates, final, run.root)
        final = within(final)
        findings.validate(final, run.root, snapshot=snapshot)
        repository.validate_anchors(final, captured.patch)
        return final

    def settle(self, run: Run, final: Review, progress: Mapping[str, Any] | None = None) -> None:
        """Writes the final result and marks the run done in the ledger: pending when it has
        findings to post, clean otherwise. Unless their identity changed, who made the commits it
        read is recorded for the next review to compare."""
        disk.write(run.root / "final.json", final)
        manifest = disk.read(run.root / "manifest.json")
        manifest["final_digest"] = text.digest(final)
        disk.write(run.root / "manifest.json", manifest)
        status = Status.PENDING if final["post"] else Status.CLEAN
        record = self.ctx.ledger
        record.finish(
            run.snapshot, run.recipe, run.root, status, mode=self.ctx.mode, coverage=progress
        )
        # Commits whose identity changed are never recorded as seen, so every later head that keeps
        # them is held as well.
        if not guard.load(run.root).identity:
            seen = record.entry(run.snapshot.key).get("identities") or {}
            commits = disk.read(run.root / "commits.json", [])
            record.saw(run.snapshot, authorship.seen(seen, commits))

    def publish(self, run: Run, final: Review) -> Outcome:
        """Posts a validated result under the recipe of its run. A dry run, a cap or a changed head
        leaves it waiting."""
        secret = publish.private_of(self.ctx, run, self.secret)
        return publish.release(
            self.ctx, run, final, recipe=run.recipe, budget=self.budget, secret=secret
        )

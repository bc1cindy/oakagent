"""A second model checks the verified survivors, and only a refutation removes a survivor.
The checkers are tried in order: a command line holding its own login, or a stage run through
OpenCode on the main provider or an alternate one."""

import contextlib
import dataclasses
import json
import re
import shutil
import time
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Any

from oakagent import config, findings, prompts, signature, stages
from oakagent.basis import agents, crates, disk, egress, errors, log, stage
from oakagent.basis.agents import claude, codex
from oakagent.basis.privacy import Visibility
from oakagent.findings import Review
from oakagent.review import verify
from oakagent.review.context import Context
from oakagent.review.run import Run

STAGE = MESSAGE = "review-crosscheck"
NAME = "crosscheck"
SPARE = "-checker-"
UNTRUSTED = "untrusted_author"


def _ready() -> None:
    return None


@dataclasses.dataclass(frozen=True)
class Checker:
    """A command-line checker: its runtime and executable, the readiness check that can make it
    unavailable before it runs, and the hosts it reaches besides the key proxy."""

    runtime: agents.Runtime
    binary: str
    model: str | None
    ready: Callable[[], object] = _ready
    hosts: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class Routed:
    """A checker run as a stage, through OpenCode, on the route's provider and model."""

    route: config.ChatMode

    @property
    def tool(self) -> str:
        """Names the runtime the route runs on for the records, `primary` for the main one."""
        return self.route.runtime or "primary"


def _claude_ready(model: str | None, runtime: claude.Claude) -> Callable[[], object]:
    def ready() -> object:
        if not model:
            raise errors.ConfigError(
                "a claude checker needs a model: models.crosscheck_fallback_model "
                "or a models.checkers entry"
            )
        return runtime.token()

    return ready


def routes(settings: config.Config) -> tuple[config.Checker, ...]:
    """Returns the configured checkers. Without `models.checkers`, they are Codex, the Claude
    fallback when it is on, then the main provider."""
    models = settings.models
    if models.checkers is not None:
        return models.checkers
    found = [config.Checker("codex", models.crosscheck)]
    if models.crosscheck_fallback == "claude":
        found.append(config.Checker("claude", models.crosscheck_fallback_model))
    # The main provider checks with the review model, or the one `models.stages` names for this
    # stage, unless that model is the verifier's.
    model = models.stages.get(STAGE, models.review)
    if model != config.stage_settings(settings).model_for(verify.STAGE):
        found.append(config.Checker(None, model))
    return tuple(found)


def _checker(settings: config.Config, route: config.Checker) -> Checker | Routed:
    hosts = settings.crosscheck
    match route.runtime:
        case "codex":
            runtime = codex.Codex(hosts, reasoning=settings.models.crosscheck_reasoning)
            return Checker(runtime, "codex", route.model, runtime.login)
        case "claude":
            fallback = claude.Claude(hosts)
            ready = _claude_ready(route.model, fallback)
            return Checker(fallback, "claude", route.model, ready, hosts.claude_hosts)
        case _:
            return Routed(config.ChatMode(route.model or "", route.runtime))


def configured(settings: config.Config) -> list[Checker | Routed]:
    """Returns a checker for each configured route, in the order they are tried."""
    return [_checker(settings, route) for route in routes(settings)]


def external(settings: config.Config) -> list[Checker]:
    """Returns the command-line checkers alone, for the checks whose prompts are not stage
    contracts."""
    return [c for c in configured(settings) if isinstance(c, Checker)]


def assessed(value: Any, expected: set[str]) -> list[dict[str, Any]]:
    """Returns the verdicts, requiring each confirmation to assess the comment as written. Without
    that assessment, the gate would drop the very finding it confirms."""
    found = findings.verdicts(value, expected)
    for item in found:
        written = item.get("as_written")
        if item["verdict"] == findings.Verdict.CONFIRMED.value and not (
            isinstance(written, dict)
            and type(written.get("supported")) is bool
            and isinstance(written.get("reason"), str)
            and written["reason"].strip()
        ):
            raise errors.ContractError("a confirmation assesses the comment as written")
    return found


def untrusted(run: Path) -> bool:
    """Returns whether the run reviews an untrusted author's code, forced past the trust check."""
    return bool(disk.read(run / "manifest.json", {}).get(UNTRUSTED))


def admitted[C: Checker | Routed](found: Sequence[C], untrusted: bool) -> list[C]:
    """Returns the checkers allowed to read the run. A command-line checker spends its own login, so
    it never reads an untrusted author's words; a routed checker has none."""
    return [c for c in found if isinstance(c, Routed)] if untrusted else list(found)


def installed(settings: config.Config, checker: Checker | Routed) -> bool:
    """Returns whether `checker` can run. A command line can run when it is on the tool path, and an
    alternate provider when its key is set or its key file holds one. The main provider always
    can, since the review itself runs on it."""
    if isinstance(checker, Routed):
        if checker.route.runtime is None:
            return True
        try:
            return bool(settings.agents.alternates[checker.route.runtime].key())
        except (errors.ConfigError, errors.ProviderError):
            return False
    return bool(shutil.which(checker.binary, path=stage.search_path(settings.agents.tool_paths)))


def _ask(
    ctx: Context,
    checker: Checker,
    inputs: Path,
    prompt: str,
    repo: str,
    holds: Visibility,
    stage_name: str | None,
) -> Any:
    tool = checker.runtime.name
    settings = ctx.config
    if not installed(settings, checker):
        raise errors.Error(f"{tool} missing")
    try:
        checker.ready()
    except errors.ConfigError as error:
        # A checker that is not set up is unavailable, as one that is not installed.
        raise errors.Error(str(error)) from error
    folder = inputs.parent
    stages.hooks(settings, ctx.store).start(stage_name or _stage(folder), _place(ctx, folder))
    scratch = ctx.store.workdir("runtime")
    started, outcome = time.time(), "failed"
    pinned = ctx.references.pinned() if ctx.references else []
    ctx.agent.fetch_crates(inputs, holds)
    cargo, cache = ctx.agent.cargo(holds, crates.roots(inputs))
    try:
        with contextlib.ExitStack() as stack:
            # A checker spends its own login, so it reaches its provider and nothing else.
            reach = egress.hosts(checker.hosts)
            if told := stage.withheld(inputs, config.UNTRUSTED, "holds a login", "it"):
                prompt = prompt.rstrip() + told
            prompt = prompt.rstrip() + stage.reachable(reach)
            audit = egress.audit(inputs.parent)
            out = stack.enter_context(
                egress.proxy(reach, settings.crosscheck.timeout_secs, audit=audit)
            )
            extra = {**stages.hooks(settings, ctx.store).environment(inputs.parent), **cargo}
            env = stage.environment(
                settings.agents, work=inputs.parent, scratch=scratch, proxy=out, extra=extra
            )
            session = agents.Session(
                model=checker.model or "",
                temperature=None,
                env=env,
                sandbox=ctx.agent.sandbox,
                timeout=settings.crosscheck.timeout_secs,
                hang=settings.agents.hang_secs,
                log=inputs.parent / f"{tool}.log",
                scratch=scratch,
                readonly=cache,
                opened=cache,
                hidden=[*ctx.agent.hidden(), *pinned],
                deadline=ctx.deadline,
                limits=stage.limits(settings.limits),
                requests=settings.limits.max_session_requests,
            )
            done = checker.runtime.invoke(inputs, prompt, session)
            outcome = "ok"
    finally:
        disk.remove_tree(scratch)
        disk.drop_temporary(inputs.parent)
        _measured(ctx, checker, inputs, repo, outcome, started, stage_name)
    if done.reply is None:
        raise errors.Error(f"{tool} returned no reply")
    try:
        return json.loads(done.reply)
    except (ValueError, RecursionError) as error:
        raise errors.ContractError(f"{tool} returned invalid JSON: {error}") from error


def _stage(folder: Path) -> str:
    return re.sub(rf"{SPARE}\d+$", "", folder.name)


def _place(ctx: Context, folder: Path) -> tuple[str, ...] | None:
    try:
        return folder.resolve().relative_to(ctx.home.resolve()).parts
    except ValueError:
        return None


def _measured(
    ctx: Context,
    checker: Checker,
    inputs: Path,
    repo: str,
    outcome: str,
    started: float,
    stage_name: str | None,
) -> None:
    """Puts each model's tokens in the checker's turn in the context-usage log, as a stage
    attempt's are, so the turns of a command line holding its own login are counted too. Without
    `stage_name` the turn is named after its stage folder."""
    tool = checker.runtime.name
    folder = inputs.parent
    hooks = stages.hooks(ctx.config, ctx.store)
    for model, usage in signature.used(tool, folder / f"{tool}.log", checker.model).items():
        hooks.attempt(
            stage.AttemptRecord(
                stage=stage_name or _stage(folder),
                place=_place(ctx, folder),
                repo=repo,
                attempt=1,
                outcome=outcome,
                error=None,
                last_step_reason=None,
                usage=usage,
                model=model,
                started=started,
            )
        )


def check(
    ctx: Context,
    inputs: Path,
    prompt: str,
    validate: Callable[[Any], Any],
    found: Sequence[Checker | Routed],
    *,
    repo: str,
    holds: Visibility,
    schema: str = STAGE,
    stage_name: str | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Returns the first reply `validate` accepts, tagged with its checker, or else None and each
    failure.
    A routed checker is given `schema`, the JSON Schema of its reply. A command-line checker's
    tokens are counted under `stage_name`, or under its folder's name when none is given.
    The checkers of `repo` serve on loopback as its review does and reach only their provider.
    Each checker after the first works in its own folder beside the first's, filled from a copy of
    `inputs` made before any checker ran and kept where none can write, so nothing an earlier
    checker left behind reaches it."""
    pristine = _pristine(inputs)
    if len(found) > 1:
        shutil.copytree(inputs, pristine, symlinks=True)
    try:
        return _first(
            ctx,
            inputs,
            pristine,
            prompt,
            validate,
            found,
            repo=repo,
            holds=holds,
            schema=schema,
            stage_name=stage_name,
        )
    finally:
        disk.remove_tree(pristine)


def _pristine(inputs: Path) -> Path:
    return inputs.parent.with_name(f"{inputs.parent.name}.pristine")


def _given(inputs: Path, number: int) -> Path:
    """Returns checker `number`'s inputs: `inputs` itself for the first, and for each later one a
    stage folder of its own beside the first's, outside every other checker's workspace. Its name
    never ends as a later rewrite round's stage does, so the two never meet."""
    folder = inputs.parent
    return inputs if not number else folder.with_name(f"{folder.name}{SPARE}{number}") / "input"


def spares(inputs: Path) -> list[Path]:
    """Returns the folders and audits that the checkers after the first left beside `inputs`'
    folder."""
    folder = inputs.parent
    prefix = f"{folder.name}{SPARE}"
    found = [p for p in folder.parent.glob(prefix + "*") if p.name[len(prefix) :].isdigit()]
    return [*sorted(found), _pristine(inputs)]


def _first(
    ctx: Context,
    inputs: Path,
    pristine: Path,
    prompt: str,
    validate: Callable[[Any], Any],
    found: Sequence[Checker | Routed],
    *,
    repo: str,
    holds: Visibility,
    schema: str,
    stage_name: str | None,
) -> tuple[dict[str, Any] | None, list[str]]:
    failures: list[str] = []

    def accepted(value: Any, work: Path) -> Any:
        validate(value)
        return value

    for number, checker in enumerate(found):
        tool = checker.tool if isinstance(checker, Routed) else checker.runtime.name
        given = _given(inputs, number)
        try:
            if number:
                # The folder must be new, never one that already exists, so nothing is written
                # through it.
                given.parent.mkdir()
                shutil.copytree(pristine, given, symlinks=True)
            if isinstance(checker, Routed):
                if not installed(ctx.config, checker):
                    raise errors.Error("the provider key is not set")
                value, _ = ctx.agent_for(checker.route, {STAGE}).run(
                    given,
                    STAGE,
                    prompt,
                    accepted,
                    with_references=False,
                    repo=repo,
                    holds=holds,
                    schema=schema,
                )
                model = checker.route.model
                value["checker"] = {"tool": tool, "requested": model, "model": model}
                return value, failures
            value = _ask(ctx, checker, given, prompt, repo, holds, stage_name)
            validate(value)
            value["checker"] = {
                "tool": tool,
                "requested": checker.model,
                "model": signature.checker(tool, given.parent / f"{tool}.log", checker.model),
            }
            return value, failures
        except errors.OPERATIONAL as error:
            failures.append(f"{tool}: {error}")
    return None, failures


def confirm(
    ctx: Context,
    run: Run,
    survivors: Review,
    *,
    suffix: str = "",
    checkers: Sequence[Checker | Routed] | None = None,
) -> Review:
    """Runs the crosscheck on `survivors`. Without any checker installed, the survivors keep the
    primary verifier's verdict."""
    record = run.root / f"{NAME}{suffix}.json"
    distrusted = untrusted(run.root)
    found = admitted(checkers if checkers is not None else configured(ctx.config), distrusted)
    if distrusted and not found:
        disk.write(record, {"status": "skipped", "reason": "untrusted author"})
        return survivors
    inputs = verify.stage(run, NAME + suffix)
    shutil.copytree(run.root / "head", inputs / "repo")
    shutil.copyfile(run.root / "diff.patch", inputs / "diff.patch")
    # The evidence includes the branch history a rebase notice depends on.
    verify.share(run.root / "evidence", inputs)
    disk.write(inputs / "candidates.json", survivors["post"])
    expected = {c["id"] for c in survivors["post"]}
    prompt = prompts.message(MESSAGE, bot=ctx.config.identity.login)
    value, failures = check(
        ctx,
        inputs,
        prompt,
        lambda v: assessed(v, expected),
        found,
        repo=run.snapshot.repo,
        holds=ctx.agent.repository,
    )
    if value is None:
        reason = "; ".join(failures)
        disk.write(record, {"status": "unavailable", "reason": reason})
        # A deployment with no checker installed keeps the primary verdict; one whose checker
        # fails waits for it, since the primary verifier alone confirms nearly everything.
        if any(installed(ctx.config, checker) for checker in found):
            raise errors.ProviderError(f"crosscheck unavailable; leave PR pending: {reason}")
        log.info("no crosscheck installed; verified survivors retain their first verdict")
        return survivors
    disk.write(record, value)
    return verify.apply(survivors, value["verdicts"], gate=verify.Gate.CROSSCHECK)


def verified(
    ctx: Context,
    run: Run,
    current: Review,
    *,
    suffix: str = "",
    reads: Visibility = Visibility.PRIVATE,
    weighed: Collection[str] = (),
) -> Review:
    """Applies the primary verifier's verdicts, then runs the crosscheck on the survivors. `weighed`
    names the findings whose relevance is already settled."""
    if not current["post"]:
        return current
    verdicts = verify.run(ctx, run, current["post"], suffix=suffix, reads=reads)
    team = verify.team(ctx, run, suffix=suffix, reads=reads)
    verify.record(run, team, verdicts, suffix=suffix)
    result = verify.apply(current, verdicts, team=team, weighed=weighed)
    if result["post"]:
        result = confirm(ctx, run, result, suffix=suffix)
    return result

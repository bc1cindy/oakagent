"""The reviewer on one machine: the services over its home, and its scheduled tick."""

import dataclasses
import signal
import threading
import time
from pathlib import Path
from typing import Any, NoReturn

import oakagent
from oakagent import config, ledger, prompts, stages
from oakagent.basis import (
    clock,
    corpora,
    disk,
    errors,
    github,
    identity,
    log,
    process,
    store,
)
from oakagent.basis.agents import opencode
from oakagent.basis.sandbox import capsem
from oakagent.basis.stage import Agent
from oakagent.config import Config, Mode
from oakagent.review.context import Context
from oakagent.runtimes import health, tick, upkeep


def load(home: Path, *, mode: Mode | None = None) -> Config:
    """Returns the home's configuration, with `mode`, when given, overriding the configured one.
    It also points the prompt loader at the configured prompts folder, and resolves the model key
    files against the home. Raises `ConfigError` for a live mode with no image for the VMs, as
    `config.confined` says."""
    settings = config.rooted(config.load(home / "config.json"), home)
    folder = settings.prompts.dir
    prompts.configure(home / Path(folder).expanduser() if folder else None)
    settings = dataclasses.replace(settings, mode=mode) if mode else settings
    config.confined(settings)
    return settings


def _agent(home: Path, settings: Config, held: store.Store, deadline: clock.Deadline) -> Agent:
    # Each guest holds its memory while it runs, so no more run at once than review agents do.
    slots, locks = settings.review.agent_concurrency, held.root / "locks"
    confined = capsem.Capsem(capsem.options(settings.sandbox, slots=slots, locks=locks))
    pinned = corpora.freeze(held.root / "references", corpora.catalog(settings.corpora))
    # No other user of the machine reads the home. A home shared through an ACL keeps its group and
    # mask, which a chmod to 0700 would zero.
    if not disk.acl(home):
        home.chmod(0o700)
    elif (mode := home.stat().st_mode & 0o777) & 0o007:
        home.chmod(mode & ~0o007)
    return Agent(
        config.stage_settings(settings),
        held,
        opencode.OpenCode(settings.agents),
        confined,
        deadline,
        home=home,
        hooks=stages.hooks(settings, held),
        prompts=prompts.loader,
        references=pinned if pinned.entries else None,
        crates=held.root / "cargo-home",
    )


def preflight(settings: Config) -> None:
    """Checks the binary, key and sandbox every agent session needs, before any pull request is
    fetched or cloned."""
    runtime = opencode.OpenCode(settings.agents)
    runtime.binary()
    runtime.key()
    capsem.check(capsem.options(settings.sandbox))


# The chained log of every write sent to GitHub. It lives under the home's state, beside the ledger.
AUDIT = "audit.jsonl"


def build(
    home: Path,
    settings: Config,
    *,
    stop: threading.Event | None = None,
    timeout: int | None = None,
) -> Context:
    """Returns the context for a run: disk state under the home, the token the home holds, and
    OpenCode in Capsem VMs. The run stops after `timeout` seconds, the tick's
    `run_timeout_secs` by default."""
    held = store.Disk(home / "state")
    who = identity.from_home(home, settings.identity.login)
    deadline = clock.Deadline(timeout or settings.tick.run_timeout_secs, stop=stop)
    client = github.GitHub(
        who,
        settings.github.api,
        user_agent=oakagent.USER_AGENT,
        deadline=deadline,
        dry=settings.mode is Mode.DRY,
        audit=home / "state" / AUDIT,
    )
    agent = _agent(home, settings, held, deadline)
    return Context(
        home=home,
        config=settings,
        store=held,
        ledger=ledger.Ledger(held),
        github=client,
        identity=who,
        agent=agent,
        deadline=deadline,
        references=agent.references,
        mode=settings.mode,
    )


def once(
    home: Path, *, mode: Mode | None = None, stop: threading.Event | None = None
) -> tick.TickReport:
    """Runs one tick over the home as it is now. The configuration is read again, and the upkeep
    runs first under the tick's lock, so that no run it cleans is live."""
    settings = load(home, mode=mode)
    ctx = build(home, settings, stop=stop)
    with ctx.store.lock("tick"):
        upkeep.prepare(home, settings, short_ok=True)
        with health.begun(ctx.store):
            return tick.tick(ctx)


def pause(seconds: float) -> None:
    """Sleeps between ticks. It is its own function so tests can replace the wait."""
    time.sleep(seconds)


def loop(home: Path, interval: float, *, mode: Mode | None = None) -> NoReturn:
    """Ticks every `interval` seconds, and again at once while reviews wait. SIGTERM or SIGINT
    stops every descendant and exits."""

    stop = threading.Event()

    def stopped(signum: int, frame: Any) -> None:
        stop.set()
        process.stop_children(signum)
        raise SystemExit(0)

    previous = {s: signal.signal(s, stopped) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        while True:
            report = None
            try:
                report = health.tracked(home, lambda: once(home, mode=mode, stop=stop))
            except errors.Busy as error:
                log.info(str(error))
            except tick.OutOfTime as error:
                log.info(f"tick failed: {error}")
                if error.again and not stop.is_set():
                    log.info("reviews still waiting; the next tick starts now")
                    continue
            except (errors.Fatal, *errors.OPERATIONAL) as error:
                log.info(f"tick failed: {error}")
            except Exception as error:
                # One tick's unexpected failure must not end the daemon.
                log.crashed("tick crashed", error)
            if report and report.next is tick.Next.NOW:
                log.info("reviews still waiting; the next tick starts now")
                continue
            pause(interval)
    finally:
        if stop.is_set():
            time.sleep(upkeep.TERM_GRACE)
        process.stop_descendants()
        for signum, handler in previous.items():
            signal.signal(signum, handler)

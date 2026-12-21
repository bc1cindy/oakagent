import contextlib
import dataclasses
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import prompts
from oakagent.basis import agents, disk, events
from oakagent.basis.sandbox import Network, Proxied


def untimed(err: str) -> list[str]:
    """Returns the lines of captured stderr without the time `log.info` starts each with, so a
    test compares what was said."""
    return [re.sub(r"^\S+Z (?=\[oakagent\] )", "", line) for line in err.splitlines()]


class Unconfined:
    """Runs a command as given, where a session would need a Capsem VM. A test overrides `wrap` to
    see what a session was given or to run something else."""

    def wrap(self, argv: Sequence[str], **options: Any) -> list[str]:
        return list(argv)

    @contextlib.contextmanager
    def session(
        self,
        argv: Sequence[str],
        *,
        work: Path,
        readonly: Sequence[Path] = (),
        writable: Sequence[Path] = (),
        network: Network | Proxied,
        hidden: Sequence[Path] = (),
        keep: Sequence[Path] = (),
        opened: Sequence[Path] = (),
    ) -> Iterator[list[str]]:
        yield self.wrap(
            argv, work=work, readonly=readonly, writable=writable, network=network, hidden=hidden
        )


Step = Any


def events_of(state: Path) -> list[dict[str, Any]]:
    """The events of `state`, each checked to hold only what its kind allows."""
    found = events.page(state, 0, 10_000)["events"]
    for event in found:
        assert event.keys() - {"seq", "at", "kind"} <= events.KINDS[event["kind"]], event
    return found


@dataclasses.dataclass(frozen=True)
class Call:
    stage: str
    work: Path
    prompt: str
    turn: agents.Turn
    model: str
    temperature: float | None
    env: Mapping[str, str]
    hidden: tuple[Path, ...]
    readonly: tuple[Path, ...]
    contract: str = ""
    requests: int | None = None


class FakeRuntime:
    """Scripted per stage: each turn takes the stage's next step, and the last one repeats.

    A step is an exception to raise, a callable given (work, log, turn), or a value written as
    the output; the stage is the contract the turn was given, or "*" for any stage.
    """

    name = "fake"

    def __init__(
        self,
        script: Mapping[str, Sequence[Step]],
        *,
        bot: str = "reviewer-bot",
        output: str = "result.json",
    ):
        self.script = {stage: list(steps) for stage, steps in script.items()}
        self.bot, self.output = bot, output
        self.calls: list[Call] = []

    def stage(self, contract: str) -> str:
        for name in self.script:
            if name != "*" and contract.startswith(prompts.contract(name, bot=self.bot).rstrip()):
                return name
        if "*" in self.script:
            return "*"
        raise AssertionError("no step scripted for this contract")

    def invoke(self, work: Path, prompt: str, session: agents.Session) -> agents.Invocation:
        stage = self.stage(session.contract)
        call = Call(
            stage,
            work,
            prompt,
            session.turn,
            session.model,
            session.temperature,
            session.env,
            tuple(session.hidden),
            tuple(session.readonly),
            session.contract,
            session.requests,
        )
        self.calls.append(call)
        steps = self.script[stage]
        step = steps.pop(0) if len(steps) > 1 else steps[0]
        session.log.write_text(
            json.dumps({"type": "step_finish", "part": {"reason": "stop"}}) + "\n"
        )
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            # A step may stand for how the session ended, such as at its request limit.
            if isinstance(ended := step(work, session.log, session.turn), agents.Invocation):
                return ended
        elif step is not None:
            disk.write(work / self.output, step)
        return agents.Invocation(session.log, None, None)

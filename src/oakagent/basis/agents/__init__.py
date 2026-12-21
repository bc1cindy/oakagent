"""The model runtimes a stage runs on, and the summaries read from a session's event log.

A runtime runs one agent turn inside a `Sandbox`. The event log is written by the sandboxed
session, so every reader here treats it as untrusted: it parses line by line, keeps only fields
whose names and types it expects, and drops prompts and error payloads.
"""

import dataclasses
import enum
import json
import shutil
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from oakagent.basis import clock, disk, errors, process
from oakagent.basis.sandbox import Sandbox, proxied

KINDS = frozenset({"step_start", "step_finish", "text", "reasoning", "tool_use", "error"})
# The longest event line a log is read for. An agent's tool output can make one line as long as
# the whole log, and reading it would hold all of it at once.
LINE_LIMIT = 16 * 2**20
REASONS = frozenset({"stop", "length", "content-filter", "tool-calls", "error", "other", "unknown"})


def executable(name: str, path: str | None = None) -> Path:
    """Returns the resolved `name` found on `path`, the session's search path, or else on this
    process's `PATH`."""
    found = shutil.which(name, path=path)
    if not found:
        raise errors.ConfigError(f"{name} not found; install it to crosscheck")
    return Path(found).resolve()


def installation(binary: Path) -> Path:
    """Returns the installation folder of `binary`: the parent of its `bin`, or else its own
    folder, so the files it loads beside it are mounted with it. A `bin` straight under the
    user's home, or under its `.local`, is no installation of its own: the folder above it holds
    the user's other files, and only the `bin` is given."""
    above = binary.parent.parent
    home = Path.home().resolve()
    shared = above == home or above in home.parents or above == home / ".local"
    return above if binary.parent.name == "bin" and not shared else binary.parent


class Turn(enum.Enum):
    """Whether a turn starts a fresh session or continues the last one in the same `scratch`.
    Only OpenCode continues; the Claude and Codex runtimes refuse `CONTINUE`."""

    NEW = "new"
    CONTINUE = "continue"


@dataclasses.dataclass(frozen=True)
class Invocation:
    """The outcome of one turn. `reply` is set only by a runtime that captures a final message
    (Claude, Codex), and `tokens` only by one that reads its own usage (OpenCode)."""

    log: Path
    reply: str | None
    tokens: int | None
    # The session ended at its request limit, not at a failure of the provider.
    capped: bool = False


@dataclasses.dataclass(frozen=True)
class Session:
    """The settings of one agent turn, beside the folder it runs in and its prompt.

    `scratch` is the runtime's private, writable state. `opened` names what oakagent opens
    inside `hidden`, as in `Sandbox.session`. `requests` caps the model requests the key proxy
    relays.
    """

    model: str
    temperature: float | None
    env: Mapping[str, str]
    sandbox: Sandbox
    timeout: float
    hang: float
    log: Path
    scratch: Path
    contract: str = ""
    turn: Turn = Turn.NEW
    readonly: Sequence[Path] = ()
    hidden: Sequence[Path] = ()
    opened: Sequence[Path] = ()
    deadline: clock.Deadline | None = None
    limits: process.Limits | None = None
    requests: int | None = None

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        root: Path,
        readonly: Sequence[Path],
        proxies: Sequence[str],
        env: Mapping[str, str],
        alive: Callable[[], float] | None = None,
        owns: Sequence[Path] = (),
        failure: Callable[[int], BaseException | None] | None = None,
        keep: Sequence[Path] = (),
    ) -> None:
        """Runs `argv` in the sandbox over `root`, reaching only `proxies`, and raises when it
        exits nonzero. The caller reads what the turn wrote under `root` and under `keep`, paths
        in `scratch`; a sandbox that isolates writes drops the rest.

        `failure` returns the error for an exit code, or `None` to accept it; without it, any
        nonzero exit raises `errors.Error`.
        """
        with self.sandbox.session(
            argv,
            work=root,
            readonly=[*readonly, *self.readonly],
            writable=[self.scratch],
            network=proxied(*proxies),
            hidden=self.hidden,
            keep=[root, *keep],
            opened=[*readonly, *self.opened],
        ) as wrapped:
            done = process.run(
                wrapped,
                cwd=cwd,
                env=env,
                timeout=self.timeout,
                deadline=self.deadline,
                hang=self.hang,
                limits=self.limits,
                log=self.log,
                alive=alive,
                owns=owns,
            )
        if not done.code:
            return
        name = Path(argv[0]).name
        error = failure(done.code) if failure else errors.Error(f"{name} exited {done.code}")
        if error:
            raise error


class Runtime(Protocol):
    """A model CLI that runs one sandboxed turn per `invoke`."""

    name: str

    def invoke(self, work: Path, prompt: str, session: Session) -> Invocation:
        """Runs one turn in `work` and returns its log, reply and token count."""
        ...


@dataclasses.dataclass(frozen=True)
class Summary:
    """The shape of a session's log without its content. `errors` holds at most the last ten
    endpoint failures, each reduced to its status code and retryable flag."""

    events: int = 0
    unparsed_lines: int = 0
    last_event: str | None = None
    last_step_reason: str | None = None
    errors: tuple[dict[str, Any], ...] = ()


def _events(log: Path) -> Iterator[Any]:
    """Yields the parsed lines of `log`, `None` for each line that is not JSON or is longer than
    `LINE_LIMIT`, holding one line at a time.

    The session may replace its log, so a link or anything but a plain file reads as empty.
    """
    stream = disk.under(log.parent, log.name)
    if stream is None:
        return
    with stream:
        while line := stream.readline(LINE_LIMIT):
            if not line.endswith(b"\n") and len(line) == LINE_LIMIT:
                while (rest := stream.readline(LINE_LIMIT)) and not rest.endswith(b"\n"):
                    pass
                yield None
                continue
            try:
                yield json.loads(line.decode(errors="replace"))
            except (ValueError, RecursionError):
                yield None


def endpoint_failed(failures: Sequence[Mapping[str, Any]]) -> errors.ProviderError:
    """Returns the error for a session's endpoint failures.

    The error is `errors.Unavailable` when every failure was a refused credential, a server
    error, a rate limit or marked retryable. No pull request causes those, so the caller retries
    later instead of blaming the pull request.
    """
    down = all(
        f.get("retryable")
        or f.get("status_code") in (401, 403, 429)
        or (f.get("status_code") or 0) >= 500
        for f in failures
    )
    kind = errors.Unavailable if failures and down else errors.ProviderError
    return kind(f"the model endpoint failed: {list(failures)}")


def summary(log: Path) -> Summary:
    """Returns the counts and last events of a session's log, keeping no prompt or error payload.

    Only an error's status code and retryable flag are kept, and only the last ten of them.
    """
    events = unparsed = 0
    last_event = last_reason = None
    failures: list[dict[str, Any]] = []
    for event in _events(log):
        if not isinstance(event, dict):
            unparsed += 1
            continue
        kind = event.get("type")
        events += 1
        last_event = kind if isinstance(kind, str) and kind in KINDS else "other"
        part = event.get("part")
        if kind == "step_finish" and isinstance(part, dict):
            reason = part.get("reason")
            last_reason = reason if isinstance(reason, str) and reason in REASONS else "unknown"
        if kind == "error":
            error = event.get("error")
            data = error.get("data", {}) if isinstance(error, dict) else {}
            safe: dict[str, Any] = {}
            if isinstance(data, dict):
                if type(data.get("statusCode")) is int:
                    safe["status_code"] = data["statusCode"]
                if type(data.get("isRetryable")) is bool:
                    safe["retryable"] = data["isRetryable"]
            failures = [*failures, safe][-10:]
    return Summary(events, unparsed, last_event, last_reason, tuple(failures))


@dataclasses.dataclass(frozen=True)
class Usage:
    """Token counts of a stage's sessions. `peak_prompt_tokens` is the largest prompt one step
    sent, and `peak_fraction` is that prompt over the model's context `window`."""

    steps: int
    peak_prompt_tokens: int
    window: int
    peak_fraction: float
    output_tokens: int
    files_read: int
    # The fields below are the billed amounts: every step's new input, cached input and output,
    # summed.
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float = 0.0


# The most tokens one step is taken to have used: more than any model's window, and small enough
# that a log the session wrote cannot overflow a sum.
STEP_TOKENS = 10**9


def _table(value: object) -> dict[str, Any]:
    """Returns `value` when the session's log gives a table there, else an empty one."""
    return value if isinstance(value, dict) else {}


def _count(value: object) -> int:
    """Returns a token count the session's log gives, or 0 for anything but a whole number from 0
    to `STEP_TOKENS`. The session writes its log, so its numbers are bounded before they are
    summed."""
    whole = isinstance(value, int) and not isinstance(value, bool)
    return value if whole and 0 <= value <= STEP_TOKENS else 0  # type: ignore[return-value]


def usage(logs: Path | Sequence[Path], work: Path, window: int) -> Usage:
    """Returns the largest prompt a step sent, the tokens read and written in all, and the number
    of files under `work` the stage read.

    It sums over every log in `logs`, because a continued session writes a second one.
    """
    steps: list[dict[str, int]] = []
    reads: set[str] = set()
    cost = 0.0
    prefix = f"{work}/"
    events = (e for log in ([logs] if isinstance(logs, Path) else logs) for e in _events(log))
    for event in events:
        part = event.get("part") if isinstance(event, dict) else None
        if not isinstance(event, dict) or not isinstance(part, dict):
            continue
        tokens = _table(part.get("tokens"))
        if event.get("type") == "step_finish" and isinstance(part.get("tokens"), dict):
            cache = _table(tokens.get("cache"))
            steps.append(
                {name: _count(tokens.get(name)) for name in ("input", "output", "reasoning")}
                | {name: _count(cache.get(name)) for name in ("read", "write")}
            )
            price = part.get("cost")
            if isinstance(price, int | float) and not isinstance(price, bool) and 0 <= price < 1e6:
                cost += price
        elif event.get("type") == "tool_use" and part.get("tool") == "read":
            path = str(_table(_table(part.get("state")).get("input")).get("filePath", ""))
            if path.startswith(prefix):
                reads.add(path)
    prompts = [t["input"] + t["read"] + t["write"] for t in steps]
    peak = max(prompts, default=0)
    return Usage(
        steps=len(steps),
        peak_prompt_tokens=peak,
        window=window,
        peak_fraction=round(peak / window, 4),
        output_tokens=sum(t["output"] for t in steps),
        files_read=len(reads),
        input_tokens=sum(t["input"] for t in steps),
        cache_read_tokens=sum(t["read"] for t in steps),
        cache_write_tokens=sum(t["write"] for t in steps),
        reasoning_tokens=sum(t["reasoning"] for t in steps),
        cost_usd=round(cost, 6),
    )

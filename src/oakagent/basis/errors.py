"""Exceptions shared by every module."""

import contextlib
from collections.abc import Collection, Iterator
from pathlib import Path


class Error(Exception):
    """The base of the operational errors a caller handles and goes on from."""


class Fatal(Exception):
    """An error that ends the work in hand. It does not derive from `Error`, so no handler of
    `Error` absorbs it."""


class Busy(Error):
    """A lock another process holds. The work is left for a later tick, not failed."""


class Moved(Busy):
    """The pull request's head moved, or it closed, while its review ran. The review is given up
    there: nothing it found would be posted, and the new head is reviewed on a later tick."""


class Expired(Fatal):
    """The end of the run's time: its deadline passed or the run was stopped."""


class Unslotted(Expired):
    """The end of the run's time, reached while every VM slot was held: the work never started."""


class Stalled(Error):
    """A process that timed out, stopped making progress, or was killed. The run continues."""


class TimedOut(Stalled):
    """A process that ran past its own time limit."""


class OutOfMemory(Error):
    """A stage whose processes were killed for memory more often than allowed. A fresh session
    would grow the same way, so the stage is not tried again in this tick."""


class TooLarge(Error):
    """A commit, or what git says of it, past a size limit. The same commit is past it on every
    try, so its pull request waits for a push."""


class ConfigError(Fatal):
    """A configuration or installation no retry can fix, such as a missing binary or an invalid
    setting. `code` names a refusal the same command overrides with a flag: `recipe` for
    `--recipe-ok`, `replace` for `--replace`."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class ContractError(Error):
    """A stage's output that breaks its contract: missing, invalid JSON or the wrong shape. The
    stage runner retries it in a fresh attempt, except an `AuditError`."""


class CutOff(ContractError):
    """A reply cut off at the model's output limit before the output was written. `stage` is the
    stage's folder, whose attempts keep each cut reply in `truncated-reply.json`."""

    def __init__(self, message: str, stage: Path | None = None):
        super().__init__(message)
        self.stage = stage


class SchemaError(ContractError):
    """An output that does not have the structure its schema gives it, which a session can fix
    in place once told where."""


def placed(error: Exception, where: str) -> Exception:
    """Returns `error` again with `where` named first, keeping its type and its attributes."""
    again = type(error)(f"{where}: {error}")
    again.__dict__.update(error.__dict__)
    return again


@contextlib.contextmanager
def located(where: str) -> Iterator[None]:
    """Names `where` in a `ContractError` raised inside, keeping its type."""
    try:
        yield
    except ContractError as error:
        raise placed(error, where) from error


def unmatched(given: Collection[str], expected: Collection[str]) -> str:
    """Describes the `expected` keys that `given` lacks and the keys it has besides."""
    missing, extra = sorted(set(expected) - set(given)), sorted(set(given) - set(expected))
    return "; ".join(
        [f"missing {', '.join(missing)}"] * bool(missing)
        + [f"unexpected {', '.join(extra)}"] * bool(extra)
    )


class ProviderError(Error):
    """A model provider or checker that failed to answer. The stage runner retries it in a fresh
    attempt, and `Unavailable` marks the failures no pull request causes."""


class Unavailable(ProviderError):
    """A model endpoint that is down, rate limited or refuses the credential. The failure is no
    pull request's fault."""


class AuditError(ContractError):
    """A reference audit that failed after the output validated. The stage is not run again."""


class CitationError(AuditError):
    """A citation of a consulted corpus at a file or lines it does not have. The stage is run
    again and told why, since only the citation is wrong."""


# The errors a caller handles and goes on from. A `Fatal` error propagates to a boundary that
# reports it; anything else is a bug: it propagates, or a boundary that must go on logs it with its
# traceback.
OPERATIONAL = (Error, OSError)

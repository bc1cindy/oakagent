"""The GitHub account the harness acts as."""

import contextlib
import dataclasses
import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from oakagent.basis import disk, envfile, errors, log

if TYPE_CHECKING:
    from oakagent.basis.github import Client

TOKEN_ENV = "OAKAGENT_GITHUB_TOKEN"


class Identity(Protocol):
    """A GitHub login and the token that acts as it. The token is read through a call, so an
    implementation can refresh it."""

    @property
    def login(self) -> str:
        """The account the token must belong to."""
        ...

    def token(self) -> str:
        """Returns the token to send in each request."""
        ...


@dataclasses.dataclass(frozen=True)
class Token:
    """A fixed token. Its secret is left out of `repr`, so a logged identity does not leak it."""

    login: str
    secret: str = dataclasses.field(repr=False)

    def token(self) -> str:
        """Returns the secret unchanged."""
        return self.secret


def from_home(home: Path, login: str) -> Token:
    """Returns the token in `OAKAGENT_GITHUB_TOKEN`, else in `home/github-token`, warning when
    that file's mode gives more than `disk.private` gives a secret in `home`. Raises
    `ConfigError` when neither holds one."""
    path = home / "github-token"
    secret = envfile.get(TOKEN_ENV)
    if secret:
        # A token written to the file later, by `connect github` or `secret set`, is not the one
        # in use, and nothing else says so.
        with contextlib.suppress(OSError, ValueError):
            if (held := path.read_text().strip()) and held != secret:
                log.info(
                    f"warning: {TOKEN_ENV} is set, in the environment or in {home / 'env'}, and "
                    f"is used instead of the different token in {path}; remove it to use the file"
                )
    if not secret:
        try:
            secret = path.read_text().strip()
            # The mode `secret set` writes the file with, which a home shared through an ACL
            # makes 0640: 0600 there would lock out the accounts the ACL names.
            mode = disk.private(home, secret=True)
            if path.stat().st_mode & 0o777 & ~mode:
                log.info(
                    f"warning: other users may read the GitHub token; run chmod {mode:o} {path}"
                )
        except FileNotFoundError:
            pass
        except OSError as error:
            raise errors.ConfigError(
                f"cannot read the GitHub token file {path}: {error}"
            ) from error
    if not secret:
        raise errors.ConfigError(f"no GitHub token: set {TOKEN_ENV} or write it to {path}")
    return Token(login, secret)


def verify(identity: Identity, github: "Client") -> None:
    """Raises `errors.Error` unless the token belongs to `identity.login`, so a token for another
    account never posts under the configured name."""
    actual = github.get("/user").get("login")
    if actual != identity.login:
        raise errors.Error(f"token belongs to {actual}, configured login is {identity.login}")


def author(item: Mapping[str, Any]) -> str | None:
    """Returns the login that wrote a GitHub item: a pull request, comment, review or reaction."""
    return (item.get("user") or {}).get("login")


def named(login: str) -> re.Pattern[str]:
    """Returns a pattern that matches a mention of `login` but not of a longer name that starts
    with it."""
    return re.compile(rf"(?<![\w-])@{re.escape(login)}(?![\w-])", re.I)


def is_self(item: Mapping, identity: Identity) -> bool:
    """Returns whether oakagent's own account wrote `item`."""
    return author(item) == identity.login

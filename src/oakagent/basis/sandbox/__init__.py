"""Sandboxes that confine a model agent's session and every program the session starts.

The adversary is the agent, steered by text in the pull request under review, together with
every program it starts. A session reads the system's programs and libraries, the configured tool
paths and the paths its caller lists, and it writes only its workspace and the listed writable
paths. The rest of the home stays unreadable, and `hidden` paths stay unreadable even under a
readable tree. The network reaches only the loopback ports of the proxies, so egress goes through
their allowlists.

The confinement still lets a session read everything mounted for it, spend what the proxies
relay, and use CPU and memory up to the limits its caller sets. `capsem` runs each session in a
virtual machine of its own.
"""

import contextlib
import dataclasses
import enum
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit


class Network(enum.Enum):
    """A network a session gets without proxies. `NONE` reaches nothing, loopback included."""

    NONE = "none"


@dataclasses.dataclass(frozen=True)
class Proxied:
    """A network that reaches only `ports` of the host's loopback, where the proxies listen."""

    ports: tuple[int, ...]


def proxied(*urls: str) -> Proxied:
    """Returns the network that reaches the proxies at `urls`. A URL with no port adds nothing."""
    ports = (urlsplit(url).port for url in urls)
    return Proxied(tuple(port for port in ports if port))


class Sandbox(Protocol):
    """What confines a session, whose mounts and network are fixed when it starts."""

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
    ) -> contextlib.AbstractContextManager[list[str]]:
        """Yields the confined command, which must run before the context exits.

        `hidden` stays unreadable, except the paths given here that lie inside it. `keep` lists
        the paths, at or under `work` or a writable path, whose writes the caller reads once the
        session ends; no other write is returned. `opened` names the folders and files oakagent
        itself opens inside `hidden`: a `readonly` path inside `hidden` that it does not cover is
        refused, since it may come from a pull request's text.
        """
        ...


def inside(path: Path, hidden: Sequence[Path]) -> bool:
    """Returns whether `path`, with links resolved, is one of `hidden` or lies under one. Such a
    path is mounted after `hidden` is masked, so it stays reachable."""
    resolved = path.resolve()
    return any(resolved == h.resolve() or h.resolve() in resolved.parents for h in hidden)

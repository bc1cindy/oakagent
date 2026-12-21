"""The services one review run shares."""

import dataclasses
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from oakagent import ledger
from oakagent.basis import agents, clock, disk, github, identity, repository, store
from oakagent.basis.agents import opencode
from oakagent.basis.privacy import Visibility
from oakagent.basis.stage import Agent, References
from oakagent.config import ChatMode, Config, Mode

# The file of a review's folder that records what its chain of stages held.
CHAIN = "chain-holds.json"


def visibility(pr: Mapping[str, Any]) -> Visibility:
    """Returns the visibility of the pull request's base repository. A private repository's code is
    private data."""
    return Visibility.of(((pr.get("base") or {}).get("repo") or {}).get("private"))


def over(ctx: "Context", root: Path) -> "Context":
    """Returns `ctx` for sessions over the review in `root`, whose agent holds the repository as
    that review recorded it. A check made after the review runs with the tick's context, which
    names no repository, so without this a private repository's code would be held as public. A
    review that recorded no pull request is held as private, and so is one whose chain of stages
    held private data, since what those stages wrote is read by every later session."""
    pr = disk.read(root / "pr.json", None)
    held = visibility(pr) if isinstance(pr, dict) else Visibility.PRIVATE
    if disk.read(root / CHAIN, None) == Visibility.PRIVATE.value:
        held = Visibility.PRIVATE
    return dataclasses.replace(ctx, agent=ctx.agent.over(held))


def clone(ctx: "Context", repo: str) -> repository.Repository:
    """Returns the cached clone of `repo`, on the GitHub whose API `github.api` names."""
    return repository.Repository(
        ctx.home / "cache" / "repos",
        repo,
        ctx.identity,
        ctx.deadline,
        remote=github.web(ctx.config.github.api),
    )


def record(root: Path, held: Visibility) -> None:
    """Records in the review at `root` what its chain of stages held, for `over` to read."""
    disk.write(root / CHAIN, held.value)


@dataclasses.dataclass(frozen=True)
class Context:
    """The services of one review run. It is frozen, so `within` returns a copy and a narrower
    deadline never leaks into the caller's context."""

    home: Path
    config: Config
    store: store.Store
    ledger: ledger.Ledger
    github: github.Client
    identity: identity.Identity
    agent: Agent
    deadline: clock.Deadline
    references: References | None
    mode: Mode
    runtimes: dict[str, agents.Runtime] = dataclasses.field(default_factory=dict)

    def within(self, deadline: clock.Deadline) -> "Context":
        """Returns the same services with every wait in them bounded by `deadline`."""
        return dataclasses.replace(
            self,
            deadline=deadline,
            agent=self.agent.bound(self.agent.references, deadline=deadline),
            github=self.github.within(deadline),
        )

    def agent_for(self, mode: ChatMode | None, stages: Collection[str]) -> Agent:
        """Returns an agent that runs `stages` on the mode's runtime and model, or the context's own
        agent when `mode` is None. Each alternate runtime is built once per context and shares the
        primary's sandbox, limits and key proxy."""
        if mode is None:
            return self.agent
        settings = self.agent.settings
        models = {**settings.models, **dict.fromkeys(stages, mode.model)}
        return self.agent.bound(
            self.agent.references,
            settings=dataclasses.replace(settings, models=models),
            hooks=self.agent.hooks,
            runtime=self.agent.runtime if mode.runtime is None else self._runtime(mode.runtime),
        )

    def _runtime(self, name: str) -> agents.Runtime:
        if name not in self.runtimes:
            provider = self.config.agents.alternates[name]
            self.runtimes[name] = opencode.OpenCode(
                dataclasses.replace(self.config.agents, provider=provider)
            )
        return self.runtimes[name]

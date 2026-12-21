"""The configuration sections the stage runner, the model runtimes and the sandboxes read."""

import dataclasses
import ipaddress
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from oakagent.basis import egress, envfile, errors

GITHUB_API = "https://api.github.com"
# `PRIVATE_EGRESS` holds the Rust registries, and GitHub for git dependencies.
PRIVATE_EGRESS = (
    "crates.io",
    "index.crates.io",
    "static.crates.io",
    "github.com",
    "codeload.github.com",
)
# The hosts a session over public code reaches by default: GitHub, and where the tools of the
# built-in runners get packages and toolchains.
HOSTS = (
    "github.com",
    "api.github.com",
    "codeload.github.com",
    "raw.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "crates.io",
    "index.crates.io",
    "static.crates.io",
    "static.rust-lang.org",
    "docs.rs",
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "proxy.golang.org",
    "sum.golang.org",
    "cache.nixos.org",
)
WINDOW = 262144


def at_least(section: object, name: str, least: float, *keys: str) -> None:
    """Checks that each of `keys` in the section `name` is `least` or more, or unset. A smaller
    number raises `ConfigError`."""
    for key in keys:
        value = getattr(section, key)
        if value is not None and value < least:
            raise errors.ConfigError(f"{name}.{key} must be at least {least}")


def _address(host: str) -> bool:
    """Returns whether `host` is an IP literal, or a name whose last label is a number, which no
    host name has."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host.rpartition(".")[2].isdigit()
    return True


def destinations(key: str, entries: tuple[str, ...]) -> None:
    """Checks that each of `entries` is a host name, matched exactly and on port 443, or a host name
    and a port. An address raises `ConfigError`, as does any other entry."""
    for entry in entries:
        host = entry.rpartition(":")[0] if entry.count(":") == 1 else entry
        if _address(host.strip("[]")):
            raise errors.ConfigError(f"{key} names hosts, not an address: {entry!r}")
        try:
            egress.destination(entry)
        except errors.ConfigError:
            raise errors.ConfigError(
                f"{key} entries are host names, optionally with :port, not {entry!r}"
            ) from None


@dataclasses.dataclass(frozen=True, slots=True)
class Identity:
    """The `identity` section. `login` is the GitHub account that posts, and the token must
    belong to it before anything is posted. `previous_logins` posted for this home before, and
    what they said counts as said."""

    login: str
    previous_logins: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True, slots=True)
class Models:
    """The `models` section: model IDs as the provider names them, without its prefix. `stages`
    overrides `verify` for the verifying stages and `review` for the rest."""

    review: str
    verify: str
    stages: Mapping[str, str] = dataclasses.field(default_factory=dict)


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def upstream_problem(url: str) -> str | None:
    """Returns the reason the key proxy cannot forward to `url`, or `None` when it can."""
    target = urlsplit(url)
    if not target.hostname:
        return "must be an https URL with a host"
    if target.scheme == "https" or (target.scheme == "http" and _loopback(target.hostname)):
        return None
    return "must be https, or http only on a loopback host"


@dataclasses.dataclass(frozen=True, slots=True)
class Provider:
    """How OpenCode reaches the models, and the only URL the key proxy forwards to. `base_url`
    must be https, or http on a loopback host, so the key never crosses a network in clear. The
    key is the variable `api_key_env` names, else the contents of the secret file
    `api_key_file`, which the caller resolves against the home."""

    id: str = ""
    npm: str = ""
    base_url: str = ""
    api_key_env: str = ""
    api_key_file: str | None = None
    options: Mapping[str, Any] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        problem = upstream_problem(self.base_url) if self.base_url else None
        if problem:
            raise errors.ConfigError(f"agents.provider.base_url {problem}: {self.base_url}")

    def key(self) -> str:
        """Returns the model key: the variable `api_key_env` names when it is set, else the
        contents of `api_key_file`. A file that is configured but missing, unreadable or empty
        raises `ConfigError` naming it, and no key at all raises `ProviderError`."""
        if self.api_key_env and (value := envfile.get(self.api_key_env)):
            return value
        if self.api_key_file:
            path = Path(self.api_key_file).expanduser()
            try:
                value = path.read_text().strip()
            except OSError as error:
                raise errors.ConfigError(
                    f"cannot read the model key file {path}: {error.strerror or error}"
                ) from error
            if not value:
                raise errors.ConfigError(f"the model key file {path} is empty")
            return value
        if not self.api_key_env:
            raise errors.ProviderError(
                "agents.provider.api_key_env names no environment variable, and "
                "agents.provider.api_key_file no file"
            )
        raise errors.ProviderError(f"the provider key is missing: set {self.api_key_env}")

    def rooted(self, home: Path) -> "Provider":
        """Returns the provider with a relative `api_key_file` resolved against `home`."""
        if not self.api_key_file:
            return self
        return dataclasses.replace(
            self, api_key_file=str(home / Path(self.api_key_file).expanduser())
        )


@dataclasses.dataclass(frozen=True, slots=True)
class Agents:
    """The `agents` section: the runtime binary, its providers, and the timeouts and per-model
    settings every session reads. `retries` is at most 1, and a retry runs in a fresh folder. A
    zero `hang_secs` stops no quiet session."""

    runtime: Literal["opencode"] = "opencode"
    binary: str = "opencode"
    provider: Provider = dataclasses.field(default_factory=Provider)
    alternates: Mapping[str, Provider] = dataclasses.field(default_factory=dict)
    tool_paths: tuple[str, ...] = ()
    retries: int = 1
    timeout_secs: int = 3600
    decision_timeout_secs: int = 1800
    hang_secs: int = 900
    context_windows: Mapping[str, int] = dataclasses.field(default_factory=dict)
    temperatures: Mapping[str, float | None] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        if not 0 <= self.retries <= 1:
            raise errors.ConfigError("agents.retries must be 0 or 1")
        if any(tokens < 1 for tokens in self.context_windows.values()):
            raise errors.ConfigError("agents.context_windows must be at least 1 token")
        at_least(self, "agents", 1, "timeout_secs", "decision_timeout_secs")
        at_least(self, "agents", 0, "hang_secs")

    def window(self, model: str) -> int:
        """Returns the context window, in tokens, of a model as `models` names it, or `WINDOW` when
        `context_windows` does not name it."""
        return self.context_windows.get(model, WINDOW)


@dataclasses.dataclass(frozen=True, slots=True)
class Sandbox:
    """The `sandbox` section. `private_egress` names hosts only, never addresses, because the
    egress proxy matches the name a session asks for. Each session runs in a Capsem VM of its own
    (`sandbox/capsem.py`), made from the image `capsem_image` with `vm_memory_mb` of memory and
    `vm_cpus` processors, reaching the session's proxies through the box router whose control socket
    is `capsem_router` and whose port is `capsem_router_port`. No session runs without an image.
    `vm_disk_mb` bounds the volume that carries a session's writes to the next session of its work
    folder. `capsem_home` is the Capsem home of the user that runs it, `capsem_registry_ca` the CA
    of a private image registry, and `capsem_provided` the host paths the image holds at the same
    place, which are never synced."""

    hidden: tuple[str, ...] = ()
    private_egress: tuple[str, ...] = PRIVATE_EGRESS
    vm_memory_mb: int = 2048
    vm_cpus: int = 2
    vm_disk_mb: int = 8192
    capsem_image: str = ""
    capsem_router: str = "/run/boxrouter/ctl.sock"
    capsem_router_port: int = 80
    capsem_home: str = ""
    capsem_registry_ca: str = ""
    capsem_provided: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        destinations("sandbox.private_egress", self.private_egress)
        if self.vm_memory_mb < 512:
            raise errors.ConfigError("sandbox.vm_memory_mb must be at least 512")
        if self.vm_cpus < 1:
            raise errors.ConfigError("sandbox.vm_cpus must be at least 1")
        if self.vm_disk_mb < 256:
            raise errors.ConfigError("sandbox.vm_disk_mb must be at least 256")
        if not 1 <= self.capsem_router_port <= 65535:
            raise errors.ConfigError("sandbox.capsem_router_port must be from 1 to 65535")


# The name `Egress.stages` gives the harness's own commands, the tests and builds it runs with no
# model.
COMMANDS = "commands"


@dataclasses.dataclass(frozen=True, slots=True)
class Egress:
    """The `egress` section: the only hosts a session over public code reaches. `stages` gives a
    stage, or `COMMANDS` for the harness's own commands, a list of its own in place of `allow`. A
    session holding private data reaches no host whatever this says."""

    allow: tuple[str, ...] = HOSTS
    stages: Mapping[str, tuple[str, ...]] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        destinations("egress.allow", self.allow)
        for stage, entries in self.stages.items():
            destinations(f"egress.stages.{stage}", entries)

    def hosts(self, stage: str) -> tuple[str, ...]:
        """Returns the hosts a session of `stage` reaches."""
        return self.stages.get(stage, self.allow)


@dataclasses.dataclass(frozen=True, slots=True)
class Limits:
    """The `limits` section: memory, disk, request and token caps, and retention. A zero
    `max_tokens_per_day`, `min_free_gb`, `nix_gc_below_gb`, `shed_below_memory_pct`,
    `min_free_memory_pct` or `keep_closed_days` turns that check off."""

    max_process_mb: int = 4096
    max_agent_mb: int | None = None
    max_stage_mb: int = 6144
    shed_below_memory_pct: int = 10
    min_free_gb: int = 5
    min_free_memory_pct: int = 25
    nix_gc_below_gb: int = 0
    nix_gc_target_gb: int = 30
    max_session_requests: int = 2500
    max_tokens_per_day: int = 0
    keep_closed_days: int = 30
    keep_runs_per_pr: int = 3

    def __post_init__(self) -> None:
        if self.max_session_requests < 1:
            raise errors.ConfigError("limits.max_session_requests must be at least 1")
        if self.max_tokens_per_day < 0:
            raise errors.ConfigError("limits.max_tokens_per_day must not be negative")
        # The weekly question allowance counts the posts of the last seven days.
        if self.keep_closed_days and self.keep_closed_days < 7:
            raise errors.ConfigError("limits.keep_closed_days must be 0 or at least 7")
        at_least(self, "limits", 1, "max_process_mb", "max_agent_mb", "max_stage_mb")
        at_least(self, "limits", 1, "keep_runs_per_pr")
        at_least(self, "limits", 0, "min_free_gb", "nix_gc_below_gb")
        for key in ("shed_below_memory_pct", "min_free_memory_pct"):
            if not 0 <= getattr(self, key) < 100:
                raise errors.ConfigError(f"limits.{key} must be from 0 to 99")
        if self.nix_gc_below_gb and self.nix_gc_target_gb < self.nix_gc_below_gb:
            raise errors.ConfigError(
                "limits.nix_gc_target_gb must be at least limits.nix_gc_below_gb"
            )


@dataclasses.dataclass(frozen=True, slots=True)
class Crosscheck:
    """The `crosscheck` section: the Codex and Claude checkers, each reaching its provider with
    its own login. Their hosts are reached directly, outside the key proxy. A relative login file
    is read from the home, which the caller resolves through `rooted`. The Codex login defaults to
    one of oakagent's own in the home, since each session holds a copy of it."""

    timeout_secs: int = 900
    codex_auth_file: str = "codex/auth.json"
    claude_token_file: str | None = None
    # Each checker's own login reaches its provider at these hosts, for a session holding private
    # data.
    codex_hosts: tuple[str, ...] = ("chatgpt.com", "auth.openai.com", "api.openai.com")
    claude_hosts: tuple[str, ...] = ("api.anthropic.com",)

    def __post_init__(self) -> None:
        at_least(self, "crosscheck", 1, "timeout_secs")
        destinations("crosscheck.codex_hosts", self.codex_hosts)
        destinations("crosscheck.claude_hosts", self.claude_hosts)

    def rooted(self, home: Path) -> "Crosscheck":
        """Returns the section with a relative `codex_auth_file` or `claude_token_file` resolved
        against `home`, after expanding `~`."""
        token = self.claude_token_file
        return dataclasses.replace(
            self,
            codex_auth_file=str(home / Path(self.codex_auth_file).expanduser()),
            claude_token_file=str(home / Path(token).expanduser()) if token else token,
        )


@dataclasses.dataclass(frozen=True, slots=True)
class StageSettings:
    """The settings every stage reads, and the ones the caller gives named stages apart from the
    rest: `deciding` stages run under the shorter decision timeout, and `unchanged` names the
    workspace folders an agent must leave as they were. `untrusted` names the input files a session
    holding private data must never receive."""

    agents: Agents
    sandbox: Sandbox
    limits: Limits
    login: str
    model: str
    models: Mapping[str, str] = dataclasses.field(default_factory=dict)
    egress: Egress = dataclasses.field(default_factory=Egress)
    temperatures: Mapping[str, float] = dataclasses.field(default_factory=dict)
    deciding: frozenset[str] = frozenset()
    unchanged: tuple[str, ...] = ()
    untrusted: tuple[str, ...] = ()

    def model_for(self, stage: str) -> str:
        """Returns the model `models` names for `stage`, else the default `model`."""
        return self.models.get(stage, self.model)

    def temperature_for(self, stage: str) -> float | None:
        """Returns the stage's temperature, or its model's own when the model has one. `None` means
        no temperature is sent."""
        model = self.model_for(stage)
        if model in self.agents.temperatures:
            return self.agents.temperatures[model]
        return self.temperatures.get(stage, 0)

    def timeout_for(self, stage: str) -> float:
        """Returns `agents.timeout_secs`, or the shorter `decision_timeout_secs` for a stage in
        `deciding`."""
        limit = float(self.agents.timeout_secs)
        return min(limit, self.agents.decision_timeout_secs) if stage in self.deciding else limit


@dataclasses.dataclass(frozen=True, slots=True)
class Corpus:
    """Local material given read-only to the named stages of the matching repositories, when
    the reviewed tree holds one of `when_files`. A public corpus may be quoted where the agent
    posts; a private one never is. A corpus that leaves out `stages` takes the caller's default."""

    source: str
    description: str
    repos: tuple[str, ...]
    stages: tuple[str, ...] | None = None
    skill: str | None = None
    public: bool = False
    when_files: tuple[str, ...] = ()
    enabled: bool = True

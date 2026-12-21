"""`oakagent check`: each thing a home needs to review, whether it holds, and how to fix it.

Every item is `{"item", "ok", "detail", "fix"}`. `ok` is None when the check cannot tell, and `fix`
is one sentence with the command or the click that resolves the item, or None when it holds.
"""

import os
import shlex
import shutil
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import oakagent
from oakagent import config
from oakagent.basis import config as coreconfig
from oakagent.basis import errors, github, identity
from oakagent.basis.agents import claude, codex
from oakagent.basis.sandbox import capsem
from oakagent.runtimes import listed, provider, upkeep
from oakagent.setup import service, units, wizard

# The shape `check --json` prints; see `cli._show`.
SCHEMA_VERSION = 1
Connect = Callable[[identity.Identity, str], github.Client]
Item = dict[str, Any]
FAILED = (errors.Error, errors.Fatal, OSError)


def connect(who: identity.Identity, api: str) -> github.Client:
    """Returns a GitHub client that reads as `who` and refuses every write."""
    return github.GitHub(who, api, user_agent=oakagent.USER_AGENT, dry=True)


def item(name: str, ok: bool | None, detail: str, fix: str | None = None) -> Item:
    """Returns one item of the check. An item that holds carries no fix."""
    return {"item": name, "ok": ok, "detail": detail, "fix": None if ok else fix}


def command(home: Path, words: str) -> str:
    """Returns `oakagent words` as the person types it for `home`."""
    where = "" if home == upkeep.default_home() else f" --home {home}"
    return f"`oakagent{where} {words}`"


def run(
    home: Path,
    settings: config.Config,
    *,
    connecting: Connect | None = None,
    fetch: provider.Fetch | None = None,
    env: Mapping[str, str] = os.environ,
    services: Sequence[units.Unit] | None = None,
) -> list[Item]:
    """Returns every item of the check for the home and its loaded `settings`. GitHub is reached
    through `connecting` and the provider through `fetch`, both read-only. `services` are the
    systemd units that run the home, looked up when not given."""
    if services is None:
        services = units.running(home)
    return [
        *github_items(home, settings, connecting or connect, services=services, env=env),
        *_provider(home, settings, fetch or provider.fetch, services, env),
        *_crosscheck(home, settings),
        *_tools(settings),
        item("mode", True, f"{settings.mode.value}: {_MODES[settings.mode]}"),
        _token_cap(home, settings),
        _egress(settings),
        _service(home, settings, env, services),
    ]


def elsewhere(variable: str, services: Sequence[units.Unit], env: Mapping[str, str]) -> str | None:
    """Returns how a unit that runs the home sets `variable` when this shell lacks it, or None.
    Without it here, the items that need its value cannot be checked, though the service has it."""
    if not variable or env.get(variable, "").strip():
        return None
    for unit in services:
        if how := unit.provides(variable):
            return f"set by {unit.name} through {how}, not in this shell"
    return None


_MODES = {config.Mode.DRY: "reviews post nothing", config.Mode.LIVE: "reviews post"}


def github_items(
    home: Path,
    settings: config.Config,
    connecting: Connect = connect,
    *,
    services: Sequence[units.Unit] = (),
    env: Mapping[str, str] = os.environ,
) -> list[Item]:
    """Returns the GitHub items of the check: the token's login, its permissions and the
    repositories it sees, through the read-only `connecting`. A token missing here that one of
    `services` sets leaves them unknown rather than failed."""
    login, owner = settings.identity.login, settings.github.owner
    paste = f"paste it into {command(home, 'secret set github-token')}."
    if owner:
        made = wizard.token_url(
            owner,
            chat=settings.chat.run is not config.Running.OFF,
            web=github.web(settings.github.api),
        )
        paste = f"Create a token of {login} at {made} and {paste}"
    else:
        paste = f"Create a token of {login} and {paste}"
    names = ("github-permissions", "github-repos")
    try:
        token = identity.from_home(home, login)
    except errors.ConfigError as error:
        if why := elsewhere(identity.TOKEN_ENV, services, env):
            later = [item(n, None, f"not checked: the token is {why}") for n in names]
            return [item("github-token", None, why), *later]
        later = [item(n, None, "needs the GitHub token first") for n in names]
        return [item("github-token", False, str(error), paste), *later]
    client = connecting(token, settings.github.api)
    try:
        identity.verify(token, client)
    except FAILED as error:
        later = [item(n, None, "needs a token GitHub accepts for the login") for n in names]
        return [item("github-token", False, str(error), paste), *later]
    try:
        repos = listed.visible(client, settings)
    except FAILED as error:
        fix = "Give the token access to the owner's repositories on its GitHub settings page."
        return [
            item("github-token", True, f"the token belongs to {login}"),
            item("github-permissions", None, "needs the repositories first"),
            item("github-repos", False, f"cannot list the repositories: {error}", fix),
        ]
    return [
        item("github-token", True, f"the token belongs to {login}"),
        _permissions(client, settings, repos),
        _repos(home, settings, repos),
    ]


def _permissions(client: github.Client, settings: config.Config, repos: list[Any]) -> Item:
    """Checks a classic token's scopes, or for a fine-grained one that it reads pull requests:
    GitHub tells no token its own permissions, and a write is tested only by writing."""
    try:
        _, headers = client.request("/user")
    except FAILED as error:
        return item("github-permissions", None, f"cannot ask GitHub: {error}")
    scopes = headers.get("X-OAuth-Scopes")
    if scopes is not None:
        held = {s.strip() for s in scopes.split(",") if s.strip()}
        if held & {"repo", "public_repo"}:
            return item("github-permissions", True, f"classic token with {', '.join(sorted(held))}")
        has = ", ".join(sorted(held)) or "none"
        return item(
            "github-permissions",
            False,
            f"classic token without repo or public_repo (it has {has})",
            "Add the repo scope, or public_repo for public repositories, at "
            f"{github.web(settings.github.api)}/settings/tokens.",
        )
    if not repos:
        return item("github-permissions", None, "no repository to read pull requests from")
    repo = repos[0]["full_name"]
    try:
        client.get(f"/repos/{repo}/pulls?state=all&per_page=1")
    except FAILED as error:
        return item(
            "github-permissions",
            False,
            f"cannot read the pull requests of {repo}: {error}",
            "Grant the token Pull requests: read and write at "
            f"{github.web(settings.github.api)}/settings/personal-access-tokens.",
        )
    chat = " and Issues" if settings.chat.run is not config.Running.OFF else ""
    return item(
        "github-permissions",
        True,
        f"reads the pull requests of {repo}; write access to Pull requests{chat} shows on the "
        "first post",
    )


def _repos(home: Path, settings: config.Config, repos: list[Any]) -> Item:
    """Checks that the token sees the repositories the reviews take."""
    owner = settings.github.owner or "the configured owners"
    seen = {r["full_name"].lower() for r in repos}
    missing = sorted(r for r in settings.github.repos if r.lower() not in seen)
    if missing:
        return item(
            "github-repos",
            False,
            f"github.repos names repositories the token cannot see: {', '.join(missing)}",
            f"Grant the token access to them, or pick from {command(home, 'repos')}.",
        )
    if not repos:
        return item(
            "github-repos",
            False,
            f"the token sees no repository of {owner}",
            f"Add {owner}'s repositories under Repository access on the token's GitHub page.",
        )
    return item("github-repos", True, f"sees {len(repos)} repositories of {owner}")


def _provider(
    home: Path,
    settings: config.Config,
    fetch: provider.Fetch,
    services: Sequence[units.Unit],
    env: Mapping[str, str],
) -> list[Item]:
    given = settings.agents.provider
    models = {"model-review": settings.models.review, "model-verify": settings.models.verify}
    into = command(home, "secret set model-key")
    paste = f"paste the key into {into}."
    if page := wizard.KEY_PAGES.get(given.id):
        paste = f"create a key at {page} and paste it into {into}."
    if given.id == "openrouter":
        paste = f"run {command(home, 'connect openrouter')}, or {paste}"
    paste = paste[0].upper() + paste[1:]
    try:
        key = given.key()
    except (errors.ConfigError, errors.ProviderError) as error:
        if why := elsewhere(given.api_key_env, services, env):
            later = [item(n, None, f"not checked: the key is {why}") for n in models]
            return [item("provider", None, why), *later]
        later = [item(n, None, "needs the model key first") for n in models]
        return [item("provider", False, str(error), paste), *later]
    found = provider.listing(given, key, fetch)
    if found.status is None:
        fix = f"Check agents.provider.base_url ({given.base_url}) and the network."
        reached = item("provider", False, found.problem or "no answer", fix)
    elif found.refused:
        reached = item("provider", False, found.problem or "key refused", paste)
    elif 200 <= found.status < 300:
        reached = item("provider", True, f"{given.base_url} accepts the key")
    else:
        reached = item("provider", None, f"{found.problem}, so the key is untested")
    return [reached, *(_model(home, given, name, m, found) for name, m in models.items())]


def _model(
    home: Path, given: coreconfig.Provider, name: str, model: str, found: provider.Listing
) -> Item:
    if found.ids is None:
        return item(name, None, f"{model}: unknown, the provider listed no models")
    if provider.model_id(given, model) in found.ids:
        return item(name, True, f"{model} is listed by the provider")
    key = "models." + name.removeprefix("model-")
    words = f"config set {key} ID --recipe-ok"
    fix = f"Pick an id from {command(home, 'models')} and run {command(home, words)}."
    return item(name, False, f"the provider lists no model {model}", fix)


def _crosscheck(home: Path, settings: config.Config) -> list[Item]:
    """Checks the Codex login and the Claude token, each only when the configuration uses it."""
    models = settings.models
    if models.checkers is not None:
        runtimes = {c.runtime for c in models.checkers}
        asked, claimed = "codex" in runtimes, "claude" in runtimes
    else:
        asked = models.crosscheck is not None
        claimed = models.crosscheck_fallback == "claude" and bool(
            models.crosscheck_fallback_model or settings.crosscheck.claude_token_file
        )
    found = []
    if asked:
        auth = Path(settings.crosscheck.codex_auth_file).expanduser()
        folder = shlex.quote(str(auth.parent))
        try:
            codex.login(auth)
        except (errors.ConfigError, errors.ProviderError) as error:
            fix = (
                f"Run `mkdir -p {folder} && CODEX_HOME={folder} codex login` "
                "as the account oakagent runs as."
            )
            found.append(item("codex", False, str(error), fix))
        else:
            found.append(item("codex", True, f"signed in: {auth}"))
    if claimed:
        try:
            claude.Claude(settings.crosscheck).token()
        except (errors.ConfigError, OSError) as error:
            fix = (
                "Run `claude setup-token` and paste the token into "
                f"{command(home, 'secret set claude-token')}."
            )
            found.append(item("claude", False, str(error), fix))
        else:
            found.append(item("claude", True, f"token in {settings.crosscheck.claude_token_file}"))
    return found


def _tools(settings: config.Config) -> list[Item]:
    found = [_capsem(settings)]
    binary = settings.agents.binary
    where = shutil.which(binary)
    found.append(
        item("opencode", True, f"found at {where}")
        if where
        else item(
            "opencode",
            False,
            f"OpenCode not found as {binary!r}",
            "Install OpenCode from https://opencode.ai, or set agents.binary to its path.",
        )
    )
    return found


def _capsem(settings: config.Config) -> Item:
    try:
        capsem.check(capsem.options(settings.sandbox))
    except errors.ConfigError as error:
        return item(
            "capsem", False, str(error), "Set up Capsem and the box router: docs/capsem.md."
        )
    return item("capsem", True, "the Capsem service and the box router answer")


def _token_cap(home: Path, settings: config.Config) -> Item:
    """Warns, without failing the check, when no daily token cap bounds what the provider bills."""
    cap = settings.limits.max_tokens_per_day
    if cap:
        return item("token-cap", True, f"no model work starts past {cap} tokens in 24 hours")
    words = f"config set limits.max_tokens_per_day {wizard.DAILY_TOKENS}"
    return item("token-cap", None, f"no daily token cap: set one with {command(home, words)}")


def _egress(settings: config.Config) -> Item:
    """Says how many hosts a session over public code reaches."""
    count = len(settings.egress.allow)
    return item("egress", True, f"sessions over public code reach {count} listed hosts")


def _service(
    home: Path,
    settings: config.Config,
    env: Mapping[str, str],
    services: Sequence[units.Unit],
) -> Item:
    """Checks the user service `service install` writes, else any systemd unit, in the user's
    scope or the system's, that runs this home, and that its timer is active. A home that has no
    service yet does not fail, since `daemon` and `run-one` need none."""
    problem = None
    try:
        found = service.installed(home, env=env)
    except errors.ConfigError as error:
        found, problem = False, str(error)
    # The files being in place says nothing of the timer: a unit found stopped is told below.
    if found and (not services or any(u.active for u in services)):
        return item("service", True, "the user service runs this home")
    if services:
        detail = "this home runs from " + "; ".join(u.described() for u in services)
        if any(u.active for u in services):
            return item("service", True, detail)
        unit = services[0]
        started = unit.name.removesuffix(".service") + ".timer" if unit.timer else unit.name
        words = "systemctl --user" if unit.scope == "user" else "sudo systemctl"
        return item("service", False, detail, f"Run `{words} enable --now {started}`.")
    if problem:
        return item("service", None, problem)
    if found is None:
        fix = f"Run {command(home, 'service install --force')}."
        return item("service", False, "the user service is incomplete or runs another home", fix)
    after = " once dry reviews look right" if settings.mode is config.Mode.DRY else ""
    words = command(home, "service install")
    return item("service", None, f"no user service is installed: run {words}{after}")


def failed(items: list[Item]) -> bool:
    """Returns whether any item does not hold."""
    return any(i["ok"] is False for i in items)


def summary(items: list[Item]) -> str:
    """Returns the check as text, one line per item, with its fix after the detail."""
    marks = {True: "ok", False: "FAIL", None: "?"}
    lines = []
    for i in items:
        fix = f" -> {i['fix']}" if i["fix"] else ""
        lines.append(f"{marks[i['ok']]:<4} {i['item']}: {i['detail']}{fix}")
    return "\n".join(lines)

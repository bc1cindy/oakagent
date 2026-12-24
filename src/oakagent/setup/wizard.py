"""First-run setup: asks a few questions, or takes flags, and writes a validated config."""

import dataclasses
import getpass
import re
import urllib.parse
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import oakagent
from oakagent import config
from oakagent.basis import config as coreconfig
from oakagent.basis import disk, errors, github, identity
from oakagent.runtimes import configured, upkeep
from oakagent.setup import secret as vault

Ask = Callable[[str, str], str]
Check = Callable[[str], str]
Answer = Callable[..., str]
Connect = Callable[[identity.Token, str], github.Client]


@dataclasses.dataclass(frozen=True)
class Choice:
    """A provider the wizard offers. An empty `base_url` means the person must give one."""

    id: str
    npm: str
    base_url: str
    key_env: str


ANTHROPIC_MODELS = {"review": "claude-sonnet-5-6", "verify": "claude-opus-5-6"}
PROVIDERS = {
    "anthropic": Choice(
        "anthropic", "@ai-sdk/anthropic", "https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"
    ),
    "openai": Choice("openai", "@ai-sdk/openai", "https://api.openai.com/v1", "OPENAI_API_KEY"),
    "openrouter": Choice(
        "openrouter",
        "@ai-sdk/openai-compatible",
        "https://openrouter.ai/api/v1",
        "OPENROUTER_API_KEY",
    ),
    "openai-compatible": Choice(
        "openai-compatible", "@ai-sdk/openai-compatible", "", "OAKAGENT_MODEL_KEY"
    ),
}


# A GitHub account name: letters, digits and single hyphens. A managed enterprise user's name also
# ends with an underscore and the enterprise's short code.
ACCOUNT = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*(?:_[A-Za-z0-9]+)?")
ACCOUNT_LENGTH = 39
# The daily token cap init offers: tokens billed in any 24 hours, cached input included.
DAILY_TOKENS = 20_000_000
# The shape `init --json` prints; see `cli._show`.
SCHEMA_VERSION = 1
KEY_PAGES = {
    "anthropic": "https://console.anthropic.com/settings/keys",
    "openai": "https://platform.openai.com/api-keys",
    "openrouter": "https://openrouter.ai/settings/keys",
}


def token_url(owner: str, *, chat: bool = False, web: str = "https://github.com") -> str:
    """Returns the page of the GitHub at `web` that creates a fine-grained token for `owner`,
    filled in with a name, a 90 day expiry and the permissions the reviews need, and with `chat`
    those it needs too."""
    extra = {"issues": "write", "discussions": "write"} if chat else {}
    fields = {
        "name": "oakagent",
        "description": "Reviews pull requests with oakagent",
        "target_name": owner,
        "expires_in": "90",
        "metadata": "read",
        "contents": "read",
        "pull_requests": "write",
        **extra,
    }
    query = urllib.parse.urlencode(fields, quote_via=urllib.parse.quote)
    return f"{web}/settings/personal-access-tokens/new?{query}"


def prompt(question: str, default: str) -> str:
    """Asks `question` on the terminal and returns the answer, or `default` for an empty one.

    Without a terminal, a question with no default raises `ConfigError`.
    """
    shown = f" [{default}]" if default else ""
    try:
        return input(f"{question}{shown}: ").strip() or default
    except EOFError:
        if default:
            return default
        print()
        raise errors.ConfigError("no terminal to ask on: pass --yes and the flags") from None


def hidden(question: str, default: str) -> str:
    """Asks `question` without echoing the answer, and returns `default` when there is none."""
    try:
        return getpass.getpass(f"{question}: ").strip() or default
    except EOFError:
        print()
        return default


def _connect(token: identity.Token, api: str) -> github.Client:
    return github.GitHub(token, api, user_agent=oakagent.USER_AGENT)


def _account(value: str) -> str:
    """Returns the GitHub account `value` names, without the `@` people write before it."""
    name = value.removeprefix("@")
    if len(name) > ACCOUNT_LENGTH or not ACCOUNT.fullmatch(name):
        raise errors.ConfigError(f"not a GitHub account name: {value!r}")
    return name


def _known(value: str) -> str:
    name = value.lower()
    if name not in PROVIDERS:
        raise errors.ConfigError(f"unknown provider {name!r}; choose one of {', '.join(PROVIDERS)}")
    return name


def _reachable(value: str) -> str:
    if problem := coreconfig.upstream_problem(value):
        raise errors.ConfigError(f"the base URL {problem}: {value}")
    return value


def _cap(value: str) -> str:
    if not value.isdecimal():
        raise errors.ConfigError(f"the daily token cap must be a whole number: {value}")
    return value


# What an answer must hold, by its key. Each returns the value to write or raises `ConfigError`.
CHECKS: dict[str, Check] = {
    "owner": _account,
    "login": _account,
    "provider": _known,
    "base_url": _reachable,
    "max_tokens_per_day": _cap,
}


def _answers(ask: Ask, given: Mapping[str, str], yes: bool) -> Answer:
    """Returns an `answer` function that takes a flag's value, else the default under `--yes`,
    else the person's answer, asked again until it passes its check. `given` holds checked
    values."""

    def answer(key: str, question: str, default: str = "") -> str:
        flag = "--" + key.replace("_", "-")
        if value := given.get(key):
            return value
        if yes:
            if not default:
                raise errors.ConfigError(f"{flag} is needed with --yes")
            return default
        while True:
            value = ask(question, default).strip() or default
            try:
                if not value:
                    raise errors.ConfigError(f"{question} needs an answer ({flag})")
                return CHECKS.get(key, str)(value)
            except errors.ConfigError as error:
                print(error)

    return answer


def _missing(given: Mapping[str, str]) -> list[str]:
    """Returns every flag `--yes` still needs that `given` leaves out, so one error names them
    all: the owner, the login, and each setting the chosen provider has no default for."""
    name = given.get("provider", "anthropic")
    needed = ["owner", "login"]
    if not PROVIDERS[name].base_url:
        needed.append("base_url")
    if name != "anthropic":
        needed += ["review", "verify"]
    return ["--" + k.replace("_", "-") for k in needed if k not in given]


def _provider(answer: Answer) -> dict[str, str]:
    name = answer("provider", f"Provider ({', '.join(PROVIDERS)})", "anthropic")
    choice = PROVIDERS[name]
    return {
        "id": choice.id,
        "npm": choice.npm,
        "base_url": choice.base_url or answer("base_url", "Base URL of the API"),
        "api_key_env": answer(
            "key_env", "Environment variable that holds the model key", choice.key_env
        ).upper(),
    }


def _has_token(home: Path, login: str) -> bool:
    try:
        identity.from_home(home, login)
    except errors.ConfigError:
        return False
    return True


def _check(home: Path, settings: config.Config, connect: Connect) -> None:
    try:
        token = identity.from_home(home, settings.identity.login)
    except errors.ConfigError as error:
        print(f"GitHub identity not checked: {error}")
        return
    try:
        identity.verify(token, connect(token, settings.github.api))
    except errors.Error as error:
        print(f"GitHub identity check failed: {error}")
    except OSError as error:
        print(f"GitHub identity not checked (network error): {error}")
    else:
        print(f"GitHub identity verified: {token.login}")


def run(
    home: Path,
    *,
    given: Mapping[str, str] | None = None,
    yes: bool = False,
    ask: Ask = prompt,
    secret: Ask = hidden,
    connect: Connect = _connect,
) -> Path:
    """Writes the home's `config.json` in dry mode and returns its path. Flags in `given` answer
    their questions and are checked before any is asked. With `yes`, every other question takes its
    default, and one without a default is an error. An existing config is replaced only when the
    person agrees, never under `yes`, and a copy of it is kept."""
    given = {k: CHECKS.get(k, str)(v.strip()) for k, v in (given or {}).items() if v.strip()}
    if yes and (missing := _missing(given)):
        raise errors.ConfigError(f"--yes also needs {', '.join(missing)}")
    answer = _answers(ask, given, yes)
    path = home / "config.json"
    if path.exists() and (
        yes or ask("Overwrite the existing config? [y/N]", "n").strip().lower() not in ("y", "yes")
    ):
        raise errors.ConfigError(f"{path} exists; nothing was changed")
    owner = answer("owner", "GitHub owner (organization or user)")
    login = answer("login", "Bot login (the GitHub account that posts reviews)")
    pasted = ""
    if _has_token(home, login):
        print(f"GitHub token found in {identity.TOKEN_ENV} or {home / 'github-token'}")
    elif not yes:
        print(f"Create the bot's token here: {token_url(owner)}")
        pasted = secret(f"GitHub token (saved to {home / 'github-token'}; empty to set later)", "")
    provider = _provider(answer)
    models = ANTHROPIC_MODELS if provider["id"] == "anthropic" else {}
    review = answer(
        "review", "Model id for review, as your provider names it", models.get("review", "")
    )
    verify = answer(
        "verify", "Model id for verification, as your provider names it", models.get("verify", "")
    )
    cap = answer("max_tokens_per_day", "Daily token cap, cached input included", str(DAILY_TOKENS))
    raw: dict[str, Any] = {
        "identity": {"login": login},
        "github": {"owner": owner},
        "models": {"review": review, "verify": verify},
        "agents": {"runtime": "opencode", "provider": provider},
        "limits": {"max_tokens_per_day": int(cap)},
        "mode": "dry",
    }
    settings = config.parse(raw)
    if path.exists():
        print(f"the earlier config is kept: {configured.backup(path, path.read_bytes())}")
    disk.write(path, raw, secret=True)
    if pasted.strip():
        vault.write(home / "github-token", pasted.strip())
    print(f"config written: {path}")
    _check(home, settings, connect)
    print("\nNext:")
    where = "" if home == upkeep.default_home() else f" --home {home}"
    if not pasted.strip() and not _has_token(home, login):
        print(
            f"- create the bot's token at {token_url(owner)}, then put it in "
            f"{identity.TOKEN_ENV} or paste it into oakagent{where} secret set github-token"
        )
    if page := KEY_PAGES.get(provider["id"]):
        print(f"- create a model key at {page}")
    if provider["id"] == "openrouter":
        print(f"- or get one in the browser: oakagent{where} connect openrouter")
    print(
        f"- give the model key: paste it into oakagent{where} secret set model-key, or set "
        f"{provider['api_key_env']} in the environment that runs oakagent"
    )
    print(f"- set up the VM that pull request code runs in: oakagent{where} vm install")
    tried = f"oakagent{where} --dry run-one {owner}/<repo> <pr>"
    print(f"- review one pull request without posting: {tried}")
    print(f"- when it looks right: oakagent{where} mode live, then oakagent{where} service install")
    return path


def set_mode(home: Path, mode: str | None) -> None:
    """Switches the home's `config.json` between dry and live and keeps every other setting.
    Without `mode`, prints the current one."""
    path = home / "config.json"
    if not path.exists():
        raise config.missing(path)
    try:
        raw = disk.read(path, None)
    except ValueError as error:
        raise errors.ConfigError(f"invalid JSON in {path}: {error}") from error
    if not isinstance(raw, dict):
        raise errors.ConfigError(f"{path} must hold a JSON object; run oakagent init")
    if mode is None:
        print(f"mode: {config.parse(raw).mode.value} ({path})")
        return
    raw["mode"] = mode
    settings = config.parse(raw)
    # `parse` reads a forced dry run as dry, and the file is written for the runs without it.
    forced = settings.mode.value != mode
    config.confined(dataclasses.replace(settings, mode=config.Mode(mode)))
    disk.write(path, raw, secret=True)
    print(f"mode: {mode} ({path})")
    if forced:
        print(f"OAKAGENT_DRY_RUN=1 is set, so a run stays {settings.mode.value} while it is")

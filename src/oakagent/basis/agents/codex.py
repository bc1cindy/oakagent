"""Codex as a crosscheck, with none of its owner's configuration.

Its login stays with a key proxy outside the sandbox. The session gets a stand-in that works only
at the proxy, while it runs. Codex runs with its shells refused and its other reaching features
off, and reads its inputs only through `reader`, which serves `work` alone. A feature `SHELLS` and
`OFF` do not name stays on.
"""

import base64
import dataclasses
import json
import math
import sys
import tempfile
import time
from collections.abc import Mapping
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from oakagent.basis import (
    agents,
    clock,
    config,
    disk,
    egress,
    errors,
    keyproxy,
    log,
    process,
)
from oakagent.basis.agents import reader

COMPANION = "codex-code-mode-host"
# These features are refused with `--disable`, not turned off, so a Codex that knows neither name
# fails to start instead of running with a shell it calls something else.
SHELLS = ("shell_tool", "unified_exec")
# These features could reach past the inputs. They are turned off where this Codex knows them.
OFF = (
    "apps",
    "plugins",
    "browser_use",
    "computer_use",
    "image_generation",
    "multi_agent",
    "view_image",
)
# The name of the key proxy in Codex's configuration. Codex compresses its requests and compacts
# at the provider only for a provider named OpenAI, and the proxy admits neither.
PROVIDER = "oakagent"
AUTH_LIMIT = 2**20
# Where each kind of login is spent, and where a ChatGPT login's tokens are renewed.
ACCOUNT = "https://chatgpt.com/backend-api/codex"
API = "https://api.openai.com/v1"
TOKENS = "https://auth.openai.com/oauth/token"
# A ChatGPT token lasts days. Renewing it a day early leaves many checks to try again in.
RENEW_SECONDS = 24 * 3600
RENEW_TIMEOUT = 30


@dataclasses.dataclass(frozen=True)
class Login:
    """A credential for the key proxy: the token, where it is spent and the headers it needs."""

    key: str = dataclasses.field(repr=False)
    upstream: str
    headers: Mapping[str, str] = dataclasses.field(default_factory=dict, repr=False)

    def stand_in(self, local: str) -> dict[str, Any]:
        """Returns the login file the session gets: of the same kind, so that Codex behaves the
        same, but holding only the proxy's `local` key and naming no account."""
        if self.upstream == API:
            return {"auth_mode": "apikey", "OPENAI_API_KEY": local}
        tokens = {
            "id_token": f"{_part({'alg': 'none'})}.{_part({})}.{_part({})}",
            "access_token": local,
            "refresh_token": "none",
            "account_id": "oakagent",
        }
        return {
            "auth_mode": "chatgpt",
            "OPENAI_API_KEY": None,
            "tokens": tokens,
            "last_refresh": clock.now(),
        }


def _part(value: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()


def _claims(token: str) -> dict[str, Any]:
    """Returns a JWT's payload without verifying it, or an empty dict for anything else."""
    try:
        payload = token.split(".")[1]
        found = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError, RecursionError):
        return {}
    return found if isinstance(found, dict) else {}


def _left(token: str) -> float:
    """Returns the seconds before `token` expires, without end for one that names no time."""
    expires = _claims(token).get("exp")
    return expires - time.time() if isinstance(expires, int | float) else math.inf


def _held(auth: Path) -> dict[str, Any]:
    """Returns the login in `auth`, which holds an API key or a ChatGPT account's tokens."""
    try:
        held = json.loads(disk.contents(auth, AUTH_LIMIT) or b"")
    except (OSError, ValueError, RecursionError):
        held = None
    if isinstance(held, dict):
        tokens = held.get("tokens")
        named = isinstance(tokens, dict) and all(
            _text(tokens.get(name)) for name in ("access_token", "account_id")
        )
        if named or _keyed(held):
            return held
    raise errors.ConfigError(f"no Codex login at {auth}: sign in with `codex login`")


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _keyed(held: dict[str, Any]) -> bool:
    """Returns whether a login is an API key, by Codex's own rule."""
    return _text(held.get("OPENAI_API_KEY")) and held.get("auth_mode") != "chatgpt"


def _expiring(held: dict[str, Any]) -> bool:
    return not _keyed(held) and _left(held["tokens"]["access_token"]) < RENEW_SECONDS


def _exchanged(tokens: dict[str, Any]) -> dict[str, str]:
    """Returns the tokens the provider gives for the refresh token in `tokens`."""
    asked = {
        "client_id": _claims(tokens["access_token"]).get("client_id"),
        "grant_type": "refresh_token",
        "refresh_token": tokens.get("refresh_token"),
    }
    target = urlsplit(TOKENS)
    connection = keyproxy.connect(target, RENEW_TIMEOUT, egress.upstream())
    try:
        sent = {"Content-Type": "application/json"}
        connection.request("POST", target.path, json.dumps(asked).encode(), sent)
        response = connection.getresponse()
        given = json.loads(response.read(AUTH_LIMIT)) if response.status == 200 else None
    except (OSError, HTTPException, ValueError, RecursionError) as error:
        raise errors.ProviderError(type(error).__name__) from error
    finally:
        connection.close()
    if not isinstance(given, dict) or not _text(given.get("access_token")):
        raise errors.ProviderError(f"status {response.status}")
    names = ("id_token", "access_token", "refresh_token")
    return {name: given[name] for name in names if _text(given.get(name))}


def _renewed(auth: Path) -> dict[str, Any]:
    """Returns the login in `auth`, renewed there unless another process just did. A refresh token
    works once, so the lock is held from reading it to writing the next. A login the owner puts
    there meanwhile is kept."""
    with disk.lock(auth.with_name(f"{auth.name}.lock"), RENEW_TIMEOUT):
        held = _held(auth)
        if _expiring(held):
            tokens = held["tokens"] | _exchanged(held["tokens"])
            if _held(auth) == held:
                renewed = held | {"tokens": tokens, "last_refresh": clock.now()}
                disk.write(auth, renewed, secret=True)
        return _held(auth)


def login(auth: Path) -> Login:
    """Returns the login in `auth`. A ChatGPT token about to expire is renewed first, and is still
    used if that fails before it has expired."""
    auth = auth.expanduser().resolve()
    held = _held(auth)
    if _expiring(held):
        try:
            held = _renewed(auth)
        except (errors.Error, OSError) as error:
            if _left(held["tokens"]["access_token"]) <= 0:
                raise errors.ProviderError(
                    f"the Codex login expired and was not renewed ({error}): "
                    "if this lasts, sign in again with `codex login`"
                ) from error
            log.info(f"the Codex login was not renewed ({error}); it still works")
    if _keyed(held):
        return Login(held["OPENAI_API_KEY"], API)
    tokens = held["tokens"]
    return Login(tokens["access_token"], ACCOUNT, {"ChatGPT-Account-ID": tokens["account_id"]})


class Codex:
    name = "codex"

    def __init__(self, settings: config.Crosscheck, *, reasoning: str, binary: str = "codex"):
        self.settings, self.binary, self.reasoning = settings, binary, reasoning

    def login(self) -> Login:
        return login(Path(self.settings.codex_auth_file))

    def invoke(self, work: Path, prompt: str, session: agents.Session) -> agents.Invocation:
        """Checks the read-only `work` in one turn and returns Codex's last message as the reply.
        `temperature` goes unused, since Codex takes none, and the configuration refuses one for a
        Codex model."""
        if session.turn is not agents.Turn.NEW:
            raise errors.ConfigError("a Codex check runs a single turn")
        login = self.login()
        env = session.env
        binary = agents.executable(self.binary, env.get("PATH"))
        process.run(
            ["git", f"--git-dir={work / '.git'}", "init", "-q", str(work)],
            env=process.git_env(),
            deadline=session.deadline,
        )
        companion = binary.with_name(COMPANION)
        tools = [companion] if companion.is_file() else []
        python, script = Path(sys.executable).resolve(), Path(reader.__file__).resolve()
        files = ["-I", "-S", str(script), str(work)]
        answer = work.parent / "last-message.json"
        answer.unlink(missing_ok=True)
        with (
            keyproxy.serve(
                login.key,
                login.upstream,
                session.timeout,
                headers=login.headers,
                catalog=True,
                requests=session.requests,
                models={session.model}.__contains__ if session.model else None,
                audit=egress.audit(work.parent),
            ) as (base_url, local_key),
            tempfile.TemporaryDirectory(prefix="codex-", dir=session.scratch) as temporary,
        ):
            private = Path(temporary) / "home"
            private.mkdir(mode=0o700)
            disk.write(private / "auth.json", login.stand_in(local_key))
            provider = (
                f'{{name="{PROVIDER}",base_url="{base_url}",wire_api="responses",'
                "requires_openai_auth=true,supports_websockets=false}"
            )
            # The VM is the only sandbox: Codex's own would confine it a second time.
            argv = [
                str(binary),
                "exec",
                "--skip-git-repo-check",
                "--sandbox",
                "danger-full-access",
                "--ephemeral",
                "--ignore-user-config",
                "--ignore-rules",
                *("-c", f"model_providers.{PROVIDER}={provider}"),
                *("-c", f'model_provider="{PROVIDER}"'),
                *("-c", f'chatgpt_base_url="{base_url}"'),
                *("-c", "analytics.enabled=false"),
                *("-c", 'approval_policy="never"'),
                *("-c", 'cli_auth_credentials_store="file"'),
                *("-c", "project_doc_max_bytes=0"),
                *("-c", 'web_search="disabled"'),
                *("-c", "shell_environment_policy.inherit=core"),
                *(
                    "-c",
                    'shell_environment_policy.include_only=["PATH","HOME","LANG","TMPDIR"]',
                ),
                *("-c", f'model_reasoning_effort="{self.reasoning}"'),
                *(f"--disable={name}" for name in SHELLS),
                *(a for name in OFF for a in ("-c", f"features.{name}=false")),
                *("-c", f"mcp_servers.files.command={json.dumps(str(python))}"),
                *("-c", f"mcp_servers.files.args={json.dumps(files)}"),
            ]
            if session.model:
                argv += ["--model", session.model]
            contract = session.contract
            text = f"{contract}\n\n{prompt}" if contract else prompt
            # Relative to `work`: Codex refuses a path through a link, as `/home` is in the VM.
            argv += ["--output-last-message", f"../{answer.name}", text]
            session.run(
                argv,
                cwd=work,
                root=work.parent,
                readonly=[binary, *tools, Path(sys.base_prefix).resolve(), script, work],
                proxies=[env.get("HTTPS_PROXY", ""), base_url],
                env={**env, "CODEX_HOME": str(private)},
            )
        reply = disk.peek(answer, disk.EVIDENCE_LIMIT)
        if reply is None:
            raise errors.Error(f"{binary.name} wrote no last message")
        return agents.Invocation(session.log, reply, None)

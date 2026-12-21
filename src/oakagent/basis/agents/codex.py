"""Codex as a crosscheck, on a private copy of its login and none of its owner's configuration.

Unlike Claude, Codex holds its login inside the sandbox, because its token is not proxied. The
login is guarded by the model's tools instead: Codex runs with its shells refused and its other
reaching features off, and it reads its inputs only through `reader`, which serves `work` alone.
So text in a pull request cannot make the model read the login. The guard assumes the Codex
binary itself is trusted and honors `SHELLS` and `OFF`. A feature this list does not name stays on.
"""

import base64
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from oakagent.basis import agents, config, disk, errors, log, process
from oakagent.basis.agents import reader

COMPANION = "codex-code-mode-host"
# Codex reads the system's roots from the keychain, which the sandbox hides, so it is given the
# bundle file instead.
CERTIFICATES = Path("/etc/ssl/cert.pem")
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


AUTH_LIMIT = 2**20
CLAIMS = "https://api.openai.com/auth"


def _claims(token: Any) -> dict[str, Any]:
    """Returns a JWT's payload without verifying it, or an empty dict for anything else."""
    try:
        payload = token.split(".")[1]
        found = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (AttributeError, IndexError, ValueError, RecursionError):
        return {}
    return found if isinstance(found, dict) else {}


def identity(login: dict[str, Any]) -> dict[str, Any]:
    """Returns the account names a login carries: its account id and the subject, email and
    ChatGPT ids in its tokens' claims."""
    tokens = login.get("tokens")
    tokens = tokens if isinstance(tokens, dict) else {}
    found = {"account_id": tokens.get("account_id")}
    for name in ("id_token", "access_token"):
        claims = _claims(tokens.get(name))
        nested = claims.get(CLAIMS)
        nested = nested if isinstance(nested, dict) else {}
        found |= {f"{name}.{key}": claims.get(key) for key in ("sub", "email")}
        found |= {
            f"{name}.{key}": nested.get(key)
            for key in ("chatgpt_account_id", "chatgpt_user_id", "user_id")
        }
    return {key: value for key, value in found.items() if value is not None}


def same_account(original: Any, refreshed: Any) -> bool:
    """Returns whether `refreshed` is `original` with only its tokens renewed.

    Every account name the original carries must be kept, with the same sign-in mode and API key.
    An original that carries no account name never matches.
    """
    if not isinstance(original, dict) or not isinstance(refreshed, dict):
        return False
    names = identity(original)
    return (
        bool(names)
        and identity(refreshed) == names
        and all(refreshed.get(key) == original.get(key) for key in ("auth_mode", "OPENAI_API_KEY"))
    )


def renew(auth: Path, original: bytes, copy: Path) -> None:
    """Writes back to `auth` a token the run refreshed for the same account.

    Nothing is written when another login replaced the original meanwhile. The copy is the
    session's to write, so a link there is never followed.
    """
    refreshed = disk.contents(copy, AUTH_LIMIT)
    if refreshed is None or refreshed == original:
        return
    if not auth.is_file() or auth.read_bytes() != original:
        return
    try:
        kept = same_account(json.loads(original), json.loads(refreshed))
    except (ValueError, RecursionError):
        kept = False
    if not kept:
        # Raising here, in the caller's finally, would hide why the check itself failed.
        log.info("Codex wrote a login that is not a refresh of the original; the original is kept")
        return
    if auth.is_file() and auth.read_bytes() == original:
        disk.replace(auth, refreshed, secret=True)


class Codex:
    name = "codex"

    def __init__(self, settings: config.Crosscheck, *, reasoning: str, binary: str = "codex"):
        self.settings, self.binary, self.reasoning = settings, binary, reasoning

    def invoke(self, work: Path, prompt: str, session: agents.Session) -> agents.Invocation:
        """Checks the read-only `work` in one turn and returns Codex's last message as the reply.

        A token Codex refreshed is written back to the owner's login by `renew`, even when the
        check fails. `temperature` and `requests` go unused: Codex takes no temperature, and it
        reaches its provider with its own login, outside the key proxy that counts requests. The
        configuration refuses a temperature for a Codex model.
        """
        if session.turn is not agents.Turn.NEW:
            raise errors.ConfigError("a Codex check runs a single turn")
        env = session.env
        binary = agents.executable(self.binary, env.get("PATH"))
        auth = Path(self.settings.codex_auth_file).expanduser()
        with tempfile.TemporaryDirectory(prefix="codex-", dir=session.scratch) as temporary:
            private = Path(temporary) / "home"
            private.mkdir(mode=0o700)
            original = None
            if auth.is_file():
                auth = auth.resolve()
                original = auth.read_bytes()
                copy = private / "auth.json"
                copy.touch(mode=0o600)
                copy.write_bytes(original)
            try:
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
                argv += ["--output-last-message", str(answer), text]
                roots = {"SSL_CERT_FILE": str(CERTIFICATES)} if CERTIFICATES.is_file() else {}
                session.run(
                    argv,
                    cwd=work,
                    root=work.parent,
                    readonly=[binary, *tools, Path(sys.base_prefix).resolve(), script, work],
                    proxies=[env.get("HTTPS_PROXY", "")],
                    env={**roots, **env, "CODEX_HOME": str(private)},
                    keep=[private / "auth.json"],
                )
                reply = disk.peek(answer, disk.EVIDENCE_LIMIT)
                if reply is None:
                    raise errors.Error(f"{binary.name} wrote no last message")
            finally:
                if original is not None:
                    renew(auth, original, private / "auth.json")
        return agents.Invocation(session.log, reply, None)

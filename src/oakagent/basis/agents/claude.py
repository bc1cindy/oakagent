"""Claude Code as the crosscheck fallback.

The session gets an empty configuration and only the `Read`, `Grep` and `Glob` tools: no shell and
no web. Its token stays with a key proxy outside the sandbox, so the session holds only a local
key that works while the proxy runs. A session that misbehaves can still spend the token on
models `admits` allows, up to the request cap, and can read every path the sandbox mounts.
"""

import json
import tempfile
from collections.abc import Callable
from pathlib import Path

from oakagent.basis import agents, config, disk, egress, errors, keyproxy

TOOLS = "Read,Grep,Glob"


def admits(model: str) -> Callable[[str], bool]:
    """Returns a predicate for the model names Claude Code may send.

    It admits the model named and every model of the family an alias names, such as `opus` or
    `sonnet[1m]`, because Claude Code resolves aliases itself.
    """
    family = f"claude-{model.partition('[')[0]}-"
    return lambda name: name == model or name.startswith(family)


def reply(log: Path) -> str:
    """Returns the final message of `claude -p --output-format json`, cut from its first brace to
    its last."""
    text = disk.peek(log) or ""
    lines = [line for line in text.splitlines() if line.strip()]
    lines = [line for line in lines if line.strip().startswith("{")]
    if not lines:
        raise errors.Error("Claude returned no JSON")
    try:
        outer = json.loads(lines[-1])
    except (ValueError, RecursionError) as error:
        raise errors.ContractError(f"Claude returned invalid JSON: {error}") from error
    if outer.get("is_error"):
        raise errors.ProviderError(f"Claude failed: {str(outer.get('result'))[:200]}")
    text = str(outer.get("result", "")).strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    return text[text.find("{") : text.rfind("}") + 1]


class Claude:
    name = "claude"

    def __init__(self, settings: config.Crosscheck, *, binary: str = "claude"):
        self.settings, self.binary = settings, binary

    def token(self) -> str:
        if not self.settings.claude_token_file:
            raise errors.ConfigError(
                "no Claude token: run `claude setup-token`, save it to a file and set "
                "crosscheck.claude_token_file"
            )
        path = Path(self.settings.claude_token_file).expanduser()
        token = path.read_text().strip() if path.is_file() else ""
        if not token:
            raise errors.ConfigError(
                f"no Claude token: run `claude setup-token` and save it to {path}"
            )
        return token

    def invoke(self, work: Path, prompt: str, session: agents.Session) -> agents.Invocation:
        """Checks the read-only `work` in one turn, with no memory, hook or MCP server from the
        user's own configuration."""
        if session.turn is not agents.Turn.NEW:
            raise errors.ConfigError("a Claude check runs a single turn")
        token = self.token()
        env = session.env
        binary = agents.executable(self.binary, env.get("PATH"))
        upstream = f"https://{self.settings.claude_hosts[0]}/v1"
        with (
            keyproxy.serve(
                token,
                upstream,
                session.timeout,
                requests=session.requests,
                models=admits(session.model),
                audit=egress.audit(work.parent),
            ) as (base_url, local_key),
            tempfile.TemporaryDirectory(prefix="claude-", dir=session.scratch) as temporary,
        ):
            private = Path(temporary)
            for name in ("home", "config", "tmp"):
                (private / name).mkdir(mode=0o700)
            environment = {
                **env,
                "HOME": str(private / "home"),
                "CLAUDE_CONFIG_DIR": str(private / "config"),
                "TMPDIR": str(private / "tmp"),
                # Claude Code otherwise uses /tmp/claude-<uid>, which is outside the sandbox.
                "CLAUDE_CODE_TMPDIR": str(private / "tmp"),
                "ANTHROPIC_BASE_URL": base_url.removesuffix("/v1"),
                "ANTHROPIC_AUTH_TOKEN": local_key,
                "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "DISABLE_AUTOUPDATER": "1",
            }
            contract = session.contract
            text = f"{contract}\n\n{prompt}" if contract else prompt
            argv = [
                str(binary),
                "-p",
                *("--setting-sources", ""),
                "--strict-mcp-config",
                "--no-session-persistence",
                *("--tools", TOOLS),
                *("--allowedTools", TOOLS.replace(",", " ")),
                *("--output-format", "json"),
                *("--model", session.model),
                text,
            ]
            session.run(
                argv,
                cwd=work,
                root=work.parent,
                readonly=[binary, work],
                proxies=[env.get("HTTPS_PROXY", ""), base_url],
                env=environment,
            )
        return agents.Invocation(session.log, reply(session.log), None)

"""OpenCode on any OpenAI-compatible provider, whose key only a loopback proxy holds.

The session has a shell and may edit inside the sandbox, so it is trusted with nothing it could
carry out. It receives a local key that opens only the proxy while the proxy runs, and the proxy
relays only the configured model. A session that misbehaves can still spend the provider key on
that model, up to the request cap, while the turn lasts.
"""

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent.basis import agents, config, disk, egress, errors, keyproxy

AGENT = "reviewer"
OUTPUT_LIMIT = 32768
# OpenCode installs its plugin package from the npm registry, each session, into every config
# folder that lacks it. No plugin runs here, so each folder is marked as holding it already.
PLUGIN_LOCK = {"packages": {"": {"dependencies": {"@opencode-ai/plugin": "*"}}}}
# OpenCode adds to a session, as instructions, each file of these names in a folder between a file
# the session reads and its working directory, whatever its configuration says.
INSTRUCTIONS = frozenset({"AGENTS.MD", "CLAUDE.MD", "CONTEXT.MD"})
HELD = ".held"
# The most of the session's database, and of its write-ahead log, that is read back.
DATABASE_LIMIT = 256 * 2**20
# Calls of the progress handler a query of the session's database may make, one each 10 000
# steps of SQLite.
QUERY_STEPS = 100_000


def _model(name: str, window: int, temperature: bool) -> dict[str, Any]:
    return {
        "name": name,
        "temperature": temperature,
        "modalities": {"input": ["text", "image"], "output": ["text"]},
        "limit": {"context": window, "output": OUTPUT_LIMIT},
    }


def keep_truncated_reply(data: Path, target: Path) -> None:
    """Writes the last assistant reply from the session database to `target`.

    The log records a reply only once it ends, so a reply cut at the output limit survives only in
    the database. Nothing else is copied out, because the database also holds credentials.
    """
    with tempfile.TemporaryDirectory(prefix="oakagent-opencode-") as copied:
        # The session wrote the database, so the database and its write-ahead log are copied
        # without following a link.
        for name in ("opencode.db", "opencode.db-wal"):
            source = disk.under(data.parent, f"{data.name}/opencode/{name}")
            if source is None:
                if name == "opencode.db":
                    return
                continue
            with source, open(Path(copied) / name, "wb") as copy:
                if os.fstat(source.fileno()).st_size > DATABASE_LIMIT:
                    disk.write(target, {"error": f"{name} is over {DATABASE_LIMIT} bytes"})
                    return
                shutil.copyfileobj(source, copy)
        # The copy is read only, with no trust in its schema, since the session wrote it.
        address = (Path(copied) / "opencode.db").as_uri() + "?mode=ro"
        connection = sqlite3.connect(address, uri=True)
        connection.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        connection.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False)
        # The session may have made a table a view that never ends: a query stops after this
        # much work, far more than reading every row of a database of the size allowed.
        steps = [0]

        def spent() -> int:
            steps[0] += 1
            return steps[0] > QUERY_STEPS

        connection.set_progress_handler(spent, 10_000)
        try:
            rows = connection.execute("SELECT id, data FROM message ORDER BY time_created DESC")
            replies = [(key, json.loads(value)) for key, value in rows]
            replies = [(key, m) for key, m in replies if m.get("role") == "assistant"]
            if not replies:
                return
            key, message = replies[0]
            query = "SELECT data FROM part WHERE message_id = ? ORDER BY time_created"
            parts = [json.loads(row[0]) for row in connection.execute(query, (key,))]
            disk.write(target, {"message": message, "parts": parts})
        except (sqlite3.Error, ValueError, RecursionError) as error:
            disk.write(target, {"error": str(error)})
        finally:
            connection.close()


def hold_instructions(work: Path, keep: Sequence[str]) -> list[str]:
    """Renames, with `HELD` added, each file under `work` that OpenCode would read as instructions,
    and returns their paths from `work`. The folders `keep` names hold trusted instructions and are
    left as they are. The names are matched in any case, as a case-insensitive file system finds
    them."""
    held = []
    for current, folders, files in os.walk(work):
        here = Path(current)
        if here == work:
            folders[:] = [f for f in folders if f not in keep]
        for name in files:
            if name.upper() in INSTRUCTIONS and not (here / name).is_symlink():
                # A file the tree already holds under that name is not written over.
                target = here / f"{name}{HELD}"
                while target.exists() or target.is_symlink():
                    target = target.with_name(target.name + HELD)
                (here / name).rename(target)
                held.append(str((here / name).relative_to(work)))
    return sorted(held)


def linked(root: Path, path: Path) -> bool:
    """Returns whether `path` or a folder between `root` and `path` is a link, which a write there
    would follow."""
    if not path.is_relative_to(root):
        return False
    return any(
        p.is_symlink() for p in [path, *path.parents] if p.is_relative_to(root) and p != root
    )


class OpenCode:
    name = "opencode"

    def __init__(self, settings: config.Agents):
        self.settings = settings

    def binary(self) -> Path:
        found = shutil.which(self.settings.binary)
        if not found:
            raise errors.ConfigError(
                f"OpenCode not found as {self.settings.binary!r}; install it or set agents.binary"
            )
        return Path(found).resolve()

    def key(self) -> str:
        return self.settings.provider.key()

    def settings_file(
        self, base_url: str, local_key: str, *, model: str, temperature: float | None, contract: str
    ) -> dict[str, Any]:
        provider = self.settings.provider
        window = self.settings.window(model)
        # The model id is the provider's own, and an id written as provider/model is accepted too.
        model = model.removeprefix(f"{provider.id}/")
        reviewer: dict[str, Any] = {
            "mode": "primary",
            "prompt": contract,
            "permission": {"edit": "allow", "bash": "allow", "external_directory": "deny"},
        }
        if temperature is not None:
            reviewer["temperature"] = temperature
        return {
            "$schema": "https://opencode.ai/config.json",
            "model": f"{provider.id}/{model}",
            # OpenCode would otherwise send titles to a small model of its choosing, which the proxy
            # refuses.
            "small_model": f"{provider.id}/{model}",
            "provider": {
                provider.id: {
                    "npm": provider.npm,
                    "name": provider.id,
                    "options": {**provider.options, "baseURL": base_url, "apiKey": local_key},
                    "models": {model: _model(model, window, temperature is not None)},
                }
            },
            "agent": {AGENT: reviewer},
            "permission": {"external_directory": "deny"},
            # Snapshots keep each changed file whole per step, so an unpacked build outgrows memory.
            "snapshot": False,
            # A language server or a formatter runs the code under review: rust-analyzer runs
            # build scripts and proc macros, and a formatter may fetch and run a package. Some
            # OpenCode versions start them unless told not to.
            "lsp": False,
            "formatter": False,
        }

    def environment(self, env: Mapping[str, str], settings: Path, scratch: Path) -> dict[str, str]:
        """Returns `env` with the variables that point OpenCode at the generated `settings` and
        turn off what it would otherwise load or fetch: plugins, Claude Code's files, language
        servers, updates and the model list."""
        return {
            **env,
            "OPENCODE_CONFIG": str(settings),
            "OPENCODE_CONFIG_DIR": str(scratch),
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
            "OPENCODE_DISABLE_CLAUDE_CODE": "true",
            "OPENCODE_DISABLE_LSP_DOWNLOAD": "true",
            "OPENCODE_DISABLE_AUTOUPDATE": "true",
            "OPENCODE_AUTO_SHARE": "false",
            # Every model is in the generated settings, so OpenCode needs no fetched list.
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
        }

    def invoke(self, work: Path, prompt: str, session: agents.Session) -> agents.Invocation:
        key = self.key()
        binary = self.binary()
        relayed = [time.monotonic()]
        capped = threading.Event()
        upstream = self.settings.provider.base_url
        model, scratch, env = session.model, session.scratch, session.env

        def beat() -> None:
            relayed[0] = time.monotonic()

        def failure(code: int) -> BaseException | None:
            if capped.is_set():
                return None
            if failures := agents.summary(session.log).errors:
                return agents.endpoint_failed(failures)
            if code < 0 or code > 128:
                # The session was shed for memory or killed by the kernel, so a fresh session can
                # finish.
                return errors.Stalled(f"{binary.name} was killed ({code})")
            return errors.Error(f"{binary.name} exited {code}")

        audit = egress.audit(work)
        with keyproxy.serve(
            key,
            upstream,
            self.settings.timeout_secs,
            requests=session.requests,
            models={model.removeprefix(f"{self.settings.provider.id}/")}.__contains__,
            beat=beat,
            capped=capped.set,
            audit=audit,
        ) as served:
            base_url, local_key = served
            settings = scratch / "opencode.json"
            generated = self.settings_file(
                base_url,
                local_key,
                model=model,
                temperature=session.temperature,
                contract=session.contract,
            )
            disk.write(settings, generated)
            settings.chmod(0o600)
            configs = [scratch]
            if "XDG_CONFIG_HOME" in env:
                configs.append(Path(env["XDG_CONFIG_HOME"]) / "opencode")
            for folder in configs:
                if linked(scratch, folder):
                    raise errors.Error(f"a session replaced {folder} with a link")
                (folder / "node_modules").mkdir(parents=True, exist_ok=True)
                disk.write(folder / "package-lock.json", PLUGIN_LOCK)
            environment = self.environment(env, settings, scratch)
            argv = [str(binary), "run", "--format", "json", "--agent", AGENT]
            if session.turn is agents.Turn.CONTINUE:
                argv.append("--continue")
            # A slow reply is silent in the log until it ends, so liveness comes from the proxy,
            # which sees each piece arrive.
            session.run(
                [*argv, prompt],
                cwd=work,
                root=work,
                readonly=[agents.installation(binary)],
                proxies=[base_url, environment.get("HTTPS_PROXY", "")],
                env=environment,
                alive=lambda: relayed[0],
                owns=(work, scratch),
                failure=failure,
                # `keep_truncated_reply` reads the session's database.
                keep=[scratch / "data" / "opencode"],
            )
        return agents.Invocation(
            session.log,
            None,
            agents.usage(session.log, work, self.settings.window(model)).output_tokens,
            capped.is_set(),
        )

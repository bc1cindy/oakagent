"""A user service that runs one tick per interval: a systemd unit and timer.

oakagent reads its model key and GitHub token from the home's `env` file (`basis.envfile`), which
systemd also loads, and only without one there from the files the home holds
(`github-token` and `agents.provider.api_key_file`). The `env` file is written once, in plain
text, with mode 0600, or 0640 under a default ACL so the accounts it names can read it too. An
existing `env` file is never overwritten.

The home keeps the digest of each file an install wrote, in `WRITTEN`, so a later install replaces
its own files and refuses to replace one that was changed, or that another home's install wrote.
"""

import hashlib
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from oakagent import config
from oakagent.basis import disk, errors, identity

NAME = "oakagent"
WRITTEN = "state/service.json"
PLAIN = re.compile(r"[A-Za-z0-9_.:/+=@-]+")
Run = Callable[[Sequence[str]], int]


def _run(command: Sequence[str]) -> int:
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode:
        print(done.stderr, end="", file=sys.stderr)
    return done.returncode


def _quoted(value: str) -> str:
    """Returns `value` as one quoted word of a unit file, with the specifiers systemd would expand
    escaped."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def _unquoted(path: Path) -> str:
    """Returns `path` for a unit setting that systemd takes whole and does not unquote, such as
    `EnvironmentFile`."""
    return str(path).replace("%", "%%")


def systemd(home: Path, interval: int, path: str) -> dict[str, str]:
    """Returns the unit and timer, by file name, that run one tick every `interval` seconds.
    Past `MemoryMax` the kernel kills one process and the tick goes on."""
    command = " ".join(_quoted(word) for word in (sys.executable, "-m", "oakagent", "tick"))
    unit = f"""\
[Unit]
Description=oakagent pull request reviewer, one tick

[Service]
Type=oneshot
Environment={_quoted(f"OAKAGENT_HOME={home}")}
Environment={_quoted(f"PATH={path}")}
EnvironmentFile=-{_unquoted(home / "env")}
ExecStart={command}
StandardOutput=append:{_unquoted(home / "daemon.log")}
StandardError=append:{_unquoted(home / "daemon.log")}
TimeoutStopSec=30
NoNewPrivileges=yes
MemoryMax=80%
OOMPolicy=continue
"""
    timer = f"""\
[Unit]
Description=oakagent pull request reviewer, every {interval} seconds

[Timer]
OnActiveSec=10s
OnUnitInactiveSec={interval}s

[Install]
WantedBy=timers.target
"""
    return {f"{NAME}.service": unit, f"{NAME}.timer": timer}


def _secrets(env: Mapping[str, str], key_env: str) -> str:
    """Returns the lines of the home's `env` file: the model key and the GitHub token this shell
    holds.

    A value that needs quoting is left out with a message, so the user writes it by hand.
    """
    lines = ""
    for name in (key_env, identity.TOKEN_ENV):
        value = env.get(name, "").strip()
        if not value:
            continue
        # Only a value that systemd and `basis.envfile` read the same way unquoted is written.
        if not PLAIN.fullmatch(value):
            print(f"{name} not written to the env file: put it there yourself, quoted")
            continue
        lines += f"{name}={value}\n"
    return lines


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _foreign(path: Path, text: str, written: Mapping[str, str]) -> bool:
    """Returns whether `path` holds neither `text` nor what this home's last install wrote."""
    if path.is_symlink():
        return True
    held = path.read_text() if path.exists() else text
    return held != text and written.get(str(path)) != _digest(held)


def _write(path: Path, text: str) -> None:
    """Replaces the file itself, never the target of a link in its place."""
    disk.replace(path, text.encode(), mode=0o644)


def _plan(
    home: Path,
    interval: int,
    path: str,
    *,
    folder: Path | None,
    env: Mapping[str, str],
) -> tuple[Path, dict[str, str], list[list[str]]]:
    """Returns the folder for the service's files, their text, and the commands that enable it."""
    user = Path(env.get("HOME", "~")).expanduser()
    target = folder or Path(env.get("XDG_CONFIG_HOME") or user / ".config") / "systemd/user"
    commands = [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", f"{NAME}.timer"],
    ]
    return target, systemd(home, interval, path), commands


def _show(
    target: Path, files: Mapping[str, str], secrets: Path, lines: str, commands: list[list[str]]
) -> None:
    """Prints the files an install would write and the commands it would run."""
    for name, text in files.items():
        print(f"would write {target / name}:\n{text}")
    if lines:
        names = ", ".join(line.split("=", 1)[0] for line in lines.splitlines())
        mode = disk.private(secrets.parent, secret=True)
        print(f"would write {secrets} (mode {mode:04o}) with {names}")
    for command in commands:
        print(f"would run: {' '.join(command)}")


def _keep_secrets(secrets: Path, lines: str) -> None:
    """Creates the secrets file with the mode of a secret in its folder. A file that appeared
    meanwhile is kept as it is."""
    mode = disk.private(secrets.parent, secret=True)
    try:
        fd = os.open(secrets, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    except FileExistsError:
        print(f"kept: {secrets}, which appeared meanwhile")
    else:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as stream:
            stream.write(lines)
        print(f"written: {secrets} (mode {mode:04o})")


def installed(
    home: Path,
    *,
    folder: Path | None = None,
    env: Mapping[str, str] = os.environ,
) -> bool | None:
    """Returns whether the service files `install` writes are in place and one of them runs
    `home`: False when none is there, and None when only some are or they run another home."""
    target, files, _ = _plan(home, 0, "", folder=folder, env=env)
    paths = [target / name for name in files]
    there = [path.is_file() for path in paths]
    if not all(there):
        return None if any(there) else False
    # The home as a whole path: `/srv/oak` is not the home of a unit that runs `/srv/oak2`.
    named = re.compile(rf"(?<![\w./-]){re.escape(str(home))}(?![\w.-])")
    return True if any(named.search(path.read_text()) for path in paths) else None


def install(
    home: Path,
    *,
    dry_run: bool = False,
    force: bool = False,
    folder: Path | None = None,
    env: Mapping[str, str] = os.environ,
    run: Run = _run,
) -> list[Path]:
    """Writes the service's files, enables the service and returns the files' paths.

    With `dry_run`, it prints the writes and commands instead. A file in their place that this
    home's last install did not write, or that was changed since, is replaced only with `force`.
    """
    settings = config.load(home / "config.json")
    interval = settings.tick.interval_secs
    path = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    target, files, commands = _plan(home, interval, path, folder=folder, env=env)
    written = disk.read(home / WRITTEN, {})
    other = [target / n for n, text in files.items() if _foreign(target / n, text, written)]
    if other and not force:
        named = ", ".join(map(str, other))
        refused = f"{named} was not written by this home or was changed; --force replaces it"
        if dry_run:
            print(f"would stop: {refused}")
            return []
        raise errors.ConfigError(refused)
    agents = settings.agents
    if not shutil.which(agents.binary, path=path):
        print(f"warning: OpenCode ({agents.binary}) is not on this PATH, so every review will fail")
    secrets = home / "env"
    provider = agents.provider
    lines = "" if secrets.exists() else _secrets(env, provider.api_key_env)
    keyless = not provider.api_key_file and not env.get(provider.api_key_env, "").strip()
    if not secrets.exists() and keyless:
        print(f"warning: {provider.api_key_env} is not set, so the service has no model key")
    if dry_run:
        _show(target, files, secrets, lines, commands)
        return [target / name for name in files]
    target.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        _write(target / name, text)
        print(f"written: {target / name}")
    disk.write(home / WRITTEN, {str(target / name): _digest(text) for name, text in files.items()})
    if lines:
        _keep_secrets(secrets, lines)
    for command in commands:
        if run(command):
            raise errors.ConfigError(f"{' '.join(command)} failed")
    print(f"enabled: one tick every {interval} seconds")
    print(f"Its log: {home / 'daemon.log'}")
    print("To keep it running while you are logged out: loginctl enable-linger")
    return [target / name for name in files]

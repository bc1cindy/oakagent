"""Sets up the VMs that sessions run in: Capsem, the box router and their systemd services.

Capsem's own package installs a desktop application and a service with open network rules, so only
its programs are taken from it, into the Capsem home. The package and the manifest that names the
VM's kernel and root by digest are pinned here by SHA-256.

Root is needed for the box router, which listens on port 80, and for the two units. One script does
all of it, and `--print-root` shows it. The Capsem service runs as the user oakagent runs as; the
unit adds the `kvm` group, so the user needs no group of its own.
"""

import ctypes
import dataclasses
import hashlib
import os
import platform
import pwd
import secrets
import socket
import string
import subprocess
import tempfile
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from oakagent.basis import disk, errors, process
from oakagent.basis.sandbox import Proxied, boxrouter, capsem
from oakagent.runtimes import configured, daemon
from oakagent.setup import service

VERSION = "0.7.2"
RELEASE = f"https://github.com/google/capsem/releases/download/v{VERSION}"
PACKAGE = "1a6b718b2027dd8234ea04da330c4bd9a7fe4a474bd0d3d86e0e82879b727d03"
MANIFEST = "bbed14b0c57f59785398066cd65d9407689c936253423df81b688190c1c4a0ac"
IMAGE = "ghcr.io/bc1cindy/oakagent/agent:2026-12-24"
TEMPLATES = Path(__file__).parent / "capsem"
ROUTER = Path("/usr/local/lib/boxrouter/boxrouter.py")
ROUTER_UNIT = Path("/etc/systemd/system/boxrouter.service")
CAPSEM_UNIT = Path("/etc/systemd/system/capsem-oakagent.service")
# How the first line of each unit starts; the rest of it names the setup the unit is for.
WRITTEN = "# Written by `oakagent vm install` for "
# The memory of the Capsem service itself, beside its VMs.
SERVICE_MB = 2048
# The Landlock version Capsem's gateway confines itself with, which came with Linux 6.12, and the
# system call that tells it.
LANDLOCK = 6
LANDLOCK_CREATE_RULESET = 444
START_WAIT = 60
TRY_SECS = 120
Run = Callable[[Sequence[str]], int]
Fetch = Callable[[str, Path], None]


def _run(command: Sequence[str]) -> int:
    return subprocess.run(command, check=False).returncode


def _fetch(url: str, target: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "oakagent"})
    with urllib.request.urlopen(request, timeout=60) as answer, target.open("wb") as file:
        while part := answer.read(1 << 20):
            file.write(part)


def landlock() -> int:
    """Returns the kernel's Landlock version, or -1 when it has none."""
    return ctypes.CDLL(None).syscall(LANDLOCK_CREATE_RULESET, None, ctypes.c_size_t(0), 1)


def supported() -> None:
    """Raises `ConfigError` on a machine that cannot run the VMs or that `install` does not know."""
    if os.geteuid() == 0:
        raise errors.ConfigError("run this as the user oakagent runs as, not as root")
    if platform.machine() != "x86_64":
        raise errors.ConfigError(f"the VM image is for x86-64, not {platform.machine()}")
    needed = {
        "/dev/kvm": "KVM: turn on virtualization in the firmware, or nested virtualization in WSL2",
        "/run/systemd/system": "systemd as the init system",
        "/usr/bin/dpkg-deb": "Debian or Ubuntu, whose dpkg-deb unpacks Capsem",
        "/usr/bin/python3": "/usr/bin/python3, which runs the box router",
    }
    for path, what in needed.items():
        if not Path(path).exists():
            raise errors.ConfigError(f"no {path}: this needs {what}")
    if landlock() < LANDLOCK:
        raise errors.ConfigError(
            f"Capsem needs Linux 6.12 or later with Landlock on, not {platform.release()}. On "
            "Ubuntu 24.04, install linux-generic-hwe-24.04 and restart; in WSL2, run wsl --update"
        )


def _pinned(name: str, digest: str, folder: Path, fetch: Fetch) -> Path:
    """Downloads the file `name` of Capsem's release and refuses one with another digest."""
    path = folder / name
    try:
        fetch(f"{RELEASE}/{name}", path)
    except OSError as error:
        raise errors.ConfigError(f"cannot download {name}: {error}") from error
    with path.open("rb") as file:
        found = hashlib.file_digest(file, "sha256").hexdigest()
    if found != digest:
        raise errors.ConfigError(f"{name} has the SHA-256 {found}, not {digest}")
    return path


def unpack(where: Path, *, fetch: Fetch = _fetch, run: Run = _run) -> None:
    """Puts Capsem's programs, and the kernel and root it starts VMs with, in the Capsem home
    `where`, unless this version is there."""
    stamp = where / "bin" / "VERSION"
    if stamp.is_file() and stamp.read_text() == VERSION:
        return
    print(f"downloading Capsem {VERSION}", flush=True)
    where.mkdir(mode=0o700, parents=True, exist_ok=True)
    (where / "bin").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=where, prefix=".install-") as name:
        folder = Path(name)
        package = _pinned(f"Capsem_{VERSION}_amd64.deb", PACKAGE, folder, fetch)
        # The service reads the manifest again where `update` found it.
        manifest = where / "manifest.json"
        _pinned("channel-source-stable.json", MANIFEST, folder, fetch).replace(manifest)
        if run(["/usr/bin/dpkg-deb", "-x", str(package), str(folder / "package")]):
            raise errors.ConfigError(f"cannot unpack {package.name}")
        for program in (folder / "package/usr/bin").iterdir():
            program.replace(where / "bin" / program.name)
        update = ["update", "--assets", "--yes", "--manifest", f"file://{manifest}"]
        if run(["/usr/bin/env", f"CAPSEM_HOME={where}", str(where / "bin/capsem"), *update]):
            raise errors.ConfigError("Capsem could not download the VM's kernel and root")
    stamp.write_text(VERSION)


def _filled(name: str, **values: object) -> str:
    return string.Template((TEMPLATES / name).read_text()).substitute(values)


def configure(where: Path) -> None:
    """Makes the credentials folder of the Capsem home, and writes its network rules, and its
    settings unless it has some: the images it may run are the user's to edit."""
    # Capsem refuses a credentials folder that others can read, and would make it readable. A
    # stricter umask for the whole service would keep the VMs from working.
    (where / "credentials").mkdir(mode=0o700, exist_ok=True)
    disk.replace(where / "rules.toml", (TEMPLATES / "rules.toml").read_bytes(), mode=0o600)
    if not (where / "settings.toml").exists():
        text = _filled("settings.toml", home=where)
        disk.replace(where / "settings.toml", text.encode(), mode=0o600)


def routed(options: capsem.Options) -> bool:
    """Returns whether a box router takes this user's sessions."""
    try:
        with capsem.registered(options.router, {"probe": 9}):
            return True
    except errors.Error:
        return False


def _shared(where: Path, options: capsem.Options) -> bool:
    """Returns whether a router someone else set up takes this user's sessions from the Capsem in
    `where`, as when an administrator added both to its unit."""
    if not ROUTER_UNIT.exists():
        return False
    text = ROUTER_UNIT.read_text()
    known = f"--capsem {where}/bin" in text and not text.startswith(WRITTEN)
    return known and routed(options)


def _changed(files: Mapping[Path, str], unit: Path) -> bool:
    """Returns whether any of `files` differs from what is installed. Raises `ConfigError` for a
    `unit` that was not written for this setup, told by its first line."""
    if not unit.exists():
        return True
    if unit.read_text().partition("\n")[0] != files[unit].partition("\n")[0]:
        raise errors.ConfigError(
            f"{unit} belongs to another setup; docs/capsem.md says how two share a machine"
        )
    return any(not path.exists() or path.read_text() != text for path, text in files.items())


def _listening(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=5).close()
    except OSError:
        return False
    return True


def root_script(where: Path, options: capsem.Options, sessions: int) -> str:
    """Returns the shell script that root runs to install or update the units, or "" when they are
    as they should be."""
    user = pwd.getpwuid(os.getuid())
    if not service.PLAIN.fullmatch(str(where)):
        raise errors.ConfigError(f"systemd needs a home with a plain path, not {where}")
    router = {
        ROUTER: Path(boxrouter.__file__).read_text(),
        ROUTER_UNIT: _filled("boxrouter.service", uid=user.pw_uid, router=ROUTER, home=where),
    }
    memory = sessions * options.ram_gb * 1024 + SERVICE_MB
    vms = {
        CAPSEM_UNIT: _filled(
            CAPSEM_UNIT.name, home=where, user=user.pw_name, memory=memory, version=VERSION
        )
    }
    wanted: dict[Path, str] = {}
    units = []
    if not _shared(where, options):
        if not ROUTER_UNIT.exists() and _listening(boxrouter.PORT):
            raise errors.ConfigError(
                f"another program listens on port {boxrouter.PORT}, which the box router needs"
            )
        if _changed(router, ROUTER_UNIT):
            wanted |= router
        if wanted or not routed(options):
            units.append(ROUTER_UNIT.name)
    if _changed(vms, CAPSEM_UNIT):
        wanted |= vms
    if CAPSEM_UNIT in wanted or not running(options):
        units.append(CAPSEM_UNIT.name)
    if not units:
        return ""
    lines = ["set -eu", "umask 022"]
    for path, text in wanted.items():
        lines += [f"mkdir -p {path.parent}", f"cat > {path} <<'OAKAGENT_END'", text.rstrip("\n")]
        lines += ["OAKAGENT_END"]
    named = " ".join(units)
    lines += ["systemctl daemon-reload", f"systemctl enable {named}", f"systemctl restart {named}"]
    return "\n".join(lines) + "\n"


def running(options: capsem.Options) -> bool:
    """Returns whether the router and the Capsem service answer."""
    try:
        capsem.check(options)
    except errors.ConfigError:
        return False
    return True


def _started(options: capsem.Options) -> None:
    """Waits up to `START_WAIT` for the router and the Capsem service."""
    deadline = time.monotonic() + START_WAIT
    while True:
        try:
            return capsem.check(options)
        except errors.ConfigError as error:
            if time.monotonic() >= deadline:
                raise errors.ConfigError(
                    f"{error}. Their logs: journalctl -u boxrouter -u capsem-oakagent"
                ) from None
        time.sleep(1)


def tried(options: capsem.Options, folder: Path) -> None:
    """Runs one session: a VM, which must reach no public address, reads a file of the host as an
    unprivileged user and sends another back. Its base VM stays for the first review."""
    with tempfile.TemporaryDirectory(dir=folder, prefix=".try-") as name:
        work = Path(name)
        asked, kept = secrets.token_hex(16), work / "kept"
        (work / "asked").write_text(asked)
        script = 'test "$(id -u)" != 0 && mkdir -p kept && cat asked > kept/answer'
        session = capsem.Capsem(options).session(
            ["/bin/sh", "-c", script], work=work, network=Proxied(()), keep=[kept]
        )
        with session as vm:
            done = process.run(vm, cwd=work, env=process.tool_env(), timeout=TRY_SECS)
        answer = kept / "answer"
        if done.code or not answer.is_file() or answer.read_text() != asked:
            said = (done.err or done.out).strip()[-500:] or "it said nothing"
            raise errors.Error(f"the test VM did not answer (exit {done.code}): {said}")


def install(
    home: Path,
    *,
    image: str = "",
    print_root: bool = False,
    fetch: Fetch = _fetch,
    run: Run = _run,
) -> None:
    """Installs Capsem and its services, runs a test VM, and only then names the image and the
    Capsem home in the home's config. A second run updates what changed. With `print_root`, it
    prints root's script and changes nothing."""
    home = home.resolve()
    settings = daemon.load(home)
    supported()
    held = settings.sandbox
    where = Path(held.capsem_home or home / "capsem").expanduser().resolve()
    chosen = image or held.capsem_image or IMAGE
    placed = dataclasses.replace(held, capsem_image=chosen, capsem_home=str(where))
    sessions = settings.review.agent_concurrency
    if print_root:
        print(root_script(where, capsem.options(placed), sessions), end="")
        return
    unpack(where, fetch=fetch, run=run)
    configure(where)
    options = capsem.options(placed)
    if script := root_script(where, options, sessions):
        print("root installs the box router and the Capsem service (--print-root shows the script)")
        if run(["sudo", "/bin/sh", "-c", script]):
            raise errors.ConfigError(
                "root's part did not run. As root, run what `oakagent vm install --print-root` "
                "prints, then run `oakagent vm install` again"
            )
    _started(options)
    print(f"starting a test VM from {chosen}; the first can take a few minutes", flush=True)
    tried(options, where)
    for key, old, new in (
        ("sandbox.capsem_home", held.capsem_home, str(where)),
        ("sandbox.capsem_image", held.capsem_image, chosen),
    ):
        if old != new:
            print(configured.assigned(configured.assign(home, key, new, recipe_ok=False)))
    print("the VM works")

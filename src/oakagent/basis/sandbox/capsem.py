"""A Capsem VM around a session, a new VM for each session.

Capsem (https://github.com/google/capsem) runs each VM under its own kernel, with a container
image as its root. Which hosts a VM may reach is Capsem's configuration, not oak's: the setup oak
documents lets it reach nothing but the box router on the host's loopback (`boxrouter`). Each
session gets a VM of its own, created when it starts and deleted when it ends. A VM whose
session ended without deleting it is deleted by a later session or check (`left_behind`).

Capsem takes far longer to set up a container image than to copy a VM and start the copy, so a
session's VM is a copy of the base, a stopped VM (`Capsem.base`). The base is itself copied from a
session's new VM before the session starts, when the VM has run nothing but the image's own setup,
so nothing of a session ever reaches another through it. A base is made again after `BASE_AGE`,
which is how long a new image under the same tag may go unused, and a session that cannot copy it
creates its VM from the image.

A volume carries what a session wrote under its writable paths to the next session of the
same work folder, so a test finds the dependencies an earlier step installed. The volume is an
archive under the work folder's temporary folder, so it lives as long as that folder, and holds
at most `sandbox.vm_disk_mb`. Once the command has ended or
timed out, outside its time, the host runs the guest's volume step in the VM (`save_volume`),
which sends the volume; the host keeps it only when it came whole and never reads what it
holds, and otherwise the earlier one stays. The next session's guest unpacks it as the
command's user, so it writes nothing the command could not; a volume it cannot unpack
whole, for whatever reason, is dropped, and the session after starts without one. Files the
command deleted from what the host sent are sent again by the next session.

Each session:

- holds its work folder, so a second session of the same folder fails with `errors.Busy`;
- registers its control service and its proxies' ports with the router, under a fresh token.
  The router sends the control service a preface, a secret it got only over its control socket,
  on each connection, and the control service serves only connections that begin with it. The
  token is on the command lines of `launch` and `capsem exec`, which other users can read, so it
  is not a secret: it names the session to the router. The router cannot tell one VM of oak's
  Capsem from another, so the guest proves at `/hello` that it runs in this session's VM: it
  sends a nonce it wrote where only root in its VM reads, and the host reads it back with
  `capsem exec` before it gives the spec;
- yields `launch`, which notes the environment and folder the caller gives it and then runs
  `capsem exec` with the guest end (`capsem_guest`) and the token. `capsem exec` shows the
  command's output as it comes and exits with its status;
- sends into the VM the work folder and the readonly and writable paths, but no hidden path,
  refusing a readonly one inside a hidden folder that the caller did not open (`exposed`),
  and nothing under `sandbox.capsem_provided`, the paths the image holds. Readonly paths reach
  the VM owned by root, readable by the session's group only, so the command can read and not
  change them; no file keeps a setuid or setgid bit;
- on exit deletes the VM and then, once the guest reported that every part of the results
  reached the host, lands what the command wrote under `keep` through `landing.install`, but
  nothing under a readonly path: the command can rename a readonly folder inside a
  writable one and write another in its place.

A VM that learns another session's token, which is on host command lines, can use that
session's proxies, which ask for nothing more; at `/hello` it gets nothing.

Every user of the host can connect to the control service's loopback port. Without the
preface such a connection gets nothing, but it holds one of `CONNECTIONS` places for up to
`PREFACE_WAIT` seconds, so a local user who keeps opening them can keep a session from
starting or its results from landing.

The deadline of a stage bounds the wait for a slot and for a turn to create a VM, not the
Capsem calls themselves: before the command starts, the deletion of VMs left behind, two tries
to create a VM, each followed by up to `READY_WAIT` for a VM Capsem gave up on, and the deletion
after a failed one can each take minutes past it, and after it the volume step can take up to
`VOLUME_WAIT`.
"""

import base64
import contextlib
import dataclasses
import fcntl
import functools
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Iterator, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from oakagent.basis import config, disk, errors, log, process
from oakagent.basis.sandbox import Network, Proxied, boxrouter, capsem_guest, landing, slots

NEEDS_IMAGE = (
    "every session runs in a Capsem VM: run `oakagent vm install`, or set sandbox.capsem_image to "
    "the image of a Capsem you set up (docs/capsem.md)"
)
LAUNCH = "launch.json"
ARGV = "argv.json"
# The environment `launch` runs `capsem exec` in: the daemon's, as every other Capsem call has.
CAPSEM_ENV = "capsem-env.json"
# The lock file under the work folder's AGENT_TEMP that one session holds at a time.
HELD = "capsem.lock"
# The volume, under the work folder's temporary folder: what the sessions of that folder wrote.
VOLUME = "capsem-volume.tar"
# The most the volume step may take, after the command's own time.
VOLUME_WAIT = 900
# How long a VM that `capsem create` gave up on may take to answer `capsem exec`, and how often
# it is asked: Capsem's create answers with an error after its own HTTP deadline while the VM
# goes on setting up, which on a busy disk is most creations. A slow VM answered within two
# minutes; one that had not answered after fifteen never did, and a new one did within two.
READY_WAIT = 300
READY_POLL = 5
# The VM's unprivileged user and group, which the image creates.
UID = GID = 1000
PART_LIMIT = 96 * 2**20
BODY_LIMIT = 65536
# The most bytes the guest's list of deleted names may take, and of one name in it.
DELETED_LIMIT = 16 * 2**20
NAME_MAX = 255
CONNECTIONS = 64
PREFACE_WAIT = 5
# Where the guest writes the nonce of `/hello`; only root in the VM reads it.
NONCE = "/root/.oak-nonce"
VM_PREFIX = "oak-"
LABEL = "oak-work"
BORN = "oak-born"
LOCK = "oak-lock"
# The base's name does not start with `VM_PREFIX`, so nothing takes it for a session's VM.
BASE_PREFIX = "oakbase-"
BASE_AGE = 24 * 3600
# Run in a VM made from the image: prints what a public address answers, by HTTP and by HTTPS.
# Capsem takes the connection itself, so only an answer tells whether its rules let one out.
PROBE = """
import socket, ssl
bare = ssl._create_unverified_context()
asked = "HEAD / HTTP/1.1", "Host: one.one.one.one", "Connection: close", "", ""
for port in (80, 443):
    try:
        with socket.create_connection(("1.1.1.1", port), 5) as conn:
            if port == 443:
                conn = bare.wrap_socket(conn, server_hostname="one.one.one.one")
            conn.settimeout(5)
            conn.sendall("\\r\\n".join(asked).encode())
            print(ascii(conn.recv(4096).decode("latin-1")))
    except OSError:
        pass
print("probed")
"""
# A VM with no lock label this old was left by a session that ended without deleting it.
MAX_AGE = 6 * 3600
GC_EVERY = 600


@dataclasses.dataclass(frozen=True)
class Options:
    """The `sandbox.capsem_*` settings."""

    image: str
    router: Path
    # The loopback port the router listens on. Capsem lets a VM reach the host's loopback only
    # on a few fixed ports, and its rules for oak's sessions allow this one alone.
    router_port: int = boxrouter.PORT
    capsem: Path = Path("/usr/bin/capsem")
    home: Path | None = None
    registry_ca: Path | None = None
    ram_gb: int = 4
    cpus: int = 2
    # Host paths the image already holds at the same place (toolchains); never synced.
    provided: tuple[Path, ...] = ()
    slots: int = 0
    locks: Path | None = None
    # The most a work folder's volume holds.
    disk_mb: int = 8192


def options(settings: config.Sandbox, *, slots: int = 0, locks: Path | None = None) -> Options:
    """Returns the Capsem settings of the `sandbox` section. With `locks`, a folder, at most
    `slots` VMs run a session at once. Raises `ConfigError` without an image."""
    if not settings.capsem_image:
        raise errors.ConfigError(NEEDS_IMAGE)

    def path(value: str) -> Path | None:
        return Path(value).expanduser() if value else None

    # `oakagent vm install` puts Capsem's programs in its home; a system package, in /usr/bin.
    home = path(settings.capsem_home)
    own = home / "bin/capsem" if home else Options.capsem
    return Options(
        image=settings.capsem_image,
        capsem=own if own.exists() else Options.capsem,
        router=Path(settings.capsem_router).expanduser(),
        router_port=settings.capsem_router_port,
        home=home,
        registry_ca=path(settings.capsem_registry_ca),
        ram_gb=max(1, -(-settings.vm_memory_mb // 1024)),
        cpus=settings.vm_cpus,
        provided=tuple(Path(p).expanduser() for p in settings.capsem_provided),
        slots=slots,
        locks=locks,
        disk_mb=settings.vm_disk_mb,
    )


def check(options: Options) -> None:
    """Raises `ConfigError` unless the box router lets this user register a session and takes
    connections on `router_port`, and `capsem status` reports the service and its gateway ok;
    then deletes the VMs earlier sessions left behind. It does not check that the image exists: a
    session whose image is missing fails to create its VM."""
    sandbox = Capsem(options)
    try:
        with registered(options.router, {"probe": 9}):
            pass
        socket.create_connection(("127.0.0.1", options.router_port), timeout=5).close()
    except (errors.Error, OSError) as e:
        raise errors.ConfigError(f"sandbox.capsem: the box router does not answer: {e}") from None
    done = sandbox._capsem("status", timeout=60)
    for part in ("Service", "Gateway"):
        if not re.search(rf"^{part}: +ok\b", done.stdout, re.MULTILINE):
            raise errors.ConfigError(
                f"sandbox.capsem: the Capsem {part.lower()} is not running: {done.stdout[:300]}"
            )
    sandbox.collect_garbage(force=True)


def readonly_mode(mode: int) -> int:
    """`mode` for a readonly path in the VM, owned by root: the owner's read and search bits
    given to the session's group, no write bit for the group or anyone else, and no setuid or
    setgid bit, which would run the file as root."""
    owner = (mode >> 6) & 0o7
    return (mode & ~0o6777) | (owner << 6) | ((owner & 0o5) << 3)


def under(path: Path, prefixes: Sequence[str]) -> bool:
    """Whether `path`, as written, is one of the resolved `prefixes` or lies below one."""
    text = str(path)
    return any(text == p or text.startswith(p.rstrip("/") + "/") for p in prefixes)


def exposed(paths: Sequence[Path], hidden: Sequence[Path], opened: Sequence[Path]) -> list[Path]:
    """Returns the resolved `paths` that lie in a `hidden` folder nobody opened for them. `opened`
    opens a path when it names the path, or a folder above it, inside that same hidden folder:
    opening a folder opens no other hidden path that lies below it."""
    masks = [path.resolve() for path in hidden]
    doors = [path.resolve() for path in opened]
    return [
        path
        for path in paths
        if any(
            path.is_relative_to(mask)
            and not any(path.is_relative_to(d) and d.is_relative_to(mask) for d in doors)
            for mask in masks
        )
    ]


def vm_name(work: Path) -> str:
    """A name for a new session's VM: the folder's hash, so a person can tell a folder's VMs
    apart, and a random part, so two sessions never share one."""
    folder = hashlib.sha256(str(work.resolve()).encode()).hexdigest()[:16]
    return f"{VM_PREFIX}{folder}-{secrets.token_hex(4)}"


def held(path: Path) -> bool | None:
    """Whether some process holds the lock `path`: False when the file is gone, None when this
    user cannot open it. The look takes a shared lock for an instant, so a session of that
    folder that starts in that instant fails with `errors.Busy`."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return None
    finally:
        os.close(fd)
    return False


@contextlib.contextmanager
def registered(router: Path, services: dict, preface: dict | None = None) -> Iterator[str]:
    """`boxrouter.registered`, raising `errors.Error` when the router refuses or does not
    answer."""
    with contextlib.ExitStack() as stack:
        try:
            token = stack.enter_context(boxrouter.registered(router, services, preface))
        except (OSError, RuntimeError, ValueError) as e:
            raise errors.Error(f"the box router refused the session: {e}") from None
        yield token


def left_behind(labels: dict, *, held=held, own: Path | None = None) -> bool:
    """Whether a VM with `labels` was left by a session that ended without deleting it. A
    session holds the lock its `LOCK` label names for as long as its VM lives, so such a VM is
    left behind once nobody holds that lock; one whose lock this user cannot open belongs to
    someone else, and stays. A session collects before it creates its VM, so a VM labelled
    with `own`, the lock the collecting session holds, is an earlier session's. A VM with no
    lock label is left behind once older than `MAX_AGE`."""
    lock, born = labels.get(LOCK), str(labels.get(BORN, ""))
    if lock:
        return (own is not None and Path(lock) == own) or held(Path(lock)) is False
    return born.isdigit() and time.time() - int(born) > MAX_AGE


def expired(info: dict) -> bool:
    """Whether the base `info` describes is older than `BASE_AGE`, or does not say its age."""
    born = str((info.get("labels") or {}).get(BORN, ""))
    return not born.isdigit() or time.time() - int(born) > BASE_AGE


class Capsem:
    """The Capsem sandbox. A session never falls back to a weaker one: a VM that will not start
    fails the session."""

    def __init__(self, options: Options):
        self.options = options
        if not options.capsem.exists():
            raise errors.ConfigError(f"sandbox.capsem: no Capsem at {options.capsem}")
        if not options.router.exists():
            raise errors.ConfigError(f"sandbox.capsem: no box router at {options.router}")

    # Capsem CLI ----------------------------------------------------------------------------

    def _env(self) -> dict[str, str]:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/")}
        if self.options.home:
            env["CAPSEM_HOME"] = str(self.options.home)
        return env

    def _capsem(self, *args: str, timeout: int = 300) -> subprocess.CompletedProcess[str]:
        """Runs the Capsem CLI. A run past `timeout` is killed and answers with status 124."""
        argv = [str(self.options.capsem), *args]
        try:
            return subprocess.run(
                argv, env=self._env(), capture_output=True, text=True, timeout=timeout, check=False
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(argv, 124, "", f"timed out after {timeout}s")

    def _info(self, name: str) -> dict | None:
        done = self._capsem("info", "--json", name, timeout=60)
        if done.returncode:
            return None
        try:
            return json.loads(done.stdout)
        except ValueError:
            return None

    def _ready(self, name: str) -> bool:
        """Waits up to `READY_WAIT` for the VM `name` to run a command."""
        deadline = time.monotonic() + READY_WAIT
        while True:
            if not self._capsem("exec", name, "true", timeout=60).returncode:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(READY_POLL)

    @property
    def base(self) -> str:
        """The name of the base for this image, memory and processors."""
        made_with = [self.options.image, self.options.ram_gb, self.options.cpus]
        return BASE_PREFIX + hashlib.sha256(json.dumps(made_with).encode()).hexdigest()[:16]

    def _copy_base(self, name: str, labels: Sequence[str]) -> bool:
        """Makes the VM `name` a started copy of the base. Returns whether it runs commands; when
        it does not, neither the copy nor the base stays, so the next VM makes a new base."""
        info = self._info(self.base)
        if info is None:
            return False
        if not expired(info):
            for step in (
                ("fork", *labels, self.base, name),
                ("resume", name),
                ("exec", name, "true"),
            ):
                done = self._capsem(*step, timeout=120)
                if done.returncode:
                    log.info(f"capsem {step[0]} of the base failed: {done.stderr[-300:]}")
                    self._capsem("delete", name, timeout=120)
                    break
            else:
                return True
        self._capsem("delete", self.base, timeout=120)
        return False

    def _confined(self, name: str) -> None:
        """Raises `ConfigError` unless Capsem refuses the VM `name` a public address, as its
        rules for oakagent do (`setup/capsem/rules.toml`)."""
        done = self._capsem("exec", name, f"python3 -c {shlex.quote(PROBE)}", timeout=60)
        *answers, last = done.stdout.splitlines() or [""]
        if last != "probed":
            raise errors.Error(f"the VM's network was not probed: {done.stderr[-300:]}")
        # Capsem's refusal names no server.
        if any(" 403 " not in a[:20] or "\\r\\nserver:" in a.lower() for a in answers):
            raise errors.ConfigError(
                "sandbox.capsem: a VM reaches the internet without the box router; run "
                "`oakagent vm install`"
            )

    def _keep_base(self, name: str) -> None:
        """Copies the VM `name`, which no session has used yet, as the base. Another process may
        have made the base first, and without one the next session creates its VM from the image,
        so a failure is only logged."""
        self._capsem("exec", name, "sync", timeout=60)
        born = f"{BORN}={int(time.time())}"
        done = self._capsem("fork", "-l", born, name, self.base, timeout=120)
        if done.returncode:
            log.info(f"no Capsem base was kept: {done.stderr[-300:]}")

    def create(self, work: Path, lock: Path) -> str:
        """Creates the session's VM, a copy of the base when there is one, labelled with `work` and
        `lock`, the lock the session holds while the VM lives. Creations run one at a time, since
        several at once can fail to start; the wait for a turn keeps to the stage's deadline, as a
        wait for a slot does. A VM that `capsem create` gave up on is used once it answers `capsem
        exec` within `READY_WAIT`; otherwise it is deleted, and the creation is tried once more."""
        name = vm_name(work)
        labels = ["-l", f"{LABEL}={work.resolve()}"]
        labels += ["-l", f"{BORN}={int(time.time())}", "-l", f"{LOCK}={lock}"]
        argv = ["create", "-n", name, *labels, "--ram", str(self.options.ram_gb)]
        argv += ["--cpu", str(self.options.cpus)]
        if self.options.registry_ca:
            argv += ["--registry-ca", str(self.options.registry_ca)]
        argv += ["--image", self.options.image, "sleep", "infinity"]
        with contextlib.ExitStack() as stack:
            if self.options.locks is not None:
                stack.enter_context(slots.slot(self.options.locks / "capsem-create", 1))
            if self._copy_base(name, labels):
                return name
            for attempt in (1, 2):
                done = self._capsem(*argv, timeout=600)
                if not done.returncode or self._ready(name):
                    try:
                        self._confined(name)
                    except BaseException:
                        self.delete(name)
                        raise
                    self._keep_base(name)
                    return name
                self._capsem("delete", name, timeout=120)
                log.info(f"capsem create failed (attempt {attempt}): {done.stderr[-300:]}")
        raise errors.Error(f"capsem create failed: {(done.stderr or done.stdout)[-500:]}")

    def delete(self, name: str) -> None:
        done = self._capsem("delete", name, timeout=120)
        if done.returncode and self._info(name):
            log.info(f"capsem delete {name} failed: {(done.stderr or done.stdout)[-300:]}")

    def collect_garbage(self, *, force: bool = False, own: Path | None = None) -> None:
        """Deletes the VMs earlier sessions left behind (`left_behind`, with `own`) and the bases
        past their age, those of images no longer used among them. With
        `locks`, a session does so at most every GC_EVERY seconds; `force` does it now."""
        if self.options.locks is not None and not force:
            stamp = self.options.locks / "capsem-gc"
            with contextlib.suppress(OSError):
                if time.time() - stamp.stat().st_mtime < GC_EVERY:
                    return
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.touch()
        done = self._capsem("list", "--quiet", timeout=60)
        for ident in done.stdout.split():
            info = self._info(ident)
            name = str((info or {}).get("name", ""))
            if info and name.startswith(BASE_PREFIX) and expired(info):
                self._capsem("delete", ident, timeout=120)
            if not info or not name.startswith(VM_PREFIX):
                continue
            labels = info.get("labels") or {}
            if left_behind(labels, own=own):
                log.info(f"deleting a Capsem VM left by an earlier session: {labels.get(LABEL)}")
                self._capsem("delete", ident, timeout=120)

    # Session -------------------------------------------------------------------------------

    @contextlib.contextmanager
    def session(
        self,
        argv: Sequence[str],
        *,
        work: Path,
        readonly: Sequence[Path] = (),
        writable: Sequence[Path] = (),
        network: Network | Proxied,
        hidden: Sequence[Path] = (),
        keep: Sequence[Path] = (),
        opened: Sequence[Path] = (),
    ) -> Iterator[list[str]]:
        """Yields the command that runs `argv` in a new VM; on exit what it wrote under `keep`
        lands on the host. Raises `errors.Busy` while another session holds `work`, and
        `errors.Error` for a readonly path that `exposed` refuses."""
        roots = landing.layers(work, writable)
        kept = [path.parent.resolve() / path.name for path in keep]
        for path in kept:
            if not any(path.is_relative_to(root) for root in roots):
                raise errors.ConfigError(f"sandbox.capsem keeps only writable paths, not {path}")
        sent = [path.resolve() for path in readonly]
        if refused := exposed(sent, hidden, [work, *writable, *opened]):
            raise errors.Error(f"sandbox.capsem does not send a hidden path: {refused[0]}")
        ports = network.ports if isinstance(network, Proxied) else ()
        with contextlib.ExitStack() as stack:
            lock = work.resolve() / disk.AGENT_TEMP / HELD
            stack.enter_context(disk.lock(lock))
            if self.options.locks is not None:
                stack.enter_context(slots.slot(self.options.locks, self.options.slots))
            self.collect_garbage(own=lock)
            queue = slots.QUEUE.get() or slots.Queue()
            begun, waited = time.monotonic(), queue.waited
            name = self.create(work, lock)
            # The wait for the creation turn is queueing, counted apart from the creation.
            queue.phase("create", time.monotonic() - begun - (queue.waited - waited))
            deleted: list[bool] = []

            def delete() -> None:
                if not deleted:
                    deleted.append(True)
                    self.delete(name)

            stack.callback(delete)
            control = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="oak-capsem-")))
            sync = Sync(
                roots=roots,
                readonly=sent,
                hidden=[*hidden, work.resolve() / disk.AGENT_TEMP],
                provided=list(self.options.provided),
            )
            server = stack.enter_context(
                ControlServer(
                    control,
                    sync,
                    roots=roots,
                    kept=kept,
                    ports=ports,
                    verify=self._reads(name),
                    volume=work.resolve() / disk.AGENT_TEMP / VOLUME,
                    volume_limit=self.options.disk_mb * 2**20,
                )
            )
            services = {"control": server.port, **{f"p{port}": port for port in ports}}
            preface = {"control": server.preface}
            registration = stack.enter_context(contextlib.ExitStack())
            token = registration.enter_context(registered(self.options.router, services, preface))
            server.token = token
            (control / ARGV).write_text(json.dumps(list(argv)))
            (control / CAPSEM_ENV).write_text(json.dumps(self._env()))
            command = launcher(control, self.options.capsem, name, token, self.options.router_port)
            try:
                yield process.Command(command, name=Path(argv[0]).name)
            finally:
                # A turn that still runs after a timeout sends no results that count; the
                # volume step stops it, and the VM goes before the results are read.
                ending = time.monotonic()
                server.close()
                if server.hello_done:
                    self.save_volume(name, token)
                delete()
                # The registration ends, and the router has removed it unless it took longer
                # than `boxrouter.registered` waits, before the control port is freed, which
                # another local user could otherwise take.
                registration.close()
                server.stop()
                server.keep_volume()
                results = control / "results"
                results.mkdir(exist_ok=True)
                server.unpack(results)
                landing.install(results, kept, deleted=server.deleted)
                queue.phase("upload", server.upload_secs)
                queue.phase("teardown", time.monotonic() - ending)

    def save_volume(self, name: str, token: str) -> None:
        """Runs the guest's volume step in VM `name`, after the command and outside its time,
        at most `VOLUME_WAIT` seconds."""
        step = guest("volume", token, self.options.router_port)
        done = self._capsem("exec", name, step, timeout=VOLUME_WAIT)
        if done.returncode:
            log.info(f"the Capsem volume was not saved: {(done.stderr or done.stdout)[-300:]}")

    def _reads(self, name: str):
        """Returns a check that VM `name` holds `nonce` at `NONCE`."""

        def reads(nonce: str) -> bool:
            done = self._capsem("exec", name, f"cat {NONCE}", timeout=60)
            got = done.stdout.strip().encode()
            return not done.returncode and hmac.compare_digest(got, nonce.encode())

        return reads


@dataclasses.dataclass
class Sync:
    """What goes into the VM: each file under the roots and readonly paths, but the hidden and
    provided ones."""

    roots: list[Path]
    readonly: list[Path]
    hidden: list[Path]
    provided: list[Path]

    def __post_init__(self) -> None:
        # The walk starts at resolved roots, so a written path is compared with resolved ones;
        # `inside` would resolve every file.
        self._avoid = [str(p.resolve()) for p in (*self.hidden, *self.provided)]
        self._provided = [str(p.resolve()) for p in self.provided]

    def _walk(self, base: Path) -> Iterator[Path]:
        """Yields `base` and what lies under it, but the hidden and provided paths below it, and
        nothing when `base` is or lies under a provided path, which the image holds. A hidden
        path above `base` does not hide it: a session's own paths are shown even inside a
        folder hidden from it, such as the oak home."""
        if not os.path.lexists(base) or under(base, self._provided):
            return
        root = str(base)
        avoid = [a for a in self._avoid if a != root and under(Path(a), [root])]
        yield base
        if base.is_symlink() or not base.is_dir():
            return
        for here, dirs, files in os.walk(base):
            folder = Path(here)
            dirs[:] = sorted(d for d in dirs if not under(folder / d, avoid))
            for name in (*dirs, *sorted(files)):
                path = folder / name
                if not under(path, avoid):
                    yield path

    def plan(self) -> list[tuple[Path, bool]]:
        """Returns the (path, readonly) entries to send. A path under both a root and a
        readonly path is sent once, readonly."""
        readonly = [str(p) for p in self.readonly]
        writable = [
            (path, False)
            for base in self.roots
            for path in self._walk(base)
            if not under(path, readonly)
        ]
        return writable + [(path, True) for base in self.readonly for path in self._walk(base)]

    def write_tar(self, out, send: list[tuple[Path, bool]]) -> None:
        """Writes `send` to `out` as one tar stream. Each entry is reached from `/` one folder
        at a time without following a link, and a file is opened before its entry is written,
        which describes the file opened: a path, or a folder above it, swapped for a link after
        the plan sends nothing through the link. A path gone since is skipped."""
        with tarfile.open(fileobj=out, mode="w|") as tar:
            for path, ro in send:
                arcname = str(path).lstrip("/")
                with contextlib.ExitStack() as stack:
                    try:
                        parent = _folder(path.parent)
                        stack.callback(os.close, parent)
                        st = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                        f = None
                        if stat.S_ISREG(st.st_mode):
                            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                            fd = os.open(path.name, flags, dir_fd=parent)
                            f = stack.enter_context(os.fdopen(fd, "rb"))
                            # Each name of a hard-linked file goes as a file of its own.
                            tar.inodes.clear()  # pyright: ignore[reportAttributeAccessIssue]
                            info = tar.gettarinfo(arcname=arcname, fileobj=f)
                        elif stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
                            info = tarfile.TarInfo(arcname)
                            info.mode, info.mtime = stat.S_IMODE(st.st_mode), int(st.st_mtime)
                            info.type = tarfile.DIRTYPE
                            if stat.S_ISLNK(st.st_mode):
                                info.type = tarfile.SYMTYPE
                                info.linkname = os.readlink(path.name, dir_fd=parent)
                        else:
                            continue
                    except OSError:
                        continue
                    if info is None or not (info.isfile() or info.isdir() or info.issym()):
                        continue
                    if ro:
                        info.mode, info.uid, info.gid = readonly_mode(info.mode), 0, GID
                    else:
                        info.mode &= ~0o6000
                        info.uid, info.gid = UID, GID
                    info.uname = info.gname = ""
                    if f is not None and info.isfile():
                        tar.addfile(info, capsem_guest.Exactly(f, info.size))
                    else:
                        tar.addfile(info)


def _folder(path: Path) -> int:
    """Opens folder `path` from `/` one name at a time without following a link, and returns
    its descriptor. Raises `OSError` when any part of `path` is a link or not a folder."""
    # O_PATH needs only search permission on each folder, as a lookup by path does.
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for name in path.parts[1:]:
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


class _Bounded(ThreadingHTTPServer):
    """Serves at most `CONNECTIONS` connections at once; the others are closed unread. A
    connection without the preface holds its place for at most `PREFACE_WAIT` seconds."""

    daemon_threads = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(CONNECTIONS)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class _Handler(BaseHTTPRequestHandler):
    """Answers the guest's requests to its session's `ControlServer`."""

    timeout = 60

    def __init__(self, control: "ControlServer", *args):
        self.control = control
        super().__init__(*args)

    def log_message(self, format, *args):
        pass

    def handle(self):
        try:
            line = boxrouter._until(self.connection, b"\n", 256, PREFACE_WAIT)
            self.connection.settimeout(self.timeout)
        except (OSError, ValueError):
            return
        first = line[:-1]
        if self.control.preface and hmac.compare_digest(first, self.control.preface.encode()):
            super().handle()

    def _length(self, most: int) -> int | None:
        """The request's Content-Length, or None when it is not 0 to `most`."""
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        return size if 0 <= size <= most else None

    def _reply(self, code: int, body: bytes = b"", kind: str = "application/json"):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self, secret: str) -> bool:
        got = self.headers.get("Authorization", "").removeprefix("Bearer ")
        return bool(secret) and hmac.compare_digest(got.encode(), secret.encode())

    def do_POST(self):
        size = self._length(BODY_LIMIT)
        if size is None:
            return self._reply(400)
        body = self.rfile.read(size)
        if self.path == "/hello":
            return self._hello(body)
        if not self._authorized(self.control.auth):
            return self._reply(403)
        if self.path in ("/done", "/volume-done"):
            return self._reply(self.control.report(self.path, body))
        self._reply(404)

    def _hello(self, body: bytes):
        control = self.control
        try:
            nonce = str(json.loads(body or b"{}").get("nonce", ""))
        except (ValueError, AttributeError):
            nonce = ""
        with control._lock:
            if control.hello_done or not self._authorized(control.token) or not nonce:
                return self._reply(403)
            if not control.verify(nonce):
                return self._reply(403)
            control.hello_done = True
        self._reply(200, json.dumps(control.spec()).encode())

    def do_GET(self):
        if not self._authorized(self.control.auth):
            return self._reply(403)
        if self.path == "/volume.tar":
            return self.control.send_volume(self)
        if self.path != "/in.tar":
            return self._reply(403)
        self.send_response(200)
        self.send_header("Connection", "close")
        self.end_headers()
        begun = time.monotonic()
        try:
            self.control.sync.write_tar(self.wfile, self.control._send)
        finally:
            self.control.upload_secs += time.monotonic() - begun

    def do_PUT(self):
        if not self._authorized(self.control.auth):
            return self._reply(403)
        volume = self.path.startswith("/volume/")
        if self.control.closed and not volume:
            return self._reply(409)
        part = self.path.removeprefix("/volume/" if volume else "/out/")
        size = self._length(PART_LIMIT)
        if not _index(part) or int(part) > (4095 if volume else 64) or not size:
            return self._reply(400)
        self._reply(201 if self._land(volume, int(part), size) else 400)

    def _land(self, volume: bool, part: int, size: int) -> bool:
        """Writes a part of the results to the spool. Returns False, with nothing kept, when it
        would pass the limit or came short."""
        control = self.control
        field = "volume_received" if volume else "received"
        most = control.volume_limit if volume else landing.RESULTS_LIMIT
        with control._lock:
            if getattr(control, field) + size > most:
                return False
            setattr(control, field, getattr(control, field) + size)
        target = control.spool / f"{'volume' if volume else 'part'}-{part:04d}"
        with open(target, "wb") as f:
            left = size
            while left:
                chunk = self.rfile.read(min(left, 1 << 20))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left:
            target.unlink()
            with control._lock:
                setattr(control, field, getattr(control, field) - size)
        return not left


class ControlServer:
    """The session's control service, on an ephemeral loopback port behind the router. Every
    user of the host can connect to that port, so it serves a connection only when its first
    line is `preface`, which only the router sends. `/hello` gives the turn's spec once, to a
    request with the router's `token` and a nonce that `verify` finds in the session's VM. A
    wrong nonce is refused, so a VM that learned the token never gets the spec; but its
    connections come with the preface and wait up to `Handler.timeout` per read, so holding
    `CONNECTIONS` of them keeps the real `/hello` out. Every other request needs the `auth`
    the spec holds."""

    def __init__(
        self, control: Path, sync: Sync, *, roots, kept, ports, verify, volume, volume_limit
    ):
        self.control, self.sync = control, sync
        self.spool = control / "spool"
        self.roots, self.kept, self.ports = roots, kept, ports
        self.verify = verify
        self.volume, self.volume_limit = volume, volume_limit
        self.volume_received = 0
        self.volume_report: dict | None = None
        self.closed = False
        self.token = ""
        self.preface = secrets.token_urlsafe(32)
        self.auth = secrets.token_urlsafe(32)
        self.hello_done = False
        self.done: dict | None = None
        # The names the session deleted below its kept paths, read with the results.
        self.deleted: list[tuple[int, tuple[str, ...]]] = []
        self.received = 0
        # Seconds spent sending the session's files to the guest.
        self.upload_secs = 0.0
        self._send: list[tuple[Path, bool]] = []
        self._lock = threading.Lock()

    def spec(self) -> dict:
        launch = json.loads((self.control / LAUNCH).read_text())
        self._send = self.sync.plan()
        return {
            "auth": self.auth,
            "argv": launch["argv"],
            "cwd": launch["cwd"],
            "env": launch["env"],
            "uid": UID,
            "gid": GID,
            "ports": list(self.ports),
            "writable": [str(r) for r in self.roots],
            "readonly": [str(r) for r in self.sync.readonly],
            "keep": [str(p) for p in self.kept],
            "skip": [disk.AGENT_TEMP],
            "results_limit": landing.RESULTS_LIMIT,
            "file_limit": landing.FILE_LIMIT,
            "volume_limit": self.volume_limit,
        }

    def __enter__(self) -> "ControlServer":
        self.spool.mkdir()
        self.httpd = _Bounded(("127.0.0.1", 0), functools.partial(_Handler, self))
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def report(self, path: str, body: bytes) -> int:
        """Takes the guest's `/done` or `/volume-done` and returns the status to answer. A
        `/done` after `close` is refused."""
        try:
            report = json.loads(body or b"{}")
        except ValueError:
            report = {}
        report = report if isinstance(report, dict) else {}
        with self._lock:
            if path == "/volume-done":
                self.volume_report = report
            elif self.closed:
                return 409
            else:
                self.done = report
        return 204

    def close(self) -> None:
        """Takes no more results: the command's time is up, and a turn that still runs sends
        them too late. The volume step still sends the volume."""
        with self._lock:
            self.closed = True

    def stop(self) -> None:
        """Stops serving; a second call does nothing."""
        httpd, self.httpd = getattr(self, "httpd", None), None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()

    def __exit__(self, *exc) -> None:
        self.stop()

    def send_volume(self, handler) -> None:
        """Answers `GET /volume.tar` with the volume, or 404 when there is none to send."""
        try:
            f = self.open_volume()
        except OSError:
            handler.send_response(404)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        with f:
            handler.send_response(200)
            handler.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
            handler.send_header("Connection", "close")
            handler.end_headers()
            shutil.copyfileobj(f, handler.wfile)

    def open_volume(self):
        """Opens the volume for reading. Raises `OSError` when it, or a folder above it, is a
        link, not a plain file of this user's, or over `volume_limit`, so nothing planted in the
        work folder makes a session read another folder's volume, or a huge file."""
        parent = _folder(self.volume.parent)
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(self.volume.name, flags, dir_fd=parent)
        finally:
            os.close(parent)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            os.close(fd)
            raise OSError(f"{self.volume} is not a plain file of this user's")
        if st.st_size > self.volume_limit:
            os.close(fd)
            raise OSError(f"{self.volume} is over the volume limit")
        return os.fdopen(fd, "rb")

    def keep_volume(self) -> None:
        """Replaces the work folder's volume with the one the guest sent, once the guest
        reported that it sent every part and the parts hash to the SHA-256 it reported. Short
        of that, the volume an earlier session left stays, unless the guest could not restore
        it and asked to drop it. The host never reads what the volume holds: only the next
        session's VM, as the command's user, unpacks it."""
        report = self.volume_report or {}
        parts = sorted(self.spool.glob("volume-*"))
        if report.get("drop") is True:
            # The guest could not restore it: kept, it would fail every later session.
            with contextlib.suppress(OSError):
                parent = _folder(self.volume.parent)
                try:
                    os.unlink(self.volume.name, dir_fd=parent)
                finally:
                    os.close(parent)
            return
        if report.get("complete") is not True or not parts:
            return
        # The folder is reached without following a link and every name in it is used
        # through its descriptor, so a link planted there is replaced, never written through.
        new = self.volume.name + ".new"
        digest = hashlib.sha256()
        try:
            parent = _folder(self.volume.parent)
        except OSError as e:
            log.info(f"the Capsem volume cannot be kept; the earlier one stays: {e}")
            return
        try:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(new, dir_fd=parent)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(new, flags, 0o600, dir_fd=parent), "wb") as out:
                for p in parts:
                    with open(p, "rb") as f:
                        while chunk := f.read(1 << 20):
                            digest.update(chunk)
                            out.write(chunk)
            if hmac.compare_digest(str(report.get("sha256", "")), digest.hexdigest()):
                os.replace(new, self.volume.name, src_dir_fd=parent, dst_dir_fd=parent)
                return
            log.info("the Capsem volume does not match its SHA-256; the earlier one stays")
        except OSError as e:
            log.info(f"the Capsem volume cannot be kept; the earlier one stays: {e}")
        finally:
            with contextlib.suppress(OSError):
                os.unlink(new, dir_fd=parent)
            os.close(parent)

    def unpack(self, results: Path) -> int:
        """Unpacks the guest's parts under `results/<index>/`: plain files and folders only,
        nothing absolute, with a `..` or outside, nothing under a readonly or provided path, and
        nothing under a hidden path that lies below a writable root. A result nested deeper than
        `disk.DEEPEST` folders raises `errors.Error`. Nothing at all lands
        unless the guest reported that it sent every part and the parts hash to the SHA-256 it
        reported, since a timeout, a crash or a refused part leaves the archive cut; nor when
        the archive cannot be read. Returns the number of files unpacked."""
        parts = sorted(self.spool.glob("part-*"))
        done = self.done or {}
        if not parts:
            return 0
        if done.get("complete") is not True:
            log.info("the Capsem guest did not send all of its results; none of them land")
            return 0
        joined = self.spool / "out.tar"
        digest = hashlib.sha256()
        try:
            with open(joined, "wb") as out:
                for p in parts:
                    with open(p, "rb") as f:
                        while chunk := f.read(1 << 20):
                            digest.update(chunk)
                            out.write(chunk)
        except OSError as e:
            log.info(f"the Capsem results cannot be joined; none of them land: {e}")
            return 0
        if not hmac.compare_digest(str(done.get("sha256", "")), digest.hexdigest()):
            log.info("the Capsem results do not match their SHA-256; none of them land")
            return 0
        try:
            return self._extract(joined, results)
        except (tarfile.TarError, OSError) as e:
            log.info(f"the Capsem results cannot be read; none of them land: {e}")
            self.deleted = []
            for entry in results.iterdir():
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
            return 0

    def _closed(self, place: Path, kept: Path) -> bool:
        """Whether `place`, below `kept`, takes no result. Hidden and provided paths below a
        root are not sent (`Sync._walk`), so the command can make them in the VM; neither they
        nor readonly paths take results. A hidden path above a root, such as the oak home,
        does not close it."""
        root = next(r for r in self.roots if kept.is_relative_to(r))
        return (
            any(place.is_relative_to(r) for r in self.sync.readonly)
            or any(place.is_relative_to(p) for p in self.sync._provided)
            or any(
                place.is_relative_to(h) and h != root and h.is_relative_to(root)
                for h in map(Path, self.sync._avoid)
            )
        )

    def _deleted(self, data: bytes) -> list[tuple[int, tuple[str, ...]]]:
        """Reads the guest's `capsem_guest.DELETED`. The whole list is refused for one name
        that is not a relative path below a kept one or that a file system cannot hold, and
        when it holds more than `landing.ENTRY_LIMIT` names; a name that takes no result
        (`_closed`) is dropped."""
        try:
            listed = json.loads(data)
        except ValueError:
            return []
        if not isinstance(listed, list) or len(listed) > landing.ENTRY_LIMIT:
            return []
        found = []
        for entry in listed:
            if not (
                isinstance(entry, list)
                and len(entry) == 2
                and type(entry[0]) is int
                and 0 <= entry[0] < len(self.kept)
                and isinstance(entry[1], str)
            ):
                return []
            names = entry[1].split("/")
            if any(
                n in ("", ".", "..") or "\0" in n or len(os.fsencode(n)) > NAME_MAX for n in names
            ):
                return []
            kept = self.kept[entry[0]]
            if not self._closed(kept.joinpath(*names), kept):
                found.append((entry[0], tuple(names)))
        return found

    def _extract(self, joined: Path, results: Path) -> int:
        count = seen = 0
        with tarfile.open(joined, mode="r:") as tar:
            for member in tar:
                seen += 1
                if seen > landing.ENTRY_LIMIT:
                    log.info(f"Capsem results over {landing.ENTRY_LIMIT} entries; the rest dropped")
                    break
                if member.name == capsem_guest.DELETED and member.isfile():
                    listed = tar.extractfile(member)
                    if listed is not None and member.size <= DELETED_LIMIT:
                        self.deleted = self._deleted(listed.read())
                    continue
                head, _, rest = member.name.partition("/")
                names = rest.split("/") if rest else []
                if (
                    not (member.isfile() or member.isdir())
                    or not _index(head)
                    or int(head) >= len(self.kept)
                    or any(n in ("", ".", "..") for n in names)
                ):
                    continue
                if len(names) > disk.DEEPEST:
                    raise errors.Error(
                        f"the Capsem results nest folders more than {disk.DEEPEST} deep"
                    )
                kept = self.kept[int(head)]
                if self._closed(kept.joinpath(*names), kept):
                    continue
                tar.extract(member, results, filter="data")
                count += member.isfile()
        return count


def _index(name: str) -> bool:
    """Whether `name` is an index as the guest writes it: ASCII digits without a leading
    zero, which `int` reads back as the same string."""
    return name.isascii() and name.isdigit() and str(int(name)) == name


def launcher(control: Path, capsem: Path, name: str, token: str, port: int) -> list[str]:
    """The command that runs `launch`. It runs in the session's folder, the code under review,
    so Python is isolated (`-I`) and imports nothing from there."""
    module = "oakagent.basis.sandbox.capsem"
    tail = [str(control), str(capsem), name, token, str(port)]
    return [sys.executable, "-I", "-m", module, "launch", *tail]


def launch(control: Path, capsem: str, name: str, token: str, port: str) -> int:
    """Notes the environment and folder this process was given, as the session's command would
    have had them, and runs the guest end in the VM, with `capsem exec` in the environment
    `CAPSEM_ENV` holds. Python adds `LC_CTYPE=C.UTF-8` to an environment whose locale is C or
    unset, so the command gets that too."""
    record = {
        "cwd": os.getcwd(),
        "env": dict(os.environ),
        "argv": json.loads((control / ARGV).read_text()),
    }
    fd = os.open(control / LAUNCH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(record, f)
    env = json.loads((control / CAPSEM_ENV).read_text())
    os.execve(capsem, [capsem, "exec", name, guest("turn", token, int(port))], env)
    return 1  # not reached


def guest(step: str, token: str, port: int) -> str:
    """The shell command that runs `step` of the guest end. The guest end goes with each
    session, so it is always the host's version."""
    code = base64.b64encode(Path(capsem_guest.__file__).read_bytes()).decode()
    run = f"import base64; exec(compile(base64.b64decode('{code}'), 'capsem_guest', 'exec'))"
    return f'python3 -I -c "{run}" {step} {token} {int(port)}'


if __name__ == "__main__":
    args = sys.argv[1:]
    if len(args) == 6 and args[0] == "launch":
        sys.exit(launch(Path(args[1]), args[2], args[3], args[4], args[5]))
    sys.exit(2)

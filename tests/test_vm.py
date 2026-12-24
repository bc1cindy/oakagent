import hashlib
import os
import platform
import pwd
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from oakagent.basis import config, disk, errors
from oakagent.basis.sandbox import boxrouter, capsem
from oakagent.setup import vm, wizard


@pytest.fixture
def places(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Points the files root writes into a folder of the test, on a machine with no router."""
    root = tmp_path / "root"
    monkeypatch.setattr(vm, "ROUTER", root / "lib/boxrouter.py")
    monkeypatch.setattr(vm, "ROUTER_UNIT", root / "units/boxrouter.service")
    monkeypatch.setattr(vm, "CAPSEM_UNIT", root / "units/capsem-oakagent.service")
    monkeypatch.setattr(vm, "routed", lambda options: False)
    monkeypatch.setattr(vm, "running", lambda options: False)
    monkeypatch.setattr(vm, "_listening", lambda port: False)
    return root


@pytest.fixture
def home(tmp_path: Path) -> Path:
    where = tmp_path / "home"
    where.mkdir()
    wizard.run(where, given={"owner": "acme", "login": "bot"}, yes=True)
    return where


def options(where: Path) -> capsem.Options:
    return capsem.Options(image="oak", router=where / "ctl.sock", home=where, ram_gb=2)


def as_root(script: str, folder: Path) -> list[str]:
    """Runs root's script with a `systemctl` that only records its arguments."""
    tools, record = folder / "tools", folder / "ran"
    tools.mkdir(exist_ok=True)
    record.write_text("")
    (tools / "systemctl").write_text(f'#!/bin/sh\necho "$@" >> {record}\n')
    (tools / "systemctl").chmod(0o755)
    env = {"PATH": f"{tools}:/usr/bin:/bin"}
    subprocess.run(["/bin/sh", "-c", script], env=env, check=True)
    return record.read_text().splitlines()


def test_roots_script_writes_the_router_and_the_units(places: Path, tmp_path: Path) -> None:
    where = tmp_path / "capsem"
    ran = as_root(vm.root_script(where, options(where), 2), tmp_path)
    assert ran == [
        "daemon-reload",
        "enable boxrouter.service capsem-oakagent.service",
        "restart boxrouter.service capsem-oakagent.service",
    ]
    assert vm.ROUTER.read_text() == Path(boxrouter.__file__).read_text()
    assert f"--allow {os.getuid()} --capsem {where}/bin\n" in vm.ROUTER_UNIT.read_text()
    unit = vm.CAPSEM_UNIT.read_text()
    assert f"\nUser={pwd.getpwuid(os.getuid()).pw_name}\n" in unit
    assert f"\nExecStart={where}/bin/capsem-service " in unit
    assert "\nMemoryMax=6144M\n" in unit and "$" not in unit


def test_a_second_run_asks_root_only_for_what_changed(
    places: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = tmp_path / "capsem"
    as_root(vm.root_script(where, options(where), 2), tmp_path)
    monkeypatch.setattr(vm, "routed", lambda options: True)
    monkeypatch.setattr(vm, "running", lambda options: True)
    assert vm.root_script(where, options(where), 2) == ""
    more = as_root(vm.root_script(where, options(where), 3), tmp_path)
    assert more[-1] == "restart capsem-oakagent.service"
    vm.ROUTER.write_text("an earlier version")
    older = as_root(vm.root_script(where, options(where), 3), tmp_path)
    assert older[-1] == "restart boxrouter.service"
    assert vm.ROUTER.read_text() == Path(boxrouter.__file__).read_text()


def test_a_router_someone_else_set_up_is_used_or_refused_but_never_replaced(
    places: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    where = tmp_path / "capsem"
    vm.ROUTER_UNIT.parent.mkdir(parents=True)
    vm.ROUTER_UNIT.write_text("[Unit]\n")
    monkeypatch.setattr(vm, "routed", lambda options: True)
    with pytest.raises(errors.ConfigError, match="belongs to another setup"):
        vm.root_script(where, options(where), 2)
    shared = f"[Unit]\nExecStart=boxrouter --capsem {where}/bin\n"
    vm.ROUTER_UNIT.write_text(shared)
    ran = as_root(vm.root_script(where, options(where), 2), tmp_path)
    assert ran[-1] == "restart capsem-oakagent.service"
    assert vm.ROUTER_UNIT.read_text() == shared and not vm.ROUTER.exists()


def test_the_services_of_another_home_or_program_are_refused(
    places: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_root(vm.root_script(tmp_path / "one", options(tmp_path), 2), tmp_path)
    with pytest.raises(errors.ConfigError, match=r"capsem-oakagent\.service belongs to another"):
        vm.root_script(tmp_path / "two", options(tmp_path), 2)
    vm.ROUTER_UNIT.unlink()
    monkeypatch.setattr(vm, "_listening", lambda port: True)
    with pytest.raises(errors.ConfigError, match="another program listens on port 80"):
        vm.root_script(tmp_path / "one", options(tmp_path), 2)
    with pytest.raises(errors.ConfigError, match="plain path"):
        vm.root_script(tmp_path / "$(reboot)", options(tmp_path), 2)


def test_a_download_with_another_digest_is_never_unpacked(tmp_path: Path) -> None:
    ran: list[Sequence[str]] = []

    def fetch(url: str, target: Path) -> None:
        target.write_bytes(b"changed")

    with pytest.raises(errors.ConfigError, match=r"Capsem_0.*has the SHA-256"):
        vm.unpack(tmp_path / "capsem", fetch=fetch, run=lambda c: ran.append(c) or 0)
    assert ran == [] and list((tmp_path / "capsem/bin").iterdir()) == []


def test_the_programs_are_unpacked_once_and_the_users_settings_stay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest = hashlib.sha256(b"release").hexdigest()
    monkeypatch.setattr(vm, "PACKAGE", digest)
    monkeypatch.setattr(vm, "MANIFEST", digest)
    where = tmp_path / "capsem"
    ran: list[Sequence[str]] = []

    def fetch(url: str, target: Path) -> None:
        target.write_bytes(b"release")

    def run(command: Sequence[str]) -> int:
        ran.append(command)
        if command[1] == "-x":
            programs = Path(command[3]) / "usr/bin"
            programs.mkdir(parents=True)
            (programs / "capsem").write_text("a program")
        return 0

    for _ in range(2):
        vm.unpack(where, fetch=fetch, run=run)
        vm.configure(where)
        with (where / "settings.toml").open("a") as file:
            file.write("# mine\n")
    assert [c[1] for c in ran] == ["-x", f"CAPSEM_HOME={where}"]
    assert (where / "bin/capsem").read_text() == "a program"
    settings = (where / "settings.toml").read_text()
    assert f'enforcement = "{where}/rules.toml"' in settings and settings.count("# mine") == 2
    assert sorted(p.name for p in where.iterdir()) == [
        "bin",
        "credentials",
        "manifest.json",
        "rules.toml",
        "settings.toml",
    ]
    held = config.Sandbox(capsem_image="oak", capsem_home=str(where))
    assert capsem.options(held).capsem == where / "bin/capsem"


def test_the_config_names_the_vm_only_once_it_worked(
    home: Path, places: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ran: list[Sequence[str]] = []

    def run(command: Sequence[str]) -> int:
        ran.append(command)
        return 0

    def failing(options: capsem.Options, folder: Path) -> None:
        raise errors.Error("no answer")

    def sandbox() -> dict[str, str]:
        return disk.read(home / "config.json", {}).get("sandbox", {})

    monkeypatch.setattr(vm, "supported", lambda: None)
    monkeypatch.setattr(vm, "unpack", lambda where, **kw: where.mkdir(exist_ok=True))
    monkeypatch.setattr(capsem, "check", lambda options: None)
    with pytest.raises(errors.ConfigError, match="--print-root"):
        vm.install(home, run=lambda command: 1)
    monkeypatch.setattr(vm, "tried", failing)
    with pytest.raises(errors.Error, match="no answer"):
        vm.install(home, run=run)
    assert sandbox() == {}
    monkeypatch.setattr(vm, "tried", lambda options, folder: None)
    vm.install(home, run=run)
    assert sandbox() == {"capsem_home": str(home / "capsem"), "capsem_image": vm.IMAGE}
    vm.install(home, image="mine", run=run)
    vm.install(home, run=run)
    assert sandbox()["capsem_image"] == "mine"
    assert {tuple(command[:3]) for command in ran} == {("sudo", "/bin/sh", "-c")}
    ran.clear()
    capsys.readouterr()
    vm.install(home, print_root=True, run=run)
    assert capsys.readouterr().out.startswith("set -eu\n") and ran == []


def test_root_and_other_processors_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(errors.ConfigError, match="not as root"):
        vm.supported()
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    with pytest.raises(errors.ConfigError, match="x86-64"):
        vm.supported()


def test_a_kernel_too_old_for_capsem_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(Path, "exists", lambda self: True)
    monkeypatch.setattr(vm, "landlock", lambda: 4)
    with pytest.raises(errors.ConfigError, match=r"Linux 6\.12 or later"):
        vm.supported()
    monkeypatch.setattr(vm, "landlock", lambda: 6)
    vm.supported()


def test_the_docs_name_the_default_image() -> None:
    assert vm.IMAGE in (Path(__file__).parent.parent / "docs/capsem.md").read_text()

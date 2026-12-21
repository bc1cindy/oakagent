import shutil
import stat
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from oakagent import cli
from oakagent.basis import disk, errors, identity
from oakagent.setup import service, wizard

KEY = "sk-test-0123456789"


class Recorder:
    def __init__(self, failing: str = "") -> None:
        self.ran: list[list[str]] = []
        self.failing = failing

    def __call__(self, command: Sequence[str]) -> int:
        self.ran.append(list(command))
        return 1 if self.failing and self.failing in command else 0


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv(identity.TOKEN_ENV, raising=False)
    where = tmp_path / "home"
    where.mkdir()
    wizard.run(where, given={"owner": "acme", "login": "bot"}, yes=True)
    raw = disk.read(where / "config.json")
    disk.write(where / "config.json", raw | {"tick": {"interval_secs": 600}})
    return where


def env(**extra: str) -> dict[str, str]:
    return {"PATH": "/opt/tools/bin:/usr/bin", "HOME": "/nonexistent"} | extra


def test_an_install_writes_a_unit_and_a_timer_and_enables_the_timer(
    home: Path, tmp_path: Path
) -> None:
    folder, run = tmp_path / "units", Recorder()
    written = service.install(home, folder=folder, env=env(), run=run)
    assert sorted(p.name for p in written) == ["oakagent.service", "oakagent.timer"]
    unit = (folder / "oakagent.service").read_text()
    assert f'ExecStart="{sys.executable}" "-m" "oakagent" "tick"' in unit
    assert f'Environment="OAKAGENT_HOME={home}"' in unit
    assert 'Environment="PATH=/opt/tools/bin:/usr/bin"' in unit
    assert f"EnvironmentFile=-{home / 'env'}\n" in unit and "Type=oneshot" in unit
    # The log goes where `oakagent logs` reads it.
    assert f"StandardError=append:{home / 'daemon.log'}\n" in unit
    assert "OnUnitInactiveSec=600s" in (folder / "oakagent.timer").read_text()
    assert run.ran == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "oakagent.timer"],
    ]


def test_systemd_specifiers_and_quotes_are_escaped(tmp_path: Path) -> None:
    unit = service.systemd(tmp_path / 'a "b" 100%', 900, "/bin")["oakagent.service"]
    assert '"OAKAGENT_HOME=' in unit and 'a \\"b\\" 100%%"' in unit
    # systemd does not unquote EnvironmentFile: the whole value is the path.
    line = next(x for x in unit.splitlines() if x.startswith("EnvironmentFile="))
    assert line == f'EnvironmentFile=-{tmp_path}/a "b" 100%%/env'
    assert {"NoNewPrivileges=yes", "MemoryMax=80%", "OOMPolicy=continue"} <= set(unit.splitlines())
    spaced = service.systemd(tmp_path / "my home", 900, "/bin")["oakagent.service"]
    assert f"EnvironmentFile=-{tmp_path}/my home/env\n" in spaced


def test_a_value_oakagent_and_systemd_would_read_apart_is_not_written(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    given = env(ANTHROPIC_API_KEY="has $pace", **{identity.TOKEN_ENV: "ghp_test"})
    service.install(home, folder=tmp_path, env=given, run=Recorder())
    assert (home / "env").read_text() == f"{identity.TOKEN_ENV}=ghp_test\n"
    out = capsys.readouterr().out
    assert "ANTHROPIC_API_KEY not written" in out and "$pace" not in out


def test_a_link_in_the_unit_s_place_is_replaced_not_followed(home: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text("keep\n")
    folder = tmp_path / "units"
    folder.mkdir()
    (folder / "oakagent.timer").symlink_to(elsewhere)
    with pytest.raises(errors.ConfigError, match="--force"):
        service.install(home, folder=folder, env=env(), run=Recorder())
    service.install(home, folder=folder, env=env(), run=Recorder(), force=True)
    assert elsewhere.read_text() == "keep\n" and not (folder / "oakagent.timer").is_symlink()


def test_a_service_set_up_by_hand_is_replaced_only_with_force(home: Path, tmp_path: Path) -> None:
    (tmp_path / "oakagent.timer").write_text("[Timer]\nOnCalendar=hourly\n")
    run = Recorder()
    with pytest.raises(errors.ConfigError, match="--force"):
        service.install(home, folder=tmp_path, env=env(), run=run)
    assert run.ran == [] and not (tmp_path / "oakagent.service").exists()
    assert service.install(home, dry_run=True, folder=tmp_path, env=env()) == []
    service.install(home, folder=tmp_path, env=env(), run=run, force=True)
    assert "OnUnitInactiveSec=600s" in (tmp_path / "oakagent.timer").read_text()


def test_an_install_replaces_its_own_files_but_not_a_changed_one(
    home: Path, tmp_path: Path
) -> None:
    name = "oakagent.timer"

    def install(where: Path = home, **options: bool) -> None:
        service.install(where, folder=tmp_path, env=env(), run=Recorder(), **options)

    def every(seconds: int) -> None:
        raw = disk.read(home / "config.json")
        disk.write(home / "config.json", raw | {"tick": {"interval_secs": seconds}})

    install()
    every(1200)
    install()
    assert "1200" in (tmp_path / name).read_text()

    changed = (tmp_path / name).read_text().replace("1200", "77")
    (tmp_path / name).write_text(changed)
    every(1800)
    with pytest.raises(errors.ConfigError, match=f"{name} was not written by this home"):
        install()
    assert (tmp_path / name).read_text() == changed
    install(force=True)
    assert "1800" in (tmp_path / name).read_text()

    other = tmp_path / "other"
    shutil.copytree(home, other)
    (other / service.WRITTEN).unlink()
    with pytest.raises(errors.ConfigError, match="--force"):
        install(other)


def test_a_failing_enable_is_an_error(home: Path, tmp_path: Path) -> None:
    with pytest.raises(errors.ConfigError, match="enable"):
        service.install(home, folder=tmp_path, env=env(), run=Recorder("enable"))


def test_the_env_file_holds_this_shell_s_secrets_privately(home: Path, tmp_path: Path) -> None:
    given = env(ANTHROPIC_API_KEY=KEY, **{identity.TOKEN_ENV: "ghp_test"})
    service.install(home, folder=tmp_path, env=given, run=Recorder())
    secrets = home / "env"
    assert secrets.read_text() == f"ANTHROPIC_API_KEY={KEY}\n{identity.TOKEN_ENV}=ghp_test\n"
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o600
    assert KEY not in (tmp_path / "oakagent.service").read_text()


def test_the_env_file_under_a_default_acl_is_read_only_to_its_accounts(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(disk, "acl", lambda path, default=False: default)
    given = env(ANTHROPIC_API_KEY=KEY, **{identity.TOKEN_ENV: "ghp_test"})
    service.install(home, folder=tmp_path, env=given, run=Recorder())
    assert stat.S_IMODE((home / "env").stat().st_mode) == 0o640


def test_an_existing_env_file_is_kept(home: Path, tmp_path: Path) -> None:
    (home / "env").write_text("ANTHROPIC_API_KEY=mine\n")
    given = env(ANTHROPIC_API_KEY=KEY)
    service.install(home, folder=tmp_path, env=given, run=Recorder())
    assert (home / "env").read_text() == "ANTHROPIC_API_KEY=mine\n"


def test_a_dry_run_writes_and_runs_nothing(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder, run = tmp_path / "units", Recorder()
    given = env(ANTHROPIC_API_KEY=KEY)
    service.install(home, dry_run=True, folder=folder, env=given, run=run)
    assert not folder.exists() and not (home / "env").exists() and run.ran == []
    out = capsys.readouterr().out
    assert f"would write {folder / 'oakagent.timer'}" in out
    assert "would run: systemctl --user enable --now oakagent.timer" in out
    assert "with ANTHROPIC_API_KEY" in out and KEY not in out


def test_a_home_whose_path_another_home_s_starts_with_is_not_the_one_installed(
    home: Path, tmp_path: Path
) -> None:
    folder = tmp_path / "units"
    longer = home.with_name(home.name + "2")
    shutil.copytree(home, longer)
    service.install(longer, folder=folder, env=env(), run=Recorder())
    assert service.installed(longer, folder=folder, env=env()) is True
    assert service.installed(home, folder=folder, env=env()) is None


def test_the_command_s_dry_run_never_enables(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(service, "_run", lambda command: pytest.fail(f"ran {command}"))
    assert cli.main(["--home", str(home), "service", "install", "--dry-run"]) == 0
    assert "would run:" in capsys.readouterr().out


def test_without_a_config_nothing_is_installed(tmp_path: Path) -> None:
    assert cli.main(["--home", str(tmp_path), "service", "install", "--dry-run"]) == 1


def test_a_missing_opencode_or_key_is_named(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    service.install(home, dry_run=True, folder=tmp_path, env=env(), run=Recorder())
    out = capsys.readouterr().out
    assert "warning: OpenCode (opencode) is not on this PATH" in out
    assert "warning: ANTHROPIC_API_KEY is not set" in out
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "opencode").touch(mode=0o755)
    given = env(PATH=str(tools), ANTHROPIC_API_KEY=KEY)
    service.install(home, dry_run=True, folder=tmp_path, env=given, run=Recorder())
    assert "warning" not in capsys.readouterr().out

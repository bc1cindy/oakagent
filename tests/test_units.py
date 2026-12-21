from collections.abc import Mapping, Sequence
from pathlib import Path

from oakagent.setup import units

HOME = Path("/var/lib/oakagent/home")


class Systemctl:
    """A `systemctl` that prints what `answers` holds for each command line, and nothing else."""

    def __init__(self, answers: Mapping[str, str]) -> None:
        self.answers = answers
        self.asked: list[str] = []

    def __call__(self, arguments: Sequence[str]) -> str:
        line = " ".join(arguments)
        self.asked.append(line)
        return self.answers.get(line, "")


def live(wrapper: Path, environment_file: Path) -> dict[str, str]:
    """The answers of a host that runs the home from a system unit with a wrapper script."""
    return {
        "list-unit-files oakagent*.service --no-legend --plain": (
            "oakagent-live.service disabled enabled\noakagent-other.service static -\n"
        ),
        "cat oakagent-live.service": (
            "# /etc/systemd/system/oakagent-live.service\n[Service]\nUser=oakagent\n"
            f"ExecStart={wrapper} tick\n\n"
            "# /etc/systemd/system/oakagent-live.service.d/env.conf\n[Service]\n"
            'Environment="OAKAGENT_DRY_RUN=0" PATH=/usr/bin\n'
            f"EnvironmentFile=-{environment_file}\n"
        ),
        "cat oakagent-other.service": (
            "[Service]\nExecStart=/usr/bin/oakagent --home /var/lib/oakagent/home-other tick\n"
        ),
        "list-unit-files oakagent-live.timer --no-legend": "oakagent-live.timer enabled enabled\n",
        "is-active oakagent-live.timer": "active\n",
    }


def test_a_system_unit_whose_wrapper_names_the_home_is_found(tmp_path: Path) -> None:
    wrapper = tmp_path / "oakagent-live"
    wrapper.write_text(f'#!/bin/sh\nexec oakagent --home {HOME} "$@"\n')
    secrets = tmp_path / "env"
    secrets.write_text("# the service's secrets\nexport OAKAGENT_GITHUB_TOKEN=value-never-read\n")
    found = units.running(HOME, Systemctl(live(wrapper, secrets)))
    assert [(u.name, u.scope, u.timer, u.active) for u in found] == [
        ("oakagent-live.service", "system", True, True)
    ]
    unit = found[0]
    assert unit.variables == {"OAKAGENT_DRY_RUN", "PATH"}
    assert unit.provides("OAKAGENT_DRY_RUN") == "Environment="
    assert unit.provides("OAKAGENT_GITHUB_TOKEN") == "EnvironmentFile"
    assert unit.provides("ANTHROPIC_API_KEY") is None
    assert unit.described() == "the system unit oakagent-live.service, whose timer is active"


def test_an_unreadable_environment_file_may_set_anything(tmp_path: Path) -> None:
    wrapper = tmp_path / "oakagent-live"
    wrapper.write_text(f"exec oakagent --home {HOME}\n")
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "env").write_text("ANTHROPIC_API_KEY=value-never-read\n")
    locked.chmod(0)
    try:
        unit = units.running(HOME, Systemctl(live(wrapper, locked / "env")))[0]
        assert unit.provides("ANTHROPIC_API_KEY") == "EnvironmentFile"
    finally:
        locked.chmod(0o700)
    missing = units.running(HOME, Systemctl(live(wrapper, tmp_path / "missing")))[0]
    assert missing.provides("ANTHROPIC_API_KEY") is None


def test_a_user_unit_without_a_timer_reports_its_own_state() -> None:
    systemctl = Systemctl(
        {
            "--user list-unit-files oakagent*.service --no-legend --plain": "oakagent.service x\n",
            "--user cat oakagent.service": f"[Service]\nExecStart=/bin/oakagent --home {HOME}\n",
            "--user is-active oakagent.service": "inactive\n",
        }
    )
    found = units.running(HOME, systemctl)
    assert [(u.scope, u.timer, u.active) for u in found] == [("user", False, False)]
    assert found[0].described() == "the user unit oakagent.service, which is inactive"


def test_a_longer_home_is_not_this_one() -> None:
    systemctl = Systemctl(
        {
            "list-unit-files oakagent*.service --no-legend --plain": "oakagent.service x\n",
            "cat oakagent.service": f"[Service]\nExecStart=/bin/oakagent --home {HOME}-2\n",
        }
    )
    assert units.running(HOME, systemctl) == []


def test_a_unit_naming_the_home_through_a_link_and_exporting_the_token(tmp_path: Path) -> None:
    home = tmp_path / "real" / "oakagent-live"
    home.mkdir(parents=True)
    (tmp_path / "linked").symlink_to(tmp_path / "real")
    wrapper = tmp_path / "run.sh"
    wrapper.write_text(
        '#!/bin/bash\nH="$HOME/oakagent-live"\nexport OAKAGENT_GITHUB_TOKEN="$(<"$S/t")"\n'
        'OAKAGENT_MODEL_KEY=x exec oakagent --home "$H" "$@"\n'
    )
    answers = {
        "list-unit-files oakagent*.service --no-legend --plain": "oakagent-live.service x y\n",
        "cat oakagent-live.service": (
            f"[Service]\nExecStart={tmp_path}/linked/oakagent-live/run.sh tick\n"
            f"[Service]\nExecStart=\nExecStart={wrapper} tick\n"
        ),
    }
    found = units.running(home, Systemctl(answers))
    assert [u.name for u in found] == ["oakagent-live.service"]
    assert found[0].provides("OAKAGENT_GITHUB_TOKEN") == "its ExecStart script"
    assert found[0].provides("OAKAGENT_MODEL_KEY") == "its ExecStart script"
    assert found[0].provides("ANTHROPIC_API_KEY") is None


def test_a_path_no_file_system_holds_names_no_home() -> None:
    """Another program's unit on the host may print a path with a NUL, which `resolve` refuses."""
    run = Systemctl(
        {
            "list-unit-files oakagent*.service --no-legend --plain": "oakagent-x.service -\n",
            "cat oakagent-x.service": "[Service]\nExecStart=/usr/bin/true /a\0b\n",
        }
    )
    assert units.running(HOME, run) == []

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from oakagent.basis import config, envfile, errors, identity


@pytest.fixture(autouse=True)
def nothing_held(tmp_path: Path) -> Iterator[None]:
    yield
    envfile.hold(tmp_path / "none")


def test_a_file_is_names_and_values_as_a_shell_or_systemd_reads_them() -> None:
    text = "# keys\n\nA=plain\nexport B='two words'\nC=\"x=y\" # why\nD=\n"
    assert envfile.parse(text) == {"A": "plain", "B": "two words", "C": "x=y", "D": ""}


@pytest.mark.parametrize("line", ["A", "A=b c", "1A=b", "A='open"])
def test_a_line_that_is_not_an_assignment_is_refused_by_its_number(line: str) -> None:
    with pytest.raises(errors.ConfigError, match="line 2"):
        envfile.parse(f"OK=1\n{line}\n")


def test_the_environment_comes_before_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "env").write_text("KEY=from-file\n")
    monkeypatch.delenv("KEY", raising=False)
    envfile.hold(tmp_path / "env")
    assert envfile.get("KEY") == "from-file" and envfile.get("MISSING") == ""
    monkeypatch.setenv("KEY", "from-environment")
    assert envfile.get("KEY") == "from-environment"


def test_the_key_and_the_token_are_read_from_the_file_and_never_exported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("MODEL_KEY", identity.TOKEN_ENV):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "env").write_text(f"MODEL_KEY=k-1\n{identity.TOKEN_ENV}=t-1\n")
    envfile.hold(tmp_path / "env")
    assert config.Provider(api_key_env="MODEL_KEY").key() == "k-1"
    assert identity.from_home(tmp_path, "bot").token() == "t-1"
    assert "MODEL_KEY" not in os.environ and identity.TOKEN_ENV not in os.environ

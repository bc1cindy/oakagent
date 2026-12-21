import io
import json
import stat
from pathlib import Path

import pytest

import stages
from oakagent import cli
from oakagent.basis import disk, errors
from oakagent.basis.agents import claude
from oakagent.config import load
from oakagent.runtimes import daemon
from oakagent.setup import secret

VALUE = "sk-synthetic-0123456789abcdef"


@pytest.fixture
def home(tmp_path: Path) -> Path:
    where = tmp_path / "oakhome"
    where.mkdir()
    disk.write(where / "config.json", stages.MINIMAL)
    return where


def setting(
    home: Path, name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict]:
    monkeypatch.setattr("sys.stdin", io.StringIO(VALUE + "\n"))
    code = cli.main(["--home", str(home), "secret", "set", name])
    captured = capsys.readouterr()
    assert VALUE not in captured.out + captured.err
    return code, json.loads(captured.out)


def test_the_model_key_goes_to_a_secret_file_the_config_then_names(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ACME_MODEL_KEY", raising=False)
    code, printed = setting(home, "model-key", monkeypatch, capsys)
    assert code == 0
    change = printed.pop("config")
    assert printed == {
        "schema_version": 1,
        "name": "model-key",
        "path": str(home / "model-key"),
        "replaced": False,
    }
    assert change["key"] == "agents.provider.api_key_file" and change["new"] == "model-key"
    assert change["recipe_changes"] is False and (home / change["backup"]).exists()
    assert (home / "model-key").read_text() == VALUE + "\n"
    assert stat.S_IMODE((home / "model-key").stat().st_mode) == 0o600
    assert daemon.load(home).agents.provider.key() == VALUE
    code, printed = setting(home, "model-key", monkeypatch, capsys)
    assert code == 0 and printed["replaced"] is True and printed["config"] is None
    for path in home.iterdir():
        assert path.name == "model-key" or VALUE not in path.read_text()


def test_a_configured_file_is_written_where_the_config_says(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = home / "keys" / "claude"
    raw = {**stages.MINIMAL, "crosscheck": {"claude_token_file": str(target)}}
    disk.write(home / "config.json", raw)
    code, printed = setting(home, "claude-token", monkeypatch, capsys)
    assert (code, printed["path"], printed["config"]) == (0, str(target), None)
    assert target.read_text() == VALUE + "\n"
    assert not list(home.glob("config.json.bak-*"))


@pytest.mark.parametrize("named", [None, "keys/claude"])
def test_the_claude_token_is_written_where_the_crosscheck_reads_it(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    named: str | None,
) -> None:
    if named:
        disk.write(
            home / "config.json", {**stages.MINIMAL, "crosscheck": {"claude_token_file": named}}
        )
    monkeypatch.chdir(tmp_path)
    code, printed = setting(home, "claude-token", monkeypatch, capsys)
    assert code == 0
    assert load(home / "config.json").crosscheck.claude_token_file == (named or "claude-token")
    held = daemon.load(home).crosscheck
    assert held.claude_token_file == printed["path"]
    assert claude.Claude(held).token() == VALUE


def test_the_github_token_needs_no_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, printed = setting(tmp_path, "github-token", monkeypatch, capsys)
    assert (code, printed["path"], printed["config"]) == (0, str(tmp_path / "github-token"), None)
    assert not (tmp_path / "config.json").exists()


def test_an_unknown_name_is_refused_as_json(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, printed = setting(home, "aws-key", monkeypatch, capsys)
    assert code == 1 and printed["schema_version"] == 1
    assert "unknown secret 'aws-key'" in printed["error"]
    assert sorted(p.name for p in home.iterdir()) == ["config.json"]


def test_the_value_is_never_an_argument(home: Path) -> None:
    assert cli.main(["--home", str(home), "secret", "set", "model-key", VALUE]) == 2
    assert not (home / "model-key").exists()


@pytest.mark.parametrize(
    ("given", "kept"), [("v\n", "v"), ("v\r\n", "v"), ("v", "v"), ("v \n", "v ")]
)
def test_one_trailing_newline_is_dropped(given: str, kept: str) -> None:
    assert secret.read(io.StringIO(given)) == kept


@pytest.mark.parametrize("given", ["", "\n", "a\nb\n", "a\n\n"])
def test_an_empty_or_multiline_value_is_refused(given: str) -> None:
    with pytest.raises(errors.ConfigError, match="standard input"):
        secret.read(io.StringIO(given))

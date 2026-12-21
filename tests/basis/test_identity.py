import pytest

from fake_github import FakeGitHub
from oakagent.basis import disk, errors, identity
from oakagent.snapshot import Snapshot

SNAP = Snapshot("acme/widget", 1, "head", "base", "main")


def test_verify_mismatch_names_both():
    api = FakeGitHub(SNAP)
    api.user = "mallory"
    with pytest.raises(errors.Error, match=r"mallory.*reviewer-bot"):
        identity.verify(identity.Token("reviewer-bot", "x"), api)


def test_verify_accepts_the_configured_login():
    api = FakeGitHub(SNAP)
    identity.verify(identity.Token("reviewer-bot", "x"), api)


def test_token_from_env_overrides_file(tmp_path, monkeypatch):
    (tmp_path / "github-token").write_text("from-file\n")
    monkeypatch.setenv("OAKAGENT_GITHUB_TOKEN", "from-env")
    assert identity.from_home(tmp_path, "reviewer-bot").token() == "from-env"


def test_token_file_is_stripped(tmp_path, monkeypatch):
    monkeypatch.delenv("OAKAGENT_GITHUB_TOKEN", raising=False)
    (tmp_path / "github-token").write_text("  from-file \n")
    token = identity.from_home(tmp_path, "reviewer-bot")
    assert (token.login, token.token()) == ("reviewer-bot", "from-file")


def test_missing_token_names_both_sources(tmp_path, monkeypatch):
    monkeypatch.delenv("OAKAGENT_GITHUB_TOKEN", raising=False)
    with pytest.raises(errors.ConfigError) as error:
        identity.from_home(tmp_path, "reviewer-bot")
    assert "OAKAGENT_GITHUB_TOKEN" in str(error.value)
    assert str(tmp_path / "github-token") in str(error.value)


def test_is_self_compares_login():
    me = identity.Token("reviewer-bot", "x")
    assert identity.is_self({"user": {"login": "reviewer-bot"}}, me)
    assert not identity.is_self({"user": {"login": "alice"}}, me)
    assert not identity.is_self({"user": None}, me)


def test_unreadable_token_file_is_a_config_error(tmp_path, monkeypatch):
    monkeypatch.delenv("OAKAGENT_GITHUB_TOKEN", raising=False)
    (tmp_path / "github-token").mkdir()
    with pytest.raises(errors.ConfigError):
        identity.from_home(tmp_path, "reviewer-bot")


def test_token_secret_is_not_in_repr():
    assert "hunter2" not in repr(identity.Token("reviewer-bot", "hunter2"))


def test_a_token_file_others_may_read_is_warned_about(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("OAKAGENT_GITHUB_TOKEN", raising=False)
    path = tmp_path / "github-token"
    path.write_text("from-file\n")
    path.chmod(0o640)
    identity.from_home(tmp_path, "reviewer-bot")
    assert f"chmod 600 {path}" in capsys.readouterr().err
    path.chmod(0o600)
    identity.from_home(tmp_path, "reviewer-bot")
    assert "chmod" not in capsys.readouterr().err


def test_a_token_file_with_the_mode_a_shared_home_gives_it_is_not_warned_of(
    tmp_path, monkeypatch, capsys
):
    """Under a default ACL `secret set` writes the file 0640, and 0600 would zero the ACL's
    mask, so the warning neither fires for that mode nor asks for 0600."""
    monkeypatch.delenv("OAKAGENT_GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(disk, "acl", lambda path, default=False: True)
    path = tmp_path / "github-token"
    # As `secret set` and `connect github` write it.
    disk.replace(path, b"from-file\n", secret=True)
    assert path.stat().st_mode & 0o777 == 0o640
    identity.from_home(tmp_path, "reviewer-bot")
    assert "chmod" not in capsys.readouterr().err
    path.chmod(0o644)
    identity.from_home(tmp_path, "reviewer-bot")
    assert f"chmod 640 {path}" in capsys.readouterr().err


def test_a_token_in_the_environment_that_hides_the_file_s_is_told(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OAKAGENT_GITHUB_TOKEN", "from-env")
    (tmp_path / "github-token").write_text("renewed\n")
    (tmp_path / "github-token").chmod(0o600)
    assert identity.from_home(tmp_path, "reviewer-bot").token() == "from-env"
    said = capsys.readouterr().err
    assert "used instead of the different token" in said
    assert "from-env" not in said and "renewed" not in said
    (tmp_path / "github-token").write_text("from-env\n")
    identity.from_home(tmp_path, "reviewer-bot")
    assert "used instead" not in capsys.readouterr().err

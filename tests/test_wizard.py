import json
import stat
from pathlib import Path
from typing import cast

import pytest

import oakagent
from fake_github import FakeGitHub
from oakagent import config
from oakagent.basis import config as coreconfig
from oakagent.basis import disk, errors, github, identity
from oakagent.runtimes import configured
from oakagent.setup import wizard
from oakagent.snapshot import Snapshot

SNAP = Snapshot("acme/widget", 1, "head", "base", "main")
SECRET = "sk-test-0123456789"


class Script:
    def __init__(self, answers: dict[str, str]):
        self.answers = answers
        self.asked: list[str] = []

    def __call__(self, question: str, default: str) -> str:
        self.asked.append(question)
        for part, answer in self.answers.items():
            if part in question:
                return answer
        return default


def run(home: Path, ask: Script, token: str = "", **kwargs):
    return wizard.run(home, ask=ask, secret=lambda question, default: token, **kwargs)


def answers(**extra: str) -> dict[str, str]:
    base = {
        "GitHub owner": "acme",
        "Bot login": "reviewer-bot",
        "Model id for review": "test/model-a",
        "Model id for verification": "test/model-b",
    }
    return base | extra


def connecting(api: FakeGitHub):
    return lambda token, url: api


@pytest.fixture(autouse=True)
def no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(identity.TOKEN_ENV, raising=False)


def test_init_writes_valid_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = run(tmp_path, Script(answers()), connect=connecting(FakeGitHub(SNAP)))
    settings = config.load(path)
    assert settings.identity.login == "reviewer-bot"
    assert settings.github.owner == "acme"
    assert settings.models.review == "test/model-a"
    assert settings.agents.provider.api_key_env == "ANTHROPIC_API_KEY"
    assert settings.mode is config.Mode.DRY
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    out = capsys.readouterr().out
    assert f"oakagent --home {tmp_path} --dry run-one acme/<repo> <pr>" in out
    assert f"oakagent --home {tmp_path} service install" in out


def test_openai_compatible_asks_the_base_url(tmp_path: Path) -> None:
    ask = Script(
        answers(Provider="openai-compatible", **{"Base URL": "https://models.example.com/v1"})
    )
    provider = config.load(run(tmp_path, ask)).agents.provider
    assert provider.base_url == "https://models.example.com/v1"
    assert provider.api_key_env == "OAKAGENT_MODEL_KEY"
    assert provider.npm == "@ai-sdk/openai-compatible"


def test_a_local_server_may_use_plain_http(tmp_path: Path) -> None:
    ask = Script(answers(Provider="openai-compatible", **{"Base URL": "http://localhost:11434/v1"}))
    assert config.load(run(tmp_path, ask)).agents.provider.base_url == "http://localhost:11434/v1"


def test_a_remote_plain_http_url_writes_nothing(tmp_path: Path) -> None:
    given = {"provider": "openai-compatible", "base_url": "http://models.example.com/v1"}
    with pytest.raises(errors.ConfigError, match="https, or http only on a loopback host"):
        run(tmp_path, Script(answers()), given=given)
    assert not (tmp_path / "config.json").exists()


def test_init_leaves_the_hosts_a_session_reaches_to_the_documented_default(tmp_path: Path) -> None:
    path = run(tmp_path, Script(answers()), connect=connecting(FakeGitHub(SNAP)))
    assert "egress" not in json.loads(path.read_text())
    assert config.load(path).egress.allow == coreconfig.HOSTS
    shown = (Path(__file__).parent.parent / "docs/configuration.md").read_text()
    block = shown.split('```json\n"egress": ', 1)[1].split("```", 1)[0]
    assert tuple(json.loads(block)["allow"]) == coreconfig.HOSTS


def test_init_never_writes_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    ask = Script(answers())
    path = run(tmp_path, ask)
    assert SECRET not in path.read_text()
    keys = [q for q in ask.asked if "model key" in q.lower()]
    assert keys == ["Environment variable that holds the model key"]
    assert "ANTHROPIC_API_KEY" in path.read_text()


def test_init_refuses_existing_config_without_confirmation(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text("{}")
    with pytest.raises(errors.ConfigError, match="nothing was changed"):
        run(tmp_path, Script(answers()))
    assert (tmp_path / "config.json").read_text() == "{}"


def test_init_overwrites_after_confirmation_and_keeps_a_copy(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text('{"tuned": 1}')
    ask = Script(answers(Overwrite="yes"))
    config.load(run(tmp_path, ask))
    (kept,) = tmp_path.glob("config.json.bak-*")
    assert kept.read_text() == '{"tuned": 1}'


class Corrected(Script):
    """Answers each question with the first of its answers, then with the next each time it is
    asked again."""

    def __init__(self, tries: dict[str, list[str]]):
        super().__init__(answers())
        self.tries = tries

    def __call__(self, question: str, default: str) -> str:
        for part, left in self.tries.items():
            if part in question and left:
                self.asked.append(question)
                return left.pop(0)
        return super().__call__(question, default)


def test_a_bad_answer_is_asked_again_and_keeps_the_others(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ask = Corrected(
        {
            "GitHub owner": ["", "https://github.com/acme", "acme/widget", "@acme"],
            "Bot login": ["bad--login", "oak[bot]", "@oak"],
            "Provider": ["antropic", "Anthropic"],
            "Daily token cap": ["5M", "5000000"],
        }
    )
    settings = config.load(run(tmp_path, ask, "ghp_test_token"))
    assert (settings.github.owner, settings.identity.login) == ("acme", "oak")
    assert settings.agents.provider.id == "anthropic"
    assert settings.limits.max_tokens_per_day == 5_000_000
    assert (tmp_path / "github-token").read_text().strip() == "ghp_test_token"
    out = capsys.readouterr().out
    assert "needs an answer (--owner)" in out
    assert "not a GitHub account name: 'acme/widget'" in out
    assert "unknown provider 'antropic'" in out


@pytest.mark.parametrize("name", ["a", "a" * 39, "acme-inc", "0x-9", "mona_acme"])
def test_an_account_name_is_taken_with_or_without_its_at_sign(name: str) -> None:
    assert wizard._account(name) == wizard._account(f"@{name}") == name


@pytest.mark.parametrize(
    "name", ["", "@", "a" * 40, "-a", "a-", "a--b", "a b", "a.b", "a/b", "@@a", "a[bot]", "acme\n"]
)
def test_what_github_would_not_name_an_account_is_refused(name: str) -> None:
    with pytest.raises(errors.ConfigError, match="not a GitHub account name"):
        wizard._account(name)


def test_a_flag_that_names_no_account_writes_nothing(tmp_path: Path) -> None:
    given = {"owner": "acme[bot]", "login": "bot"}
    with pytest.raises(errors.ConfigError, match="not a GitHub account name"):
        wizard.run(tmp_path, given=given, yes=True)
    assert not (tmp_path / "config.json").exists()


def test_pasted_token_goes_to_a_private_file_not_the_config(tmp_path: Path) -> None:
    ask = Script(answers())
    path = run(tmp_path, ask, "ghp_test_token", connect=connecting(FakeGitHub(SNAP)))
    file = tmp_path / "github-token"
    assert file.read_text().strip() == "ghp_test_token"
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert "ghp_test_token" not in path.read_text()


def test_secrets_under_a_default_acl_are_read_never_written_by_its_accounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(disk, "acl", lambda path, default=False: default)
    path = run(tmp_path, Script(answers()), "ghp_test_token", connect=connecting(FakeGitHub(SNAP)))
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert stat.S_IMODE((tmp_path / "github-token").stat().st_mode) == 0o640
    wizard.set_mode(tmp_path, "dry")
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_verify_mismatch_is_reported_not_fatal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api = FakeGitHub(SNAP)
    api.user = "mallory"
    ask = Script(answers())
    run(tmp_path, ask, "ghp_test_token", connect=connecting(api))
    out = capsys.readouterr().out
    assert "mallory" in out and "reviewer-bot" in out
    assert "--dry run-one" in out


def test_network_error_is_reported_not_fatal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class Offline:
        def get(self, path: str):
            raise OSError("no route")

    ask = Script(answers())
    run(tmp_path, ask, "ghp_test_token", connect=lambda token, url: Offline())  # type: ignore[arg-type,return-value]
    assert "network error" in capsys.readouterr().out


def test_missing_token_skips_the_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run(tmp_path, Script(answers()))
    assert "not checked" in capsys.readouterr().out


def test_unknown_provider_writes_nothing(tmp_path: Path) -> None:
    given = {"provider": "other"}
    ask = Script(answers())
    with pytest.raises(errors.ConfigError, match="unknown provider 'other'"):
        run(tmp_path, ask, given=given)
    assert ask.asked == []
    with pytest.raises(errors.ConfigError, match="unknown provider 'other'"):
        run(tmp_path, ask, given=given, yes=True)
    assert not (tmp_path / "config.json").exists()


@pytest.mark.parametrize("name", list(wizard.PROVIDERS))
def test_every_provider_gets_an_https_base_url(tmp_path: Path, name: str) -> None:
    ask = Script(answers(Provider=name, **{"Base URL": "https://models.example.com/v1"}))
    provider = config.load(run(tmp_path, ask)).agents.provider
    assert provider.base_url.startswith("https://")


def test_the_token_is_asked_through_the_hidden_prompt(tmp_path: Path) -> None:
    ask = Script(answers())
    hidden_asked: list[str] = []

    def secret(question: str, default: str) -> str:
        hidden_asked.append(question)
        return "ghp_test_token"

    wizard.run(tmp_path, ask=ask, secret=secret)
    assert len(hidden_asked) == 1 and not any("GitHub token" in q for q in ask.asked)


def test_the_key_variable_is_upper_cased_and_falls_back_to_the_default(tmp_path: Path) -> None:
    ask = Script(answers(**{"Environment variable": "my_key"}))
    assert config.load(run(tmp_path, ask)).agents.provider.api_key_env == "MY_KEY"
    other = tmp_path / "other"
    ask = Script(answers(**{"Environment variable": "  "}))
    provider = config.load(run(other, ask)).agents.provider
    assert provider.api_key_env == "ANTHROPIC_API_KEY"


def test_init_connects_as_oakagent() -> None:
    client = cast(github.GitHub, wizard._connect(identity.Token("bot", "secret"), "https://x"))
    assert client.user_agent == f"oakagent/{oakagent.__version__}"


def test_yes_takes_the_anthropic_defaults_with_one_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ask = Script({})
    path = wizard.run(
        tmp_path,
        given={"owner": "acme", "login": "reviewer-bot"},
        yes=True,
        ask=ask,
        secret=lambda question, default: pytest.fail("asked for the token"),
    )
    settings = config.load(path)
    assert ask.asked == []
    assert settings.models.review == wizard.ANTHROPIC_MODELS["review"]
    assert settings.models.verify == wizard.ANTHROPIC_MODELS["verify"]
    assert settings.agents.provider.api_key_env == "ANTHROPIC_API_KEY"
    assert settings.mode is config.Mode.DRY
    assert settings.limits.max_tokens_per_day == wizard.DAILY_TOKENS
    out = capsys.readouterr().out
    assert identity.TOKEN_ENV in out and "set ANTHROPIC_API_KEY" in out
    assert (
        f"oakagent --home {tmp_path} --dry run-one acme/<repo> <pr>" in out
        and f"oakagent --home {tmp_path} mode live" in out
    )
    # The steps it prints lead to live mode in their order.
    assert out.index("docs/capsem.md") < out.index("mode live")
    configured.assign(tmp_path, "sandbox.capsem_image", "oak", recipe_ok=False)
    wizard.set_mode(tmp_path, "live")
    assert config.load(path).mode is config.Mode.LIVE


@pytest.mark.parametrize("missing", ["owner", "login"])
def test_yes_needs_the_answers_without_a_default(tmp_path: Path, missing: str) -> None:
    given = {"owner": "acme", "login": "bot"}
    del given[missing]
    with pytest.raises(errors.ConfigError, match=f"--yes also needs --{missing}$"):
        wizard.run(tmp_path, given=given, yes=True)
    assert not (tmp_path / "config.json").exists()


def test_another_provider_under_yes_needs_its_models(tmp_path: Path) -> None:
    given = {"owner": "acme", "login": "bot", "provider": "openai"}
    with pytest.raises(errors.ConfigError, match="--yes also needs --review, --verify"):
        wizard.run(tmp_path, given=given, yes=True)
    given |= {"review": "m-a", "verify": "m-b", "key_env": "my_key"}
    settings = config.load(wizard.run(tmp_path, given=given, yes=True))
    assert settings.models.review == "m-a"
    assert settings.agents.provider.api_key_env == "MY_KEY"


def test_flags_answer_their_questions(tmp_path: Path) -> None:
    ask = Script(answers())
    given = {"owner": "elsewhere", "sandbox": "auto"}
    settings = config.load(wizard.run(tmp_path, given=given, ask=ask, secret=lambda q, d: ""))
    assert settings.github.owner == "elsewhere"
    assert not any("GitHub owner" in q or "Sandbox" in q for q in ask.asked)


def test_init_asks_for_a_daily_token_cap(tmp_path: Path) -> None:
    ask = Script(answers(**{"Daily token cap": "5000000"}))
    assert config.load(run(tmp_path, ask)).limits.max_tokens_per_day == 5_000_000


def test_a_token_cap_that_is_no_number_writes_nothing(tmp_path: Path) -> None:
    with pytest.raises(errors.ConfigError, match="whole number: 5M"):
        run(tmp_path, Script(answers()), given={"max_tokens_per_day": "5M"})
    assert not (tmp_path / "config.json").exists()


def test_anthropic_offers_default_models(tmp_path: Path) -> None:
    ask = Script({"GitHub owner": "acme", "Bot login": "bot"})
    settings = config.load(run(tmp_path, ask))
    assert settings.models.review == wizard.ANTHROPIC_MODELS["review"]


def test_yes_never_overwrites(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text("{}")
    with pytest.raises(errors.ConfigError, match="nothing was changed"):
        wizard.run(tmp_path, given={"owner": "acme", "login": "bot"}, yes=True)
    assert (tmp_path / "config.json").read_text() == "{}"


def test_live_waits_for_the_image_other_people_s_code_runs_in(tmp_path: Path) -> None:
    path = run(tmp_path, Script(answers()))
    with pytest.raises(errors.ConfigError, match=r"live mode needs sandbox\.capsem_image"):
        wizard.set_mode(tmp_path, "live")
    assert config.load(path).mode is config.Mode.DRY
    disk.write(path, disk.read(path, None) | {"sandbox": {"capsem_image": "oak"}}, secret=True)
    wizard.set_mode(tmp_path, "live")
    assert config.load(path).mode is config.Mode.LIVE


def test_live_under_a_forced_dry_run_is_still_checked_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = run(tmp_path, Script(answers()))
    monkeypatch.setenv("OAKAGENT_DRY_RUN", "1")
    with pytest.raises(errors.ConfigError, match=r"live mode needs sandbox\.capsem_image"):
        wizard.set_mode(tmp_path, "live")
    assert disk.read(path)["mode"] == "dry"
    disk.write(path, disk.read(path) | {"sandbox": {"capsem_image": "oak"}}, secret=True)
    capsys.readouterr()
    wizard.set_mode(tmp_path, "live")
    assert disk.read(path)["mode"] == "live"
    assert "OAKAGENT_DRY_RUN=1 is set, so a run stays dry" in capsys.readouterr().out


def test_mode_names_a_config_that_is_not_json(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text("{not json")
    with pytest.raises(errors.ConfigError, match="invalid JSON in"):
        wizard.set_mode(tmp_path, "live")


def test_mode_switches_and_keeps_the_rest(tmp_path: Path) -> None:
    path = run(tmp_path, Script(answers()))
    disk.write(path, disk.read(path, None) | {"sandbox": {"capsem_image": "oak"}}, secret=True)
    wizard.set_mode(tmp_path, "live")
    settings = config.load(path)
    assert settings.mode is config.Mode.LIVE and settings.github.owner == "acme"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(errors.ConfigError):
        wizard.set_mode(tmp_path, "loud")
    assert config.load(path).mode is config.Mode.LIVE


def test_a_closed_standard_input_names_the_terminal_it_lacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def closed(*args: object) -> str:
        raise EOFError

    monkeypatch.delenv(identity.TOKEN_ENV, raising=False)
    monkeypatch.setattr("builtins.input", closed)
    monkeypatch.setattr("getpass.getpass", closed)
    with pytest.raises(errors.ConfigError, match="no terminal to ask on: pass --yes"):
        wizard.run(tmp_path, given={})
    assert wizard.hidden("GitHub token", "") == ""
    assert wizard.prompt("Provider", "anthropic") == "anthropic"


def test_yes_names_every_missing_flag_at_once(tmp_path: Path) -> None:
    given = {"provider": "openai-compatible"}
    flags = "--owner, --login, --base-url, --review, --verify"
    with pytest.raises(errors.ConfigError, match=f"--yes also needs {flags}$"):
        wizard.run(tmp_path, given=given, yes=True)


def test_mode_without_one_prints_the_mode_the_home_has(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wizard.run(tmp_path, given={"owner": "acme", "login": "bot"}, yes=True)
    capsys.readouterr()
    wizard.set_mode(tmp_path, None)
    assert capsys.readouterr().out.startswith("mode: dry (")


def test_the_token_page_is_filled_in_for_the_owner() -> None:
    base = (
        "https://github.com/settings/personal-access-tokens/new?name=oakagent"
        "&description=Reviews%20pull%20requests%20with%20oakagent&target_name=acme"
        "&expires_in=90&metadata=read&contents=read&pull_requests=write"
    )
    assert wizard.token_url("acme") == base
    assert wizard.token_url("acme", chat=True) == base + "&issues=write&discussions=write"


def test_init_shows_the_token_page_when_it_asks_and_the_key_page(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(tmp_path, Script(answers(Provider="openai")))
    out = capsys.readouterr().out
    assert f"Create the bot's token here: {wizard.token_url('acme')}" in out
    assert "create a model key at https://platform.openai.com/api-keys" in out


def test_openrouter_fills_in_its_url_and_key_page(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    provider = config.load(run(tmp_path, Script(answers(Provider="openrouter")))).agents.provider
    assert (provider.id, provider.npm, provider.base_url, provider.api_key_env) == (
        "openrouter",
        "@ai-sdk/openai-compatible",
        "https://openrouter.ai/api/v1",
        "OPENROUTER_API_KEY",
    )
    out = capsys.readouterr().out
    assert "create a model key at https://openrouter.ai/settings/keys" in out
    assert "connect openrouter" in out


def test_init_json_prints_the_home_the_config_and_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from oakagent import cli
    from oakagent.runtimes import provider
    from oakagent.setup import checkup

    home = tmp_path / "home"
    monkeypatch.setattr(checkup, "connect", lambda token, api: FakeGitHub(SNAP))
    monkeypatch.setattr(provider, "fetch", lambda url, headers: pytest.fail("no key, no call"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    given = ["--home", str(home), "init", "--yes", "--owner", "acme", "--login", "reviewer-bot"]
    assert cli.main([*given, "--json"]) == 0
    captured = capsys.readouterr()
    printed = json.loads(captured.out)
    assert printed["schema_version"] == 1
    assert (printed["home"], printed["config"]) == (str(home), str(home / "config.json"))
    check = {i["item"]: i for i in printed["check"]}
    assert check["github-token"]["ok"] is False
    assert wizard.token_url("acme") in check["github-token"]["fix"]
    assert "https://console.anthropic.com/settings/keys" in check["provider"]["fix"]
    assert "config written" in captured.err
    assert cli.main([*given, "--json"]) == 1
    assert "exists" in json.loads(capsys.readouterr().out)["error"]

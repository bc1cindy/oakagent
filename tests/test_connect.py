import http.client
import io
import json
import logging
import stat
import threading
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

import stages
from oakagent import cli, config
from oakagent.basis import disk, errors, identity
from oakagent.runtimes import daemon
from oakagent.setup import checkup, connect, wizard
from test_checkup import Hub

KEY = "sk-or-v1-synthetic0123456789abcdef"
ANTHROPIC = {
    "id": "anthropic",
    "npm": "@ai-sdk/anthropic",
    "base_url": "https://api.anthropic.com/v1",
    "api_key_env": "ANTHROPIC_API_KEY",
}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    where = tmp_path / "oakhome"
    where.mkdir()
    disk.write(where / "config.json", stages.MINIMAL)
    return where


class Router:
    """OpenRouter's exchange endpoint, answering `key` and keeping what it was sent."""

    def __init__(self, status: int = 200, body: Any = None) -> None:
        self.status, self.body = status, {"key": KEY} if body is None else body
        self.sent: list[tuple[str, Mapping[str, Any]]] = []

    def __call__(self, url: str, body: Mapping[str, Any]) -> tuple[int, Any]:
        self.sent.append((url, dict(body)))
        return self.status, self.body


def visit(port: int, query: Mapping[str, str], path: str = "/callback") -> int:
    """Sends the GET a browser sends back to the callback and returns the status it got."""
    held = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        held.request("GET", f"{path}?{urllib.parse.urlencode(query)}")
        return held.getresponse().status
    finally:
        held.close()


class Browser:
    """A browser that comes back from OpenRouter's page with `code`, and `state` when given in
    place of the page's own."""

    def __init__(self, code: str = "c0de", state: str | None = None) -> None:
        self.code, self.state = code, state
        self.opened: list[str] = []
        self.statuses: list[int] = []

    def __call__(self, url: str) -> bool:
        self.opened.append(url)
        query = {
            k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()
        }
        port = urllib.parse.urlsplit(query["callback_url"]).port
        assert port
        state = self.state or query["state"]
        sent = {"code": self.code, "state": state}
        threading.Thread(
            target=lambda: self.statuses.append(visit(port, sent)), daemon=True
        ).start()
        return True


def test_the_challenge_is_rfc_7636s_s256_example() -> None:
    held = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert connect.challenge(held) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_a_verifier_is_long_and_unreserved() -> None:
    made = {connect.verifier() for _ in range(20)}
    assert len(made) == 20
    unreserved = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
    assert all(43 <= len(v) <= 128 and set(v) <= unreserved for v in made)


def test_the_auth_page_asks_for_a_labelled_key_sent_to_the_callback() -> None:
    url = connect.auth_url(4321, "chal", "st", 2.5)
    split = urllib.parse.urlsplit(url)
    assert f"{split.scheme}://{split.netloc}{split.path}" == "https://openrouter.ai/auth"
    assert dict(urllib.parse.parse_qsl(split.query)) == {
        "callback_url": "http://localhost:4321/callback",
        "code_challenge": "chal",
        "code_challenge_method": "S256",
        "state": "st",
        "key_label": "oakagent",
        "limit": "2.5",
    }
    assert "limit" not in connect.auth_url(4321, "chal", "st")


def test_the_callback_takes_only_the_expected_state() -> None:
    statuses: list[int] = []

    def browse(port: int) -> None:
        statuses.append(visit(port, {"code": "c0de"}, path="/favicon.ico"))
        statuses.append(visit(port, {"code": "forged", "state": "other"}))
        statuses.append(visit(port, {"code": "c0de", "state": "expected"}))

    with connect.Callback("expected") as callback:
        sender = threading.Thread(target=browse, args=(callback.port,), daemon=True)
        sender.start()
        assert callback.wait(10) == "c0de"
    sender.join(5)
    assert statuses == [404, 400, 200]


def test_a_wrong_state_alone_times_out() -> None:
    statuses: list[int] = []
    with connect.Callback("expected") as callback:
        sent = {"code": "forged", "state": "other"}
        sender = threading.Thread(target=lambda: statuses.append(visit(callback.port, sent)))
        sender.start()
        with pytest.raises(errors.ConfigError, match="within 1 seconds"):
            callback.wait(1)
    sender.join(5)
    assert statuses == [400]


def test_the_exchange_sends_the_code_and_verifier_and_returns_the_key() -> None:
    router = Router()
    assert connect.exchange("c0de", "verif", router) == KEY
    assert router.sent == [
        (
            "https://openrouter.ai/api/v1/auth/keys",
            {"code": "c0de", "code_verifier": "verif", "code_challenge_method": "S256"},
        )
    ]


@pytest.mark.parametrize("router", [Router(403, {"error": "bad code"}), Router(200, {})])
def test_a_refused_exchange_raises_without_a_key(router: Router) -> None:
    with pytest.raises(errors.ProviderError, match="did not exchange"):
        connect.exchange("c0de", "verif", router)


def connecting(
    home: Path,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    router: Router,
    stdin: str = "",
) -> tuple[int, dict[str, Any]]:
    monkeypatch.setattr(connect, "post", router)
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    with caplog.at_level(logging.DEBUG):
        code = cli.main(["--home", str(home), "connect", "openrouter", "--json", *argv])
    captured = capsys.readouterr()
    assert KEY not in captured.out + captured.err + caplog.text
    for path in home.iterdir():
        assert path.name == "model-key" or KEY not in path.read_text()
    return code, json.loads(captured.out)


def test_connect_stores_the_key_and_makes_openrouter_the_provider(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    browser = Browser()
    monkeypatch.setattr("webbrowser.open", browser)
    router = Router()
    code, printed = connecting(home, ["--limit", "5"], monkeypatch, capsys, caplog, router)
    assert code == 0
    change = printed.pop("config")
    assert printed == {
        "schema_version": 1,
        "provider": "openrouter",
        "base_url": "https://openrouter.ai/api/v1",
        "key_file": str(home / "model-key"),
    }
    assert change["key"] == "agents.provider" and (home / change["backup"]).exists()
    assert browser.statuses == [200]
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(browser.opened[0]).query))
    assert query["limit"] == "5" and query["key_label"] == "oakagent"
    verifier = router.sent[0][1]["code_verifier"]
    assert connect.challenge(verifier) == query["code_challenge"]
    assert router.sent[0][1]["code"] == "c0de"
    given = daemon.load(home).agents.provider
    assert (given.id, given.npm, given.base_url) == (
        "openrouter",
        "@ai-sdk/openai-compatible",
        "https://openrouter.ai/api/v1",
    )
    assert given.key() == KEY


def test_without_a_browser_connect_prints_the_link_and_times_out(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(errors.ConfigError, match="no code back"):
        connect.openrouter(home, browse=None, timeout=0.2)
    assert "https://openrouter.ai/auth?" in capsys.readouterr().out
    assert not (home / "model-key").exists()


def test_exchange_mode_reads_the_verifier_from_stdin(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("webbrowser.open", Browser())
    router = Router()
    argv = ["--exchange", "c0de", "--verifier-stdin"]
    code, printed = connecting(home, argv, monkeypatch, capsys, caplog, router, "verif\n")
    assert code == 0 and printed["key_file"] == str(home / "model-key")
    assert router.sent[0][1] == {
        "code": "c0de",
        "code_verifier": "verif",
        "code_challenge_method": "S256",
    }
    assert (home / "model-key").read_text() == KEY + "\n"


def test_exchange_needs_the_verifier_flag(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    router = Router()
    code, printed = connecting(home, ["--exchange", "c0de"], monkeypatch, capsys, caplog, router)
    assert code == 1 and "must be used together" in printed["error"] and router.sent == []


def test_another_provider_is_kept_unless_replaced(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    disk.write(home / "config.json", stages.MINIMAL | {"agents": {"provider": ANTHROPIC}})
    browser = Browser()
    monkeypatch.setattr("webbrowser.open", browser)
    router = Router()
    code, printed = connecting(home, [], monkeypatch, capsys, caplog, router)
    assert code == 1 and "--replace" in printed["error"] and printed["code"] == "replace"
    assert browser.opened == [] and router.sent == []
    assert daemon.load(home).agents.provider.id == "anthropic"
    code, printed = connecting(home, ["--replace"], monkeypatch, capsys, caplog, router)
    assert code == 0 and printed["config"]["old"]["id"] == "anthropic"
    given = daemon.load(home).agents.provider
    assert (given.id, given.api_key_env, given.key()) == ("openrouter", "OPENROUTER_API_KEY", KEY)


def test_a_provider_already_on_openrouter_keeps_its_settings(home: Path) -> None:
    held = {
        "id": "router",
        "npm": "@ai-sdk/openai-compatible",
        "base_url": "https://openrouter.ai/api/v1/",
        "api_key_env": "ROUTER_KEY",
        "api_key_file": "router-key",
        "options": {"headers": {"X-Title": "oakagent"}},
    }
    disk.write(home / "config.json", stages.MINIMAL | {"agents": {"provider": held}})
    found = connect.exchanged(home, "c0de", "verif", send=Router())
    assert found["config"]["new"]["base_url"] == "https://openrouter.ai/api/v1"
    assert found["key_file"] == str(home / "router-key")
    given = daemon.load(home).agents.provider
    assert (given.id, given.api_key_env, dict(given.options)) == (
        "router",
        "ROUTER_KEY",
        held["options"],
    )
    again = connect.exchanged(home, "c0de", "verif", send=Router())
    assert again["config"] is None


@pytest.mark.parametrize(("run", "chat"), [("off", False), ("dry", True), ("live", True)])
def test_the_token_page_asks_for_the_chats_permissions_only_with_the_chat_on(
    run: str, chat: bool
) -> None:
    settings = config.parse(stages.MINIMAL | {"chat": {"run": run}})
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(connect.token_page(settings)).query))
    assert query["target_name"] == "acme" and query["pull_requests"] == "write"
    assert ("issues" in query and "discussions" in query) is chat


def test_a_token_pasted_on_a_terminal_is_read_without_echo(monkeypatch: pytest.MonkeyPatch) -> None:
    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("getpass.getpass", lambda prompt: "ghp_synthetic")
    assert connect.typed(Terminal()) == "ghp_synthetic"
    assert connect.typed(io.StringIO("ghp_piped\nignored\n")) == "ghp_piped"


def test_connect_github_saves_the_token_and_checks_it(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    token = "github_pat_synthetic0123456789"
    monkeypatch.delenv(identity.TOKEN_ENV, raising=False)
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    monkeypatch.setattr(checkup, "connect", lambda token, api: Hub())
    monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
    code = cli.main(["--home", str(home), "connect", "github", "--json"])
    captured = capsys.readouterr()
    assert token not in captured.out + captured.err
    printed = json.loads(captured.out)
    assert code == 0 and opened == [printed["url"]] == [wizard.token_url("acme")]
    assert printed["url"] in captured.err
    items = {i["item"]: i for i in printed["check"]}
    assert list(items) == ["github-token", "github-permissions", "github-repos"]
    assert items["github-token"] == {
        "item": "github-token",
        "ok": True,
        "detail": "the token belongs to reviewer-bot",
        "fix": None,
    }
    assert (home / "github-token").read_text() == token + "\n"
    assert stat.S_IMODE((home / "github-token").stat().st_mode) == 0o600


def test_connect_github_fails_when_github_refuses_the_token(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(identity.TOKEN_ENV, raising=False)
    monkeypatch.setattr(checkup, "connect", lambda token, api: Hub(user="someone-else"))
    monkeypatch.setattr("sys.stdin", io.StringIO("github_pat_other\n"))
    code = cli.main(["--home", str(home), "connect", "github", "--no-browser"])
    out = capsys.readouterr().out
    assert code == 1 and "FAIL github-token" in out and wizard.token_url("acme") in out

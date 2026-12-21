import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from oakagent import cli, config
from oakagent.basis import config as coreconfig
from oakagent.basis import disk, envfile, errors, github, identity
from oakagent.basis.sandbox import capsem
from oakagent.runtimes import provider
from oakagent.setup import checkup, service, units

RAW: dict[str, Any] = {
    "identity": {"login": "reviewer-bot"},
    "github": {"owner": "acme"},
    "models": {"review": "model-a", "verify": "model-b"},
    "agents": {
        "binary": "opencode",
        "provider": {
            "id": "acme",
            "npm": "@ai-sdk/openai-compatible",
            "base_url": "https://models.example/v1",
            "api_key_env": "ACME_KEY",
        },
    },
    "sandbox": {"capsem_image": "oak"},
}
WIDGET = {"full_name": "acme/widget", "owner": {"login": "acme"}, "private": False}


class Hub:
    """A read-only GitHub that answers what the check asks."""

    def __init__(self, user: str = "reviewer-bot", scopes: str | None = None):
        self.user, self.scopes = user, scopes
        self.repos: list[dict[str, Any]] = [WIDGET]
        self.refused: set[str] = set()

    def request(self, path: str, method: str = "GET", data: Any = None) -> Any:
        assert method == "GET"
        headers = {} if self.scopes is None else {"X-OAuth-Scopes": self.scopes}
        return self.get(path), headers

    def get(self, path: str) -> Any:
        if any(path.startswith(r) for r in self.refused):
            raise github.APIError(f"GitHub GET {path}: HTTP 403", status=403)
        if path == "/user":
            return {"login": self.user}
        if path.startswith("/repos/acme/widget/pulls"):
            return []
        raise AssertionError(path)

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        if path == "/orgs/acme/repos":
            return self.repos
        raise AssertionError(path)


def answering(status: int, body: Any = None) -> provider.Fetch:
    def fetch(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
        assert url == "https://models.example/v1/models"
        assert headers["Authorization"] == "Bearer model-secret"
        return status, body

    return fetch


LISTED = answering(200, {"data": [{"id": "model-a"}, {"id": "model-b"}]})


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    where = tmp_path / "home"
    where.mkdir()
    (where / "github-token").write_text("synthetic-token\n")
    monkeypatch.delenv(identity.TOKEN_ENV, raising=False)
    monkeypatch.setenv("ACME_KEY", "model-secret")
    monkeypatch.setattr(checkup.shutil, "which", lambda name, *a, **k: f"/bin/{name}")
    monkeypatch.setattr(capsem, "check", lambda options: None)
    return where


def checked(
    home: Path,
    raw: Mapping[str, Any] = RAW,
    hub: Hub | None = None,
    fetch: provider.Fetch = LISTED,
    services: Sequence[units.Unit] = (),
) -> dict[str, dict[str, Any]]:
    env = {"HOME": str(home.parent), "XDG_CONFIG_HOME": str(home.parent / "xdg")}
    items = checkup.run(
        home,
        config.parse(raw),
        connecting=lambda token, api: hub or Hub(),  # type: ignore[return-value]
        fetch=fetch,
        env=env,
        services=services,
    )
    for found in items:
        assert set(found) == {"item", "ok", "detail", "fix"}
        assert (found["fix"] is None) == (found["ok"] is not False), found
        assert "—" not in found["detail"] + (found["fix"] or "")
    return {found["item"]: found for found in items}


def test_a_ready_home_passes_all_but_the_warnings_and_the_service(home: Path) -> None:
    found = checked(home)
    assert list(found) == [
        *("github-token", "github-permissions", "github-repos", "provider"),
        *("model-review", "model-verify", "capsem", "opencode", "mode", "token-cap", "egress"),
        "service",
    ]
    assert all(found[name]["ok"] for name in list(found)[:-3])
    assert found["github-repos"]["detail"] == "sees 1 repositories of acme"
    assert found["mode"]["detail"] == "dry: reviews post nothing"
    assert not checkup.failed(list(found.values()))
    assert found["service"]["ok"] is None
    assert "service install` once dry reviews look right" in found["service"]["detail"]


def test_no_daily_token_cap_warns_without_failing(home: Path) -> None:
    found = checked(home)["token-cap"]
    assert found["ok"] is None
    assert f"`oakagent --home {home} config set limits.max_tokens_per_day" in found["detail"]
    capped = checked(home, {**RAW, "limits": {"max_tokens_per_day": 1000}})["token-cap"]
    assert capped["ok"] is True and "1000 tokens" in capped["detail"]


def test_the_check_counts_the_hosts_a_session_reaches(home: Path) -> None:
    found = checked(home)["egress"]
    assert found["ok"] is True and f"{len(coreconfig.HOSTS)} listed hosts" in found["detail"]
    listed = checked(home, {**RAW, "egress": {"allow": ["github.com"]}})["egress"]
    assert listed["ok"] is True and "1 listed hosts" in listed["detail"]


def test_without_a_token_the_github_items_wait_for_one(home: Path) -> None:
    (home / "github-token").unlink()
    found = checked(home)
    assert found["github-token"]["ok"] is False
    assert f"`oakagent --home {home} secret set github-token`" in found["github-token"]["fix"]
    assert found["github-permissions"]["ok"] is found["github-repos"]["ok"] is None


def test_a_token_of_another_account_is_refused(home: Path) -> None:
    found = checked(home, hub=Hub(user="someone-else"))
    assert found["github-token"]["ok"] is False
    assert "token belongs to someone-else" in found["github-token"]["detail"]


@pytest.mark.parametrize(
    ("scopes", "ok"), [("repo, gist", True), ("public_repo", True), ("gist", False), ("", False)]
)
def test_a_classic_token_needs_a_repository_scope(home: Path, scopes: str, ok: bool) -> None:
    found = checked(home, hub=Hub(scopes=scopes))["github-permissions"]
    assert found["ok"] is ok
    assert ok or "https://github.com/settings/tokens" in found["fix"]


def test_a_fine_grained_token_must_read_pull_requests(home: Path) -> None:
    hub = Hub()
    hub.refused.add("/repos/acme/widget/pulls")
    found = checked(home, hub=hub)["github-permissions"]
    assert found["ok"] is False and "Pull requests: read and write" in found["fix"]


def test_named_repositories_must_be_visible(home: Path) -> None:
    raw = {**RAW, "github": {"owner": "acme", "repos": ["acme/widget", "acme/hidden"]}}
    found = checked(home, raw)["github-repos"]
    assert found["ok"] is False and "acme/hidden" in found["detail"]
    hub = Hub()
    hub.repos = []
    found = checked(home, hub=hub)
    assert (
        found["github-repos"]["ok"] is False and "Repository access" in found["github-repos"]["fix"]
    )
    assert found["github-permissions"]["ok"] is None


def test_a_missing_key_leaves_the_models_unknown(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ACME_KEY")
    found = checked(home)
    assert found["provider"]["ok"] is False and "secret set model-key" in found["provider"]["fix"]
    assert found["model-review"]["ok"] is found["model-verify"]["ok"] is None


def test_a_missing_openrouter_key_offers_connect(home: Path) -> None:
    routed = {**RAW["agents"]["provider"], "id": "openrouter", "api_key_env": "UNSET_ROUTER_KEY"}
    fix = checked(home, {**RAW, "agents": {"provider": routed}})["provider"]["fix"]
    assert fix.startswith("Run `oakagent --home") and "connect openrouter`, or create a key" in fix


@pytest.mark.parametrize(
    ("fetch", "ok", "fix"),
    [
        (answering(401), False, "secret set model-key"),
        (answering(404), None, None),
        (answering(500), None, None),
    ],
)
def test_the_provider_s_answer_decides_the_key(
    home: Path, fetch: provider.Fetch, ok: bool | None, fix: str | None
) -> None:
    found = checked(home, fetch=fetch)
    assert found["provider"]["ok"] is ok
    assert fix is None or fix in found["provider"]["fix"]
    assert found["model-review"]["ok"] is None and "unknown" in found["model-review"]["detail"]


def test_an_unreachable_provider_names_its_url(home: Path) -> None:
    def down(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
        raise OSError("connection refused")

    found = checked(home, fetch=down)["provider"]
    assert found["ok"] is False and "https://models.example/v1" in found["fix"]


def test_a_model_the_provider_does_not_list_is_named(home: Path) -> None:
    found = checked(home, fetch=answering(200, {"data": [{"id": "model-b"}]}))
    assert found["model-verify"]["ok"] is True
    assert found["model-review"]["ok"] is False
    assert "config set models.review ID --recipe-ok" in found["model-review"]["fix"]
    prefixed = {**RAW, "models": {"review": "acme/model-b", "verify": "model-b"}}
    assert checked(home, prefixed)["model-review"]["ok"] is True


def test_an_anthropic_key_goes_in_its_own_header(home: Path) -> None:
    given = config.parse(
        {**RAW, "agents": {"provider": {**RAW["agents"]["provider"], "npm": "@ai-sdk/anthropic"}}}
    ).agents.provider
    sent = provider.headers(given, "k")
    assert sent["x-api-key"] == "k" and "Authorization" not in sent


def test_the_second_opinions_are_checked_only_when_configured(home: Path, tmp_path: Path) -> None:
    assert not {"codex", "claude"} & set(checked(home))
    auth = tmp_path / "codex-auth.json"
    raw = {
        **RAW,
        "models": {**RAW["models"], "crosscheck": "gpt-x", "crosscheck_fallback_model": "opus"},
        "crosscheck": {"codex_auth_file": str(auth), "claude_token_file": str(tmp_path / "ct")},
    }
    found = checked(home, raw)
    assert found["codex"]["ok"] is False
    fix = f"mkdir -p {tmp_path} && CODEX_HOME={tmp_path} codex login"
    assert fix in found["codex"]["fix"]
    assert found["claude"]["ok"] is False and "secret set claude-token" in found["claude"]["fix"]
    auth.write_text('{"OPENAI_API_KEY": "synthetic"}')
    (tmp_path / "ct").write_text("synthetic\n")
    found = checked(home, raw)
    assert found["codex"]["ok"] is found["claude"]["ok"] is True


def test_a_home_needs_an_image_and_opencode(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checkup.shutil, "which", lambda name, *a, **k: None)
    found = checked(home, {**RAW, "sandbox": {}})
    assert (
        found["capsem"]["ok"] is False and "set sandbox.capsem_image" in found["capsem"]["detail"]
    )
    assert found["opencode"]["ok"] is False and "agents.binary" in found["opencode"]["fix"]


def test_the_capsem_service_must_answer(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(options: capsem.Options) -> None:
        raise errors.ConfigError("the router does not answer")

    monkeypatch.setattr(capsem, "check", refuse)
    found = checked(home)
    assert (found["capsem"]["ok"], found["capsem"]["detail"]) == (
        False,
        "the router does not answer",
    )


def test_the_service_must_run_this_home(home: Path) -> None:
    folder = home.parent / "xdg" / "systemd/user"
    env = {"HOME": str(home.parent), "XDG_CONFIG_HOME": str(home.parent / "xdg")}
    _, files, _ = service._plan(home, 900, "/bin", folder=None, env=env)
    folder.mkdir(parents=True)
    for name, text in files.items():
        (folder / name).write_text(text)
    assert checked(home)["service"]["ok"] is True
    for name, text in files.items():
        (folder / name).write_text(text.replace(str(home), "/elsewhere"))
    found = checked(home)["service"]
    assert found["ok"] is False and "service install --force" in found["fix"]


def test_a_service_missing_a_file_fails(home: Path) -> None:
    folder = home.parent / "xdg" / "systemd/user"
    folder.mkdir(parents=True)
    (folder / "oakagent.service").write_text(f"Environment=OAKAGENT_HOME={home}\n")
    found = checked(home)["service"]
    assert found["ok"] is False and "service install --force" in found["fix"]


def test_check_prints_json_and_fails_on_a_failed_item(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    disk.write(home / "config.json", RAW)
    monkeypatch.delenv("ACME_KEY")
    monkeypatch.setattr(envfile, "_file", {})
    (home / "env").write_text("ACME_KEY=model-secret\n")
    (home / "env").chmod(0o600)
    monkeypatch.setattr(capsem, "check", lambda options: None)
    monkeypatch.setattr(checkup, "connect", lambda token, api: Hub())
    monkeypatch.setattr(provider, "fetch", LISTED)
    monkeypatch.setenv("HOME", str(home.parent))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home.parent / "xdg"))
    assert cli.main(["--home", str(home), "check", "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["schema_version"] == 1
    assert {i["item"] for i in printed["items"]} >= {"github-token", "provider", "service"}
    assert cli.main(["--home", str(home), "check"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "ok   github-token: the token belongs to reviewer-bot" in lines
    assert len(lines) == len(printed["items"])
    (home / "github-token").unlink()
    assert cli.main(["--home", str(home), "check", "--json"]) == 1
    assert cli.main(["--home", str(home), "check"]) == 1


def live_unit(active: bool = True, **given: Any) -> units.Unit:
    settings: dict[str, Any] = {
        "name": "oakagent-live.service",
        "scope": "system",
        "variables": frozenset(),
        "files": ("/etc/oakagent/env",),
        "timer": True,
        "active": active,
    }
    return units.Unit(**(settings | given))


def test_a_system_unit_that_runs_the_home_is_the_service(home: Path) -> None:
    found = checked(home, services=[live_unit()])["service"]
    assert found["ok"] is True
    assert found["detail"] == (
        "this home runs from the system unit oakagent-live.service, whose timer is active"
    )
    stopped = checked(home, services=[live_unit(active=False)])["service"]
    assert stopped["ok"] is False
    assert stopped["fix"] == "Run `sudo systemctl enable --now oakagent-live.timer`."


def test_secrets_a_unit_sets_are_unknown_here_not_missing(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ACME_KEY")
    (home / "github-token").unlink()
    locked = home / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        found = checked(home, services=[live_unit(files=(str(locked / "env"),))])
    finally:
        locked.chmod(0o700)
    why = "set by oakagent-live.service through EnvironmentFile, not in this shell"
    assert found["github-token"] == {"item": "github-token", "ok": None, "detail": why, "fix": None}
    assert found["github-repos"]["detail"] == f"not checked: the token is {why}"
    assert found["provider"]["ok"] is None and found["provider"]["detail"] == why
    assert found["model-review"]["ok"] is None


def test_a_secret_no_unit_sets_still_fails(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ACME_KEY")
    (home / "github-token").unlink()
    named = live_unit(variables=frozenset({"OTHER"}), files=())
    found = checked(home, services=[named])
    assert found["github-token"]["ok"] is False and found["provider"]["ok"] is False
    by_name = live_unit(variables=frozenset({"ACME_KEY"}), files=())
    found = checked(home, services=[by_name])["provider"]
    assert found["ok"] is None and "through Environment=" in found["detail"]

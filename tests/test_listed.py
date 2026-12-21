import io
import json
import urllib.error
from collections.abc import Mapping
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from oakagent import cli, config
from oakagent.basis import disk, github, identity
from oakagent.runtimes import listed, provider
from oakagent.setup import checkup

API = "https://api.github.com"
RAW: dict[str, Any] = {
    "identity": {"login": "reviewer-bot"},
    "github": {"owner": "acme"},
    "models": {
        "review": "alias-large",
        "verify": "acme/model-b",
        "names": {"alias-large": "Large 2"},
    },
    "agents": {
        "provider": {
            "id": "acme",
            "npm": "@ai-sdk/openai-compatible",
            "base_url": "https://models.example/v1",
            "api_key_env": "ACME_KEY",
        }
    },
}


def repo(name: str, **extra: Any) -> dict[str, Any]:
    return {"full_name": f"acme/{name}", "owner": {"login": "acme"}, **extra}


class Reply:
    def __init__(self, data: Any, link: str = ""):
        self.body = json.dumps(data).encode()
        self.headers = {"Link": link} if link else {}
        self.status = 200

    def read(self) -> bytes:
        return self.body

    def __enter__(self) -> "Reply":
        return self

    def __exit__(self, *args: Any) -> None:
        pass


def wire(routes: Mapping[str, Any]) -> github.GitHub:
    """Returns a real client whose requests are answered from `routes`, by path and query. A
    route that holds an int answers with that HTTP status."""

    def opener(req: Any, timeout: float) -> Reply:
        path = req.full_url.removeprefix(API)
        found = routes[path]
        if isinstance(found, int):
            raise urllib.error.HTTPError(req.full_url, found, "no", Message(), io.BytesIO())
        return found if isinstance(found, Reply) else Reply(found)

    return github.GitHub(identity.Token("reviewer-bot", "t"), API, user_agent="t/1", opener=opener)


ORG = {
    "/orgs/acme/repos?per_page=100": Reply(
        [repo("widget", private=False, permissions={"pull": True, "triage": True})],
        link=f'<{API}/orgs/acme/repos?per_page=100&page=2>; rel="next"',
    ),
    "/orgs/acme/repos?per_page=100&page=2": [
        repo("gadget", private=True, archived=True, permissions={"admin": True, "push": True}),
        repo("old"),
    ],
}


def test_repos_reads_every_page_and_marks_the_selected(tmp_path: Path) -> None:
    raw = {**RAW, "github": {"owner": "acme", "repos": ["acme/widget", "acme/gadget"]}}
    found = listed.repos(wire(ORG), config.parse(raw))
    assert found == {
        "owner": "acme",
        "repos": [
            {
                "full_name": "acme/gadget",
                "private": True,
                "permission": "admin",
                "archived": True,
                "selected": True,
            },
            {
                "full_name": "acme/old",
                "private": False,
                "permission": None,
                "archived": False,
                "selected": False,
            },
            {
                "full_name": "acme/widget",
                "private": False,
                "permission": "triage",
                "archived": False,
                "selected": True,
            },
        ],
    }
    every = listed.repos(wire(ORG), config.parse(RAW))["repos"]
    assert all(r["selected"] for r in every)


def test_people_of_an_organization_keep_their_strongest_association() -> None:
    routes = {
        "/users/acme": {"type": "Organization"},
        "/orgs/acme/members?per_page=100": Reply(
            [{"login": "alice"}],
            link=f'<{API}/orgs/acme/members?per_page=100&page=2>; rel="next"',
        ),
        "/orgs/acme/members?per_page=100&page=2": [{"login": "bob"}],
        "/orgs/acme/outside_collaborators?per_page=100": 403,
    }
    raw = {
        **RAW,
        "github": {"owner": "acme", "trusted_authors": ["carol"], "skip_authors": ["bob"]},
    }
    found = listed.people(wire(routes), config.parse(raw))
    assert found["people"] == [
        {"login": "alice", "association": "MEMBER", "trusted": True, "skipped": False},
        {"login": "bob", "association": "MEMBER", "trusted": True, "skipped": True},
        {"login": "carol", "association": None, "trusted": True, "skipped": False},
    ]
    assert [u["source"] for u in found["unreadable"]] == ["/orgs/acme/outside_collaborators"]


def test_people_of_a_user_are_the_owner_and_each_repository_s_collaborators() -> None:
    routes = {
        "/users/acme": {"type": "User"},
        "/orgs/acme/repos?per_page=100": 404,
        "/user/repos?affiliation=owner,collaborator&visibility=all&per_page=100": [],
        "/users/acme/repos?type=owner&per_page=100": [repo("widget"), repo("gadget")],
        "/repos/acme/widget/collaborators?affiliation=direct&per_page=100": [
            {"login": "acme"},
            {"login": "dave"},
        ],
        "/repos/acme/gadget/collaborators?affiliation=direct&per_page=100": 403,
    }
    found = listed.people(wire(routes), config.parse(RAW))
    assert [(p["login"], p["association"]) for p in found["people"]] == [
        ("acme", "OWNER"),
        ("dave", "COLLABORATOR"),
    ]
    assert len(found["unreadable"]) == 1


def test_models_show_the_real_name_and_the_configured_roles() -> None:
    settings = config.parse(RAW)
    found = listed.models(
        settings, provider.Listing(200, ("model-b", "alias-large", "other")), None
    )
    assert found == {
        "listed": True,
        "problem": None,
        "models": [
            {"id": "model-b", "name": None, "listed": True, "review": False, "verify": True},
            {
                "id": "alias-large",
                "name": "Large 2",
                "listed": True,
                "review": True,
                "verify": False,
            },
            {"id": "other", "name": None, "listed": True, "review": False, "verify": False},
        ],
    }
    missing = listed.models(settings, provider.Listing(200, ("other",)), None)["models"]
    assert [(m["id"], m["listed"]) for m in missing] == [
        ("other", True),
        ("alias-large", False),
        ("model-b", False),
    ]
    unknown = listed.models(settings, None, "no key")
    assert unknown["listed"] is False and unknown["problem"] == "no key"
    assert {m["listed"] for m in unknown["models"]} == {None}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    disk.write(tmp_path / "config.json", RAW)
    (tmp_path / "github-token").write_text("synthetic\n")
    monkeypatch.delenv(identity.TOKEN_ENV, raising=False)
    monkeypatch.setattr(checkup, "connect", lambda token, api: wire(ORG))
    return tmp_path


def test_the_commands_print_json_and_text(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--home", str(home), "repos", "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["schema_version"] == 1 and len(printed["repos"]) == 3
    assert cli.main(["--home", str(home), "repos"]) == 0
    assert "* acme/gadget (admin, private, archived)" in capsys.readouterr().out
    monkeypatch.setenv("ACME_KEY", "k")
    monkeypatch.setattr(provider, "fetch", lambda url, headers: (200, {"data": [{"id": "x"}]}))
    assert cli.main(["--home", str(home), "models", "--json"]) == 0
    assert [m["id"] for m in json.loads(capsys.readouterr().out)["models"]] == [
        "x",
        "alias-large",
        "model-b",
    ]
    assert cli.main(["--home", str(home), "models"]) == 0
    assert "alias-large (named Large 2, review, not listed)" in capsys.readouterr().out


def test_a_failed_listing_prints_its_error_as_json(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (home / "github-token").unlink()
    assert cli.main(["--home", str(home), "people", "--json"]) == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["schema_version"] == 1 and "no GitHub token" in printed["error"]

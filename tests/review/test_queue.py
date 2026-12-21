import base64
import datetime as dt
from pathlib import Path
from typing import Any, cast

import pytest

import stages
from oakagent import config, ledger
from oakagent.basis import clock, disk, github, store
from oakagent.basis.stage import Agent
from oakagent.config import Mode
from oakagent.ledger import Status
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline
from oakagent.snapshot import Snapshot

ASSOCIATIONS = (
    (1, "MEMBER"),
    (2, "CONTRIBUTOR"),
    (3, "FIRST_TIME_CONTRIBUTOR"),
    (4, "COLLABORATOR"),
    (5, "NONE"),
)


def pull(number: int, association: str, repo: str = "acme/widget", **extra: Any) -> dict:
    return {
        "number": number,
        "created_at": f"2026-01-0{number}",
        "author_association": association,
        "user": {"login": "carol"},
        "head": {"sha": f"h{number}"},
        "base": {"repo": {"full_name": repo}, "sha": "b", "ref": "main"},
        **extra,
    }


class Org:
    def __init__(
        self,
        repos: list[dict],
        pulls: dict[str, list[dict]] | None = None,
        files: dict[str, str] | None = None,
    ) -> None:
        self.repos = repos
        self.pulls = pulls or {}
        self.files = files or {}
        self.read: list[str] = []

    def get(self, path: str) -> Any:
        self.read.append(path)
        if path not in self.files:
            raise github.APIError("Not Found", status=404)
        return {"content": base64.b64encode(self.files[path].encode()).decode()}

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        if path == "/orgs/acme/repos":
            return self.repos
        repo = path.removeprefix("/repos/").removesuffix("/pulls?state=open")
        return self.pulls.get(repo, [])


def pipeline(
    tmp_path: Path,
    client: Org,
    review: dict[str, Any] | None = None,
    login: str = "reviewer-bot",
    **github: Any,
) -> Pipeline:
    held = store.Disk(tmp_path / "home" / "state")
    ctx = Context(
        home=tmp_path / "home",
        config=config.parse(
            {
                **stages.MINIMAL,
                "identity": {"login": login},
                "github": {"owner": "acme", **github},
                "review": review or {},
            }
        ),
        store=held,
        ledger=ledger.Ledger(held),
        github=cast(Any, client),
        identity=stages.BOT,
        agent=cast(Agent, None),
        deadline=clock.Deadline(60),
        references=None,
        mode=Mode.LIVE,
    )
    return Pipeline(ctx)


@pytest.fixture
def widget() -> Org:
    return Org(
        [{"full_name": "acme/widget"}],
        {"acme/widget": [pull(n, a) for n, a in ASSOCIATIONS]},
    )


def numbers(engine: Pipeline) -> list[int]:
    return [pr["number"] for pr in engine.sweep()[0]]


def test_queue_reviews_only_trusted_authors(tmp_path: Path, widget: Org) -> None:
    assert numbers(pipeline(tmp_path, widget)) == [1]
    collaborators = ["OWNER", "MEMBER", "COLLABORATOR"]
    assert numbers(pipeline(tmp_path, widget, review_associations=collaborators)) == [1, 4]
    assert numbers(pipeline(tmp_path, widget, trusted_authors=["carol"])) == [1, 2, 3, 4, 5]
    skipped = pipeline(tmp_path, widget, trusted_authors=["carol"], skip_prs=["acme/widget#2"])
    assert numbers(skipped) == [1, 3, 4, 5]


def test_untrusted_author_not_queued(tmp_path: Path) -> None:
    client = Org([{"full_name": "acme/widget"}], {"acme/widget": [pull(2, "CONTRIBUTOR")]})
    assert pipeline(tmp_path, client, trusted_authors=["dave"]).sweep()[0] == []


VOUCHED = "/repos/acme/widget/contents/.github/VOUCHED"


def test_a_login_the_default_branch_vouches_for_is_queued(tmp_path: Path) -> None:
    pulls = [pull(2, "CONTRIBUTOR"), pull(3, "NONE", user={"login": "dave"})]
    vouched = "# reviewed like collaborators\nCarol  # since 2026\n\n"
    client = Org([{"full_name": "acme/widget"}], {"acme/widget": pulls}, {VOUCHED: vouched})
    assert numbers(pipeline(tmp_path, client)) == [2]
    assert client.read == [VOUCHED]


def test_without_a_vouch_file_only_trusted_authors_are_queued(tmp_path: Path) -> None:
    client = Org([{"full_name": "acme/widget"}], {"acme/widget": [pull(2, "CONTRIBUTOR")]})
    assert numbers(pipeline(tmp_path, client)) == []
    other = Org(
        [{"full_name": "acme/widget"}],
        {"acme/widget": [pull(2, "CONTRIBUTOR")]},
        {VOUCHED: "carol\n"},
    )
    assert numbers(pipeline(tmp_path, other, vouch_file="")) == [] and other.read == []


def test_a_skipped_author_is_not_queued(tmp_path: Path, widget: Org) -> None:
    assert numbers(pipeline(tmp_path, widget, skip_authors=["carol"])) == []


def test_drafts_are_queued_unless_skipped(tmp_path: Path) -> None:
    pulls = [pull(1, "MEMBER", draft=True), pull(2, "MEMBER")]
    client = Org([{"full_name": "acme/widget"}], {"acme/widget": pulls})
    assert numbers(pipeline(tmp_path, client)) == [1, 2]
    assert numbers(pipeline(tmp_path, client, skip_drafts=True)) == [2]


def test_every_open_pull_request_counts_as_listed_whether_queued_or_not(
    tmp_path: Path, widget: Org
) -> None:
    engine = pipeline(tmp_path, widget)
    assert numbers(engine) == [1]
    listing = engine.ctx.store.document("open-prs").read({})
    assert set(listing["open"]) == {f"acme/widget#{n}" for n, _ in ASSOCIATIONS}
    assert set(listing["open"].values()) == set(listing["at"].values())
    assert set(listing["at"]) == {"acme/widget"}


class Refusing(Org):
    def pages(self, path: str, field: str | None = None) -> list[Any]:
        if path == "/repos/acme/secret/pulls?state=open":
            raise github.APIError("SAML enforced", status=403)
        return super().pages(path, field)


def test_a_repository_that_cannot_be_listed_waits_and_the_rest_are_queued(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = Refusing(
        [{"full_name": "acme/secret"}, {"full_name": "acme/widget"}],
        {"acme/widget": [pull(1, "MEMBER")]},
    )
    engine = pipeline(tmp_path, client)
    assert numbers(engine) == [1]
    assert "acme/secret not listed" in capsys.readouterr().err
    assert set(engine.ctx.store.document("open-prs").read({})["at"]) == {"acme/widget"}
    with pytest.raises(github.APIError):
        pipeline(tmp_path, Refusing([{"full_name": "acme/secret"}])).sweep()[0]


def test_the_sweep_says_why_it_leaves_each_pull_request_out(tmp_path: Path) -> None:
    bot = pull(6, "NONE", user={"login": "dependabot[bot]"})
    client = Org(
        [
            {"full_name": "acme/widget"},
            {"full_name": "acme/docs", "private": True},
            {"full_name": "acme/archive", "archived": True},
            {"full_name": "acme/copy", "fork": True},
        ],
        {
            "acme/widget": [
                pull(1, "MEMBER"),
                pull(2, "NONE"),
                pull(3, "MEMBER", draft=True),
                bot,
                pull(8, "MEMBER"),
            ],
            "acme/docs": [pull(4, "MEMBER", "acme/docs")],
            "acme/archive": [pull(5, "MEMBER", "acme/archive")],
            "acme/copy": [pull(7, "MEMBER", "acme/copy")],
        },
    )
    engine = pipeline(
        tmp_path,
        client,
        skip_authors=["dependabot[bot]"],
        skip_drafts=True,
        skip_prs=["acme/widget#8"],
    )
    queued, left = engine.sweep()
    assert [pr["number"] for pr in queued] == [1]
    assert [(pr["number"], reason) for pr, reason in left] == [
        (2, "untrusted"),
        (3, "other"),
        (4, "private"),
        (5, "excluded-repo"),
        (6, "skip-author"),
        (7, "excluded-repo"),
        (8, "other"),
    ]
    assert set(engine.ctx.store.document("open-prs").read({})["at"]) == {"acme/widget"}


def test_a_left_out_repository_that_cannot_be_listed_ends_nothing(tmp_path: Path) -> None:
    client = Refusing(
        [{"full_name": "acme/secret", "private": True}, {"full_name": "acme/widget"}],
        {"acme/widget": [pull(1, "MEMBER")]},
    )
    assert pipeline(tmp_path, client).sweep() == ([pull(1, "MEMBER")], [])
    assert pipeline(
        tmp_path, Refusing([{"full_name": "acme/secret", "private": True}])
    ).sweep() == (
        [],
        [],
    )


def test_the_queue_is_oldest_first_across_repositories(tmp_path: Path) -> None:
    client = Org(
        [{"full_name": "acme/widget"}, {"full_name": "acme/docs"}],
        {
            "acme/widget": [pull(3, "MEMBER")],
            "acme/docs": [pull(1, "MEMBER", "acme/docs"), pull(4, "OWNER", "acme/docs")],
        },
    )
    queued = pipeline(tmp_path, client).sweep()[0]
    assert [(pr["base"]["repo"]["full_name"], pr["number"]) for pr in queued] == [
        ("acme/docs", 1),
        ("acme/widget", 3),
        ("acme/docs", 4),
    ]


def test_a_private_repository_is_never_reviewed_by_default(tmp_path: Path) -> None:
    client = Org(
        [
            {"full_name": "acme/widget"},
            {"full_name": "acme/docs", "private": True},
            {"full_name": "acme/archive", "archived": True},
            {"full_name": "acme/copy", "fork": True},
        ]
    )
    assert pipeline(tmp_path, client).repositories() == ["acme/widget"]
    assert pipeline(tmp_path, client, skip_private=False).repositories() == [
        "acme/widget",
        "acme/docs",
    ]


def test_private_repo_never_reviewed(tmp_path: Path) -> None:
    client = Org(
        [
            {"full_name": "acme/widget"},
            {"full_name": "acme/docs", "private": True},
            {"full_name": "acme/secret", "private": True},
        ]
    )
    engine = pipeline(tmp_path, client, private_repos=["acme/docs"])
    assert engine.repositories() == ["acme/widget", "acme/docs"]


def ago(days: int) -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).isoformat(timespec="seconds")


def test_the_queue_skips_pull_requests_not_updated_lately(tmp_path: Path) -> None:
    org = Org(
        [{"full_name": "acme/widget"}],
        {
            "acme/widget": [
                pull(1, "MEMBER", updated_at=ago(2)),
                pull(2, "MEMBER", updated_at=ago(20)),
            ]
        },
    )
    assert numbers(pipeline(tmp_path, org, updated_within_days=7)) == [1]


def test_no_bound_keeps_every_pull_request(tmp_path: Path) -> None:
    org = Org(
        [{"full_name": "acme/widget"}],
        {
            "acme/widget": [
                pull(1, "MEMBER", updated_at=ago(2)),
                pull(2, "MEMBER", updated_at=ago(20)),
            ]
        },
    )
    assert numbers(pipeline(tmp_path, org)) == [1, 2]


def test_github_timestamps_are_read_as_times(tmp_path: Path) -> None:
    recent = ago(1).replace("+00:00", "Z")
    org = Org(
        [{"full_name": "acme/widget"}], {"acme/widget": [pull(1, "MEMBER", updated_at=recent)]}
    )
    assert numbers(pipeline(tmp_path, org, updated_within_days=7)) == [1]


def test_a_pending_publication_outlives_the_bound(tmp_path: Path) -> None:
    old = pull(1, "MEMBER", updated_at=ago(20), head={"sha": "h1"})
    org = Org([{"full_name": "acme/widget"}], {"acme/widget": [old]})
    engine = pipeline(tmp_path, org, updated_within_days=7)
    engine.ctx.ledger.finish(
        Snapshot("acme/widget", 1, "h1", "b", "main"),
        "r",
        tmp_path,
        Status.PENDING,
        mode=Mode.LIVE,
    )
    assert numbers(engine) == [1]


@pytest.mark.parametrize("on", [True, False])
def test_a_pull_request_owed_coverage_stays_queued(tmp_path: Path, on: bool) -> None:
    org = Org(
        [{"full_name": "acme/widget"}], {"acme/widget": [pull(1, "MEMBER", updated_at=ago(20))]}
    )
    run = tmp_path / "run"
    disk.write(run / "commits.json", [{"sha": f"c{n}"} for n in range(7)])
    review = {"max_commits_per_pr": 6, "coverage": on}
    engine = pipeline(tmp_path, org, review, updated_within_days=1)
    engine.ctx.ledger.finish(
        Snapshot("acme/widget", 1, "h1", "b", "main"), "r", run, Status.CLEAN, mode=Mode.LIVE
    )
    assert numbers(engine) == ([1] if on else [])


def owned(name: str, **extra: Any) -> dict[str, Any]:
    return {"full_name": name, "owner": {"login": name.split("/")[0]}, **extra}


class User(Org):
    """A personal account: no organization, its repositories seen as the token's owner sees them."""

    def __init__(self, pulls: dict[str, list[dict]] | None = None) -> None:
        super().__init__([], pulls)
        self.asked: list[str] = []

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        self.asked.append(path)
        if path.startswith("/orgs/"):
            raise github.APIError("Not Found", status=404)
        if path.startswith("/user/repos"):
            return [
                owned("alice/widget"),
                owned("alice/secret", private=True),
                owned("bob/shared"),
            ]
        if path.startswith("/users/alice/repos"):
            return [owned("alice/widget"), owned("alice/site")]
        return super().pages(path, field)

    def get(self, path: str) -> dict[str, Any]:
        self.asked.append(path)
        if path.endswith("/gone"):
            raise github.APIError("Not Found", status=404)
        return owned(path.removeprefix("/repos/"), private=path.endswith("secret"))


def test_a_user_account_is_reviewed_like_an_organization(tmp_path: Path) -> None:
    client = User({"alice/widget": [pull(1, "OWNER", "alice/widget")]})
    engine = pipeline(tmp_path, client, owner="alice", private_repos=["alice/secret"])
    assert engine.repositories() == ["alice/widget", "alice/secret", "alice/site"]
    assert engine.scopes() == ["user:alice"]
    assert numbers(engine) == [1]


def test_on_a_user_repository_only_the_owner_is_trusted_by_default(tmp_path: Path) -> None:
    # GitHub never calls anyone a member on a user's repository.
    pulls = [pull(n, a, "alice/widget") for n, a in (*ASSOCIATIONS[1:], (6, "OWNER"))]
    engine = pipeline(tmp_path, User({"alice/widget": pulls}), owner="alice")
    assert numbers(engine) == [6]


def test_repos_narrow_the_owner_listing(tmp_path: Path) -> None:
    engine = pipeline(tmp_path, User(), owner="alice", repos=["alice/site"])
    assert engine.repositories() == ["alice/site"]
    assert engine.scopes() == ["repo:alice/site"]
    org = Org([{"full_name": "acme/widget"}, {"full_name": "acme/docs"}])
    assert pipeline(tmp_path, org, repos=["acme/docs"]).repositories() == ["acme/docs"]


def test_repos_alone_are_read_one_by_one_across_owners(tmp_path: Path) -> None:
    named = [f"o{n}/r" for n in range(25)] + ["alice/secret"]
    engine = pipeline(tmp_path, User(), owner=None, repos=named)
    assert engine.repositories() == named[:-1]
    assert [scope.count("repo:") for scope in engine.scopes()] == [20, 6]


def test_an_organization_is_searched_as_one(tmp_path: Path, widget: Org) -> None:
    assert pipeline(tmp_path, widget).scopes() == ["org:acme"]


def test_a_named_repository_github_cannot_show_is_skipped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = User({"alice/widget": [pull(1, "OWNER", "alice/widget")]})
    engine = pipeline(tmp_path, client, owner=None, repos=["alice/gone", "alice/widget"])
    assert numbers(engine) == [1]
    assert "github.repos: alice/gone skipped: Not Found" in capsys.readouterr().err


def test_a_named_repository_the_owner_listing_lacks_is_logged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    engine = pipeline(tmp_path, User(), owner="alice", repos=["alice/site", "alice/typo"])
    assert engine.repositories() == ["alice/site"]
    assert "github.repos not among alice's repositories: ['alice/typo']" in capsys.readouterr().err


def test_the_listing_is_read_once_per_pipeline(tmp_path: Path) -> None:
    client = User()
    engine = pipeline(tmp_path, client, owner=None, repos=["alice/widget"])
    engine.repositories()
    engine.repositories()
    engine.scopes()
    assert client.asked.count("/repos/alice/widget") == 1

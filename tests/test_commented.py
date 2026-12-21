from pathlib import Path

from oakagent.basis import disk
from oakagent.runtimes import commented

KEY = "acme/widget#5"
FINDING = {"id": "f1", "path": "a.rs", "line": 12, "title": "Off by one", "body": "claim"}


def posted(cid: int, at: str, body: str = "**Off by one**\n\nclaim") -> dict:
    return {"id": cid, "url": f"https://x/{cid}", "body": body, "created_at": at}


def write(state: Path, labels: dict, comments: list | None = None) -> None:
    post = {"key": KEY, "review_id": 42, "comments": comments or [FINDING]}
    disk.write(state / "state.json", {"reviewed": {}, "publications": [post]})
    disk.write(state / "eval" / "auto-labels.json", labels)


def test_a_comment_joins_its_finding_with_its_fate(tmp_path: Path) -> None:
    labels = {
        f"{KEY}:c1": {
            "review_id": 42,
            "path": "a.rs",
            "line": 12,
            "comment": posted(1, "2026-11-20T10:00:00Z"),
            "observed_outcome": "pushback",
            "outcome": "pushback",
            "outcome_src": "harvest",
            "thread_resolved": False,
            "up": 1,
            "down": 0,
            "replies": [
                {"user": "bob", "created_at": "2026-11-21T00:00:00Z", "body": "later"},
                {"user": "alice", "created_at": "2026-11-20T11:00:00Z", "body": "x" * 400},
            ],
            "commits_after": [{"sha": "a"}, {"sha": "b"}],
            "settled": {"merged": False, "final": True, "how": "objected to; unchanged"}
            | {"outcome_source": "replies"},
        },
        f"{KEY}::_thread": {"sources": []},
    }
    write(tmp_path, labels, [FINDING | {"category": "correctness"}])
    assert commented.listing(tmp_path, 10) == {
        "total": 1,
        "comments": [
            {
                "key": f"{KEY}:c1",
                "repo": "acme/widget",
                "number": 5,
                "review_id": 42,
                "finding": "f1",
                "path": "a.rs",
                "line": 12,
                "title": "Off by one",
                "category": "correctness",
                "posted_at": "2026-11-20T10:00:00Z",
                "url": "https://x/1",
                "outcome": "pushback",
                "decided_by": "replies",
                "resolved": False,
                "reactions": {"up": 1, "down": 0},
                "replies": 2,
                "last_reply": {"user": "bob", "at": "2026-11-21T00:00:00Z", "body": "later"},
                "commits_after": 2,
                "pr_state": "closed",
                "how": "objected to; unchanged",
            }
        ],
    }


def test_a_moved_line_still_finds_its_finding_by_what_it_shows(tmp_path: Path) -> None:
    label = {"review_id": 42, "path": "a.rs", "line": 30, "comment": posted(1, "t")}
    write(tmp_path, {f"{KEY}:c1": label})
    [found] = commented.listing(tmp_path, 10)["comments"]
    assert found["finding"] == "f1" and found["decided_by"] is None


def test_a_comment_without_its_publication_keeps_the_title_it_shows(tmp_path: Path) -> None:
    label = {"review_id": 7, "path": "b.rs", "line": 1, "comment": posted(1, "t")}
    label |= {"category": "history", "annotation": {"status": "stale"}}
    write(tmp_path, {f"{KEY}:c1": label})
    [found] = commented.listing(tmp_path, 10)["comments"]
    assert (found["finding"], found["title"], found["category"]) == (None, "Off by one", "history")
    assert found["decided_by"] == "human" and found["last_reply"] is None


def test_a_review_body_takes_its_pull_request_s_state_from_its_comments(tmp_path: Path) -> None:
    merged = {"merged": True, "final": True, "outcome_source": "signals"}
    labels = {
        f"{KEY}:c1": {"path": "a.rs", "comment": posted(1, "1"), "settled": merged},
        f"{KEY}:r2": {"review_id": 42, "scope": "pr", "comment": posted(2, "2", "rebase")},
    }
    write(tmp_path, labels, [{"id": "f2", "scope": "pr", "body": "rebase"}])
    review, inline = commented.listing(tmp_path, 10)["comments"]
    assert (review["key"], review["finding"], review["pr_state"]) == (f"{KEY}:r2", "f2", "merged")
    assert inline["pr_state"] == "merged"


def test_comments_are_newest_first_of_one_pull_request_and_none_deleted(tmp_path: Path) -> None:
    labels = {
        f"{KEY}:c{n}": {"path": "a.rs", "comment": posted(n, f"2026-11-0{n}")} for n in (1, 2, 3)
    }
    labels[f"{KEY}:c4"] = {"deleted": True, "comment": posted(4, "2026-11-09")}
    labels["acme/other#1:c9"] = {"comment": posted(9, "2026-11-08")}
    write(tmp_path, labels)
    found = commented.listing(tmp_path, 2, KEY)
    assert found["total"] == 3
    assert [c["key"] for c in found["comments"]] == [f"{KEY}:c3", f"{KEY}:c2"]
    assert found["comments"][0]["pr_state"] == "open"
    assert commented.summary(found).splitlines()[-1] == "2 of 3 comments"


def test_an_empty_home_has_no_comments(tmp_path: Path) -> None:
    assert commented.listing(tmp_path, 5) == {"total": 0, "comments": []}

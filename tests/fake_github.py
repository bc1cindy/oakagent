from typing import Any

from oakagent.basis import clock, github
from oakagent.snapshot import Snapshot


class FakeGitHub:
    def __init__(self, snapshot: Snapshot, login: str = "reviewer-bot"):
        self.snapshot = snapshot
        self.commits: list[dict] = [{"sha": snapshot.head}]
        # The commits a comparison with the base lists, past the end of `commits`.
        self.compared: list[dict] = []
        self.login = login
        self.user = login
        self.sent: list[dict] = []
        self.closed: list[str] = []
        self.reviews: list[dict] = []
        self.inline: list[dict] = []
        self.edits: list[tuple[str, Any]] = []
        self.fail = False
        self.changed = False
        self.body = ""

    def get(self, path: str) -> Any:
        if path == "/user":
            return {"login": self.user}
        if "/reviews/" in path:
            return self.review(path)
        s = self.snapshot
        repo = {"full_name": s.repo}
        return {
            "number": s.number,
            "state": "open",
            "head": {"sha": s.head, "ref": "feature", "repo": repo},
            "base": {"sha": "moved" if self.changed else s.base, "ref": s.base_ref, "repo": repo},
            "user": {"login": "alice"},
            "body": self.body,
            "author_association": "MEMBER",
            "created_at": "2026-01-01T00:00:00Z",
        }

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        if path.endswith("/pulls?state=open"):
            return []
        if path.endswith("/reviews"):
            return self.reviews
        if path.endswith("/comments"):
            return self.inline if "/pulls/" in path else []
        if path.endswith("/commits"):
            return self.commits
        if "/compare/" in path and field == "commits":
            return self.compared
        if path.endswith("/files"):
            return [{"filename": "a.rs"}]
        raise AssertionError(path)

    def post(self, path: str, data: Any) -> Any:
        self.sent.append(data)
        if self.fail:
            raise github.APIError("failure", delivery=github.Delivery.UNKNOWN)
        review = {"id": len(self.sent), "body": data["body"], "user": {"login": self.login}}
        self.reviews.append(review)
        return review

    def review(self, path: str) -> dict:
        number = int(path.rpartition("/")[2])
        found = next((r for r in self.reviews if r["id"] == number), None)
        if found is None:
            raise github.APIError("not found", status=404)
        return found

    def within(self, deadline: clock.Deadline) -> "FakeGitHub":
        return self

    def request(self, path: str, method: str = "GET", data: Any = None) -> Any:
        if method == "POST":
            return self.post(path, data), {}
        if method == "PUT":
            self.edits.append((path, data))
            review = self.review(path)
            review["body"] = data["body"]
            return review, {}
        return self.get(path), {}

    def threads(self, repo: str, number: int) -> list[Any]:
        return []

    def resolve(self, thread: str) -> None:
        self.closed.append(thread)

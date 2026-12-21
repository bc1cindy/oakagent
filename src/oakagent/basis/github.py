"""GitHub transport with explicit failures and complete list traversal."""

import copy
import enum
import http.client
import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from email.message import Message
from http.client import HTTPMessage
from pathlib import Path
from typing import IO, Any, Protocol

from oakagent.basis import audit, errors, events, images
from oakagent.basis.clock import Deadline
from oakagent.basis.identity import Identity

# A written body never carries a credential, or an image GitHub fetches from elsewhere, whose
# address an agent could fill with data it read. `CREDENTIAL` matches the first kind.
CREDENTIAL = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{36,}|github_pat_\w{22,}|sk-ant-[\w-]{16,}|sk-[\w-]{32,}"
    r"|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|(?<![\w-])(?:(?!eyJ)[\w-])*+eyJ[\w-]{10,}+\.eyJ[\w-]{10,}+\.[\w-]{10,}"
)
NEXT = re.compile(r'(?:^|>)[^<>]*+<([^>]++)>;\s*rel="next"')
GET_ATTEMPTS = 3
# The longest pause for a rate limit that a tick waits out rather than ends on.
LIMIT_WAIT = 60
HINTS = {
    401: " (the token was refused: expired, revoked or mistyped)",
    404: " (no such item, or the token cannot see the repository)",
}


def web(api: str) -> str:
    """Returns the web root of the GitHub whose API is at `api`: github.com for its public API,
    else the GitHub Enterprise Server host that serves `/api/v3`."""
    api = api.rstrip("/")
    return "https://github.com" if api == "https://api.github.com" else api.removesuffix("/api/v3")


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, list | tuple):
        return [s for item in value for s in _strings(item)]
    return []


# The fewest characters of the client's own token that are looked for in a written body: a
# shorter one, such as a test's, could be part of an ordinary word.
OWN_LEAST = 20


def credential(text: str, own: str = "") -> bool:
    """Returns whether `text` holds a credential of a known form, or `own`, the token the write is
    made with, whatever form it has."""
    return bool(CREDENTIAL.search(text)) or (len(own) >= OWN_LEAST and own in text)


def refused(data: Any, own: str = "") -> str | None:
    """Returns the reason `data` must not be written to GitHub, or `None` when it may be. `own` is
    the token the write is made with, refused like any `credential`."""
    for text in _strings(data):
        if credential(text, own):
            return "a credential"
        if reason := images.outside(text):
            return reason
    return None


class Delivery(enum.Enum):
    """How a failed write ended: `REJECTED`, or `UNKNOWN` when it failed on the server or in transit
    and may have landed."""

    REJECTED = "rejected"
    UNKNOWN = "unknown"


class APIError(errors.Error):
    """A request GitHub refused or that failed in transit. `status` is the HTTP status when one
    came back, and `delivery` says whether a failed write may still have landed."""

    def __init__(
        self, message: str, *, status: int | None = None, delivery: Delivery = Delivery.REJECTED
    ):
        super().__init__(message)
        self.status = status
        self.delivery = delivery


class Limited(errors.Fatal):
    """A request GitHub turned away for its rate limit. The tick ends rather than ask again during
    it, and no pull request is blamed."""


def limit(code: int, headers: Message, said: str = "") -> float | None:
    """Returns how long GitHub asks to be left alone when it turned a request away for its rate
    limit rather than for its rights, or `None` otherwise. When GitHub does not say how long, the
    answer is `LIMIT_WAIT`, the minute its secondary limit asks for."""
    if code not in (403, 429):
        return None
    after = headers.get("Retry-After") or ""
    spent = headers.get("X-RateLimit-Remaining") == "0"
    reset = headers.get("X-RateLimit-Reset") or ""
    if after.isdigit():
        return float(after)
    if spent and reset.isdigit():
        return max(0.0, int(reset) - time.time())
    secondary = "secondary rate limit" in said.lower()
    return float(LIMIT_WAIT) if code == 429 or after or spent or secondary else None


def _spent(answer: Any) -> bool:
    """Returns whether a GraphQL answer says the rate limit is spent, which GitHub says in an error
    of a request it answers with HTTP 200."""
    said = answer.get("errors") if isinstance(answer, Mapping) else None
    return isinstance(said, list) and any(
        isinstance(error, Mapping) and error.get("type") in ("RATE_LIMIT", "RATE_LIMITED")
        for error in said
    )


class DryRun(errors.Error):
    """A write asked of a client built to write nothing."""


def _writes(path: str, method: str, data: Any) -> bool:
    """Returns whether a request writes. Every method but GET writes, except a GraphQL document
    without a mutation, which is a read sent as a POST."""
    if method == "GET":
        return False
    query = data.get("query") if isinstance(data, Mapping) else None
    return not (
        path.endswith("/graphql")
        and isinstance(query, str)
        and not re.search(r"\bmutation\b", query)
    )


class SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect handler that follows a redirect only within the API's scheme and host, so the
    token in the `Authorization` header is never sent to another origin, nor in the clear. It
    follows none of a request that is no GET or HEAD: the standard handler would ask again with
    a GET and no body, and the answer to that would pass for the write's own."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        """Raises `APIError` when `newurl` names another scheme or host than `req`, or when
        `req` is no GET or HEAD."""
        here, there = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if (here.scheme, here.netloc) != (there.scheme, there.netloc):
            raise APIError("refusing cross-origin API redirect")
        if (method := req.get_method()) not in ("GET", "HEAD"):
            raise APIError(
                f"GitHub {method} {here.path}: HTTP {code} (a redirect, not followed)", status=code
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Client(Protocol):
    """The GitHub calls the rest of oakagent makes. `GitHub` implements them over HTTP, and a
    wrapper such as `research.asof.AsOf` can filter the results of the reads."""

    def get(self, path: str) -> Any:
        """Returns the decoded body of a GET on `path`, relative to the API root."""
        ...

    def post(self, path: str, data: Any) -> Any:
        """Returns the decoded body of a POST of `data` to `path`. A POST is a write unless it
        is a GraphQL query without a mutation."""
        ...

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        """Returns every item of a paginated list, following each `Link: rel="next"`. With
        `field`, each page is the list under that key. It raises `APIError` rather than return
        part of a list."""
        ...

    def request(self, path: str, method: str = "GET", data: Any = None) -> Any:
        """Returns the decoded body and the response headers of one request."""
        ...

    def threads(self, repo: str, number: int) -> list[Any]:
        """Returns every review thread of pull request `number` in `repo`, with its node ID, its
        resolution and the database ID of its first comment."""
        ...

    def resolve(self, thread: str) -> None:
        """Marks the review thread with node ID `thread` resolved."""
        ...

    def record(self, method: str, path: str, data: Any, outcome: str) -> None:
        """Logs a write made beside this client, as a git push is, like the client's own."""
        ...

    def within(self, deadline: Deadline) -> "Client":
        """Returns a client whose calls stop at `deadline`."""
        ...


class GitHub:
    """The `Client` over GitHub's REST and GraphQL APIs. A `dry` client sends reads and refuses
    every write, and with `audit` every write it sends or fails is recorded there."""

    def __init__(
        self,
        identity: Identity,
        api: str = "https://api.github.com",
        *,
        user_agent: str,
        deadline: Deadline | None = None,
        opener: Callable[..., Any] | None = None,
        dry: bool = False,
        audit: Path | None = None,
    ):
        self.identity = identity
        self.dry = dry
        self.audit = audit
        self.api = api.rstrip("/")
        self.user_agent = user_agent
        self.deadline = deadline
        self.opener = opener or urllib.request.build_opener(SameOriginRedirect()).open

    def within(self, deadline: Deadline) -> "GitHub":
        """Returns the same client, its calls bounded by `deadline`."""
        bounded = copy.copy(self)
        bounded.deadline = deadline
        return bounded

    def request(
        self, path: str, method: str = "GET", data: Any = None
    ) -> tuple[Any, Mapping[str, str]]:
        """Returns the decoded body and the headers of one request. A dry client refuses every
        write with `DryRun`. A write whose body `refused` names is not sent. A write is tried once
        and recorded in the audit log, sent, failed or cut short by a stop; a read is retried on a
        server error."""
        # GitHub Enterprise Server answers GraphQL beside `/api/v3`, not under it.
        root = self.api.removesuffix("/v3") if path == "/graphql" else self.api
        url = path if path.startswith("https://") else root + path
        if self.dry and _writes(urllib.parse.urlsplit(url).path, method, data):
            raise DryRun(f"dry mode: refusing GitHub {method} {urllib.parse.urlsplit(url).path}")
        if urllib.parse.urlsplit(url).netloc != urllib.parse.urlsplit(self.api).netloc:
            raise APIError("refusing cross-origin API redirect/link")
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": self.user_agent,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        token = self.identity.token()
        if token:
            headers["Authorization"] = "Bearer " + token
        if data is not None:
            headers["Content-Type"] = "application/json"
            if method != "GET" and (reason := refused(data, token or "")):
                raise APIError(f"refusing to post {reason}")
        body = None if data is None else json.dumps(data).encode()
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        write = _writes(urllib.parse.urlsplit(url).path, method, data)
        if not write:
            return self._send(req, url, method, write)
        try:
            found = self._send(req, url, method, write)
        except errors.Expired:
            # The run was over before the request was sent.
            raise
        except BaseException as error:
            unread = f"{type(error).__name__} before the answer was read; it may have landed"
            why = error if isinstance(error, APIError | Limited) else unread
            self.record(method, url, data, f"failed: {why}")
            raise
        self.record(method, url, data, "sent")
        return found

    def record(self, method: str, path: str, data: Any, outcome: str) -> None:
        """Appends one write to the audit log, when the client keeps one, and an event beside it
        that names the record by its hash; a record left pending has no hash, so no event. The
        event leaves out the error the outcome may hold."""
        if self.audit is not None:
            path = urllib.parse.urlsplit(path).path
            entry = audit.keep(self.audit, audit.write(method, path, data, outcome))
            if entry is None:
                return
            ended, record = outcome.partition(":")[0], entry["hash"]
            told = {"method": method, "path": path, "outcome": ended, "record": record}
            events.emit(self.audit.parent, "github-write", **told)

    def _send(
        self, req: urllib.request.Request, url: str, method: str, write: bool
    ) -> tuple[Any, Mapping[str, str]]:
        attempts = 1 if write else GET_ATTEMPTS
        for attempt in range(attempts):
            try:
                timeout = min(30, self.deadline.remaining()) if self.deadline else 30
                with self.opener(req, timeout=timeout) as response:
                    payload = response.read()
                    if not 200 <= response.status < 300:
                        raise APIError(f"GitHub HTTP {response.status}", status=response.status)
                    answer = json.loads(payload) if payload else None
                    if _spent(answer):
                        raise Limited("GitHub GraphQL: rate limited")
                    return answer, response.headers
            except urllib.error.HTTPError as error:
                try:
                    said = error.read(4096).decode(errors="replace")
                except (OSError, ValueError, http.client.HTTPException):
                    said = ""
                error.close()
                path_only = urllib.parse.urlsplit(url).path
                wait = limit(error.code, error.headers, said)
                if wait is not None:
                    # A write is not tried again, so only a read asks for the time left.
                    if (
                        write
                        or attempt == attempts - 1
                        or wait > LIMIT_WAIT
                        or (self.deadline and wait > self.deadline.remaining())
                    ):
                        raise Limited(
                            f"GitHub {method} {path_only}: rate limited for {math.ceil(wait)} s"
                        ) from error
                    time.sleep(wait)
                    continue
                if error.code not in (500, 502, 503, 504) or attempt == attempts - 1:
                    hint = HINTS.get(error.code, "")
                    raise APIError(
                        f"GitHub {method} {path_only}: HTTP {error.code}{hint}",
                        status=error.code,
                        delivery=Delivery.UNKNOWN
                        if write and error.code >= 500
                        else Delivery.REJECTED,
                    ) from error
            except (OSError, ValueError, http.client.HTTPException) as error:
                if attempt == attempts - 1:
                    raise APIError(
                        f"GitHub {method} failed: {type(error).__name__}",
                        delivery=Delivery.UNKNOWN if write else Delivery.REJECTED,
                    ) from error
            pause: float = 2**attempt
            if self.deadline:
                pause = min(pause, self.deadline.remaining())
            time.sleep(pause)
        raise APIError("GitHub request exhausted")

    def get(self, path: str) -> Any:
        return self.request(path)[0]

    def post(self, path: str, data: Any) -> Any:
        return self.request(path, "POST", data)[0]

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        result: list[Any] = []
        visited: set[str] = set()
        next_path: str | None = path + ("&" if "?" in path else "?") + "per_page=100"
        while next_path:
            if next_path in visited:
                raise APIError("cyclic pagination link")
            visited.add(next_path)
            data, headers = self.request(next_path)
            page = data.get(field) if field and isinstance(data, dict) else data
            if not isinstance(page, list):
                raise APIError("expected a complete GitHub list")
            result.extend(page)
            match = NEXT.search(headers.get("Link", ""))
            next_path = match.group(1) if match else None
        return result

    def threads(self, repo: str, number: int) -> list[dict[str, Any]]:
        owner, name = repo.split("/")
        cursor: str | None = None
        result: list[dict[str, Any]] = []
        query = """query($owner:String!,$name:String!,$n:Int!,$cursor:String){
          repository(owner:$owner,name:$name){pullRequest(number:$n){
            reviewThreads(first:100,after:$cursor){pageInfo{hasNextPage endCursor}
              nodes{id isResolved isOutdated viewerCanResolve resolvedBy{__typename login}
                comments(first:1){nodes{databaseId}}}}}}}"""
        while True:
            variables = {"owner": owner, "name": name, "n": number, "cursor": cursor}
            data = self.post("/graphql", {"query": query, "variables": variables})
            if not isinstance(data, dict) or data.get("errors"):
                raise APIError("GraphQL review threads failed")
            try:
                page = data["data"]["repository"]["pullRequest"]["reviewThreads"]
                result.extend(page["nodes"])
                if not page["pageInfo"]["hasNextPage"]:
                    return result
                following = page["pageInfo"]["endCursor"]
                if not following or following == cursor:
                    raise APIError("invalid GraphQL pagination cursor")
                cursor = following
            except (KeyError, TypeError) as error:
                raise APIError("incomplete GraphQL review threads") from error

    def resolve(self, thread: str) -> None:
        """Marks the review thread with this node ID resolved."""
        mutation = "mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{id}}}"
        data = self.post("/graphql", {"query": mutation, "variables": {"id": thread}})
        if not isinstance(data, dict) or data.get("errors"):
            said = (
                "; ".join(str(error.get("message")) for error in (data or {}).get("errors") or [])
                if isinstance(data, dict)
                else ""
            )
            raise APIError(f"GraphQL resolve failed: {said or 'no answer'}")

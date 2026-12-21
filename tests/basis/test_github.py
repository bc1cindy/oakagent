import http.client
import http.server
import io
import json
import threading
import urllib.error
import urllib.request
from email.message import Message

import pytest

import fakes
from oakagent.basis import audit, clock, errors, github, identity

BOT = identity.Token("reviewer-bot", "secret")
AGENT = "test-agent/1"


class Response:
    def __init__(self, data, headers=None):
        self.body = json.dumps(data).encode()
        self.headers = headers or {}
        self.status = 200

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(github.time, "sleep", lambda s: None)


def test_pages_traverses_all():
    replies = iter(
        [Response([1], {"Link": '<https://api.github.com/page2>; rel="next"'}), Response([2])]
    )
    api = github.GitHub(BOT, user_agent=AGENT, opener=lambda *a, **kw: next(replies))
    assert api.pages("/page1") == [1, 2]


def test_pages_reads_a_field():
    api = github.GitHub(BOT, user_agent=AGENT, opener=lambda *a, **kw: Response({"items": [1, 2]}))
    assert api.pages("/search", "items") == [1, 2]


def test_http_error_is_not_an_empty_list():
    opener, _ = scripted(http_error(403))
    with pytest.raises(github.APIError):
        github.GitHub(BOT, user_agent=AGENT, opener=opener).pages("/repos")


def test_a_lost_post_is_not_retried_and_may_have_landed():
    attempts = []

    def failure(*a, **kw):
        attempts.append(1)
        raise TimeoutError("lost response")

    with pytest.raises(github.APIError) as error:
        github.GitHub(BOT, user_agent=AGENT, opener=failure).post("/reviews", {})
    assert error.value.delivery is github.Delivery.UNKNOWN
    assert len(attempts) == 1


def test_cross_origin_pagination_is_rejected():
    link = {"Link": '<https://evil.invalid/steal>; rel="next"'}
    api = github.GitHub(BOT, user_agent=AGENT, opener=lambda *a, **kw: Response([], link))
    with pytest.raises(github.APIError):
        api.pages("/page")


def sent_headers(client_for):
    seen = []

    def opener(req, timeout):
        seen.append(req)
        return Response({})

    client_for(opener).get("/user")
    return seen[0]


def test_request_sends_identity_token():
    req = sent_headers(lambda opener: github.GitHub(BOT, user_agent=AGENT, opener=opener))
    assert req.get_header("Authorization") == "Bearer secret"


def test_the_client_sends_the_user_agent_it_was_given():
    req = sent_headers(lambda opener: github.GitHub(BOT, user_agent="x/1", opener=opener))
    assert req.get_header("User-agent") == "x/1"


def http_error(code, headers=None, body=b""):
    message = Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return urllib.error.HTTPError(
        "https://api.github.com/x", code, "err", message, io.BytesIO(body)
    )


def scripted(*steps):
    """An opener that raises or returns each step in turn, counting its calls."""
    calls = []
    remaining = iter(steps)

    def opener(req, timeout):
        calls.append(timeout)
        step = next(remaining)
        if isinstance(step, Exception):
            raise step
        return step

    return opener, calls


def test_get_retries_and_succeeds_on_a_later_attempt():
    opener, calls = scripted(http_error(503), OSError("reset"), Response({"ok": 1}))
    assert github.GitHub(BOT, user_agent=AGENT, opener=opener).get("/x") == {"ok": 1}
    assert len(calls) == 3


def test_a_truncated_response_is_read_again():
    cut = Response([1])
    cut.read = lambda: (_ for _ in ()).throw(http.client.IncompleteRead(b"[", 2))
    replies = iter([cut, Response([1])])
    api = github.GitHub(BOT, user_agent=AGENT, opener=lambda *a, **kw: next(replies))
    assert api.get("/repos") == [1]


def test_get_gives_up_after_three_attempts():
    opener, calls = scripted(http_error(502), http_error(502), http_error(502))
    with pytest.raises(github.APIError) as error:
        github.GitHub(BOT, user_agent=AGENT, opener=opener).get("/x")
    assert (error.value.status, len(calls)) == (502, 3)


def test_a_graphql_read_is_retried_as_a_read_and_a_mutation_is_not():
    query, mutation = "query { viewer { login } }", "mutation { resolveReviewThread }"
    opener, calls = scripted(http_error(502), Response({"data": {}}))
    assert github.GitHub(BOT, user_agent=AGENT, opener=opener).post("/graphql", {"query": query})
    assert len(calls) == 2
    opener, calls = scripted(http_error(502), Response({"data": {}}))
    with pytest.raises(github.APIError):
        github.GitHub(BOT, user_agent=AGENT, opener=opener).post("/graphql", {"query": mutation})
    assert len(calls) == 1


@pytest.mark.parametrize(("code", "hint"), [(401, "token was refused"), (404, "cannot see")])
def test_a_refused_token_or_unseen_item_says_why(code, hint):
    opener, _ = scripted(http_error(code))
    with pytest.raises(github.APIError, match=f"GET /x: HTTP {code} .*{hint}"):
        github.GitHub(BOT, user_agent=AGENT, opener=opener).get("/x")


def test_forbidden_with_retry_after_is_retried():
    opener, calls = scripted(http_error(403, {"Retry-After": "1"}), Response([]))
    assert github.GitHub(BOT, user_agent=AGENT, opener=opener).get("/x") == []
    assert len(calls) == 2


def test_plain_forbidden_is_not_retried():
    opener, calls = scripted(http_error(403))
    with pytest.raises(github.APIError):
        github.GitHub(BOT, user_agent=AGENT, opener=opener).get("/x")
    assert len(calls) == 1


def slept(monkeypatch) -> list[float]:
    pauses: list[float] = []
    monkeypatch.setattr(github.time, "sleep", pauses.append)
    return pauses


@pytest.mark.parametrize(
    ("headers", "pause"),
    [
        ({"Retry-After": "30"}, 30),
        ({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1000040"}, 40),
    ],
)
def test_a_rate_limit_is_waited_out_as_github_asks(monkeypatch, headers, pause):
    pauses = slept(monkeypatch)
    monkeypatch.setattr(github.time, "time", lambda: 1_000_000)
    opener, calls = scripted(http_error(403, headers), Response([]))
    assert github.GitHub(BOT, user_agent=AGENT, opener=opener).get("/x") == []
    assert (len(calls), pauses) == (2, [pause])


@pytest.mark.parametrize(
    "headers",
    [
        {"Retry-After": "600"},
        {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1003600"},
    ],
)
def test_a_long_rate_limit_ends_the_work_at_once(monkeypatch, headers):
    pauses = slept(monkeypatch)
    monkeypatch.setattr(github.time, "time", lambda: 1_000_000)
    opener, calls = scripted(http_error(403, headers))
    with pytest.raises(github.Limited):
        github.GitHub(BOT, user_agent=AGENT, opener=opener).get("/x")
    assert (len(calls), pauses) == (1, [])


@pytest.mark.parametrize(
    "steps",
    [
        [http_error(403, {"X-RateLimit-Remaining": "0"})] * 3,
        [http_error(403, {"Retry-After": "1"})] * 3,
        [http_error(429)] * 3,
    ],
)
def test_a_rate_limit_is_told_apart_from_a_refusal(steps):
    opener, _ = scripted(*steps)
    with pytest.raises(github.Limited):
        github.GitHub(BOT, user_agent=AGENT, opener=opener).get("/x")


SECONDARY = b'{"message": "You have exceeded a secondary rate limit."}'


def test_a_secondary_rate_limit_waits_a_minute_and_then_ends_the_work(monkeypatch):
    pauses = slept(monkeypatch)
    limited = http_error(403, {"X-RateLimit-Remaining": "4000"}, SECONDARY)
    opener, calls = scripted(limited, Response([]))
    assert github.GitHub(BOT, user_agent=AGENT, opener=opener).get("/x") == []
    assert (len(calls), pauses) == (2, [60])
    opener, _ = scripted(*[http_error(403, body=SECONDARY) for _ in range(3)])
    with pytest.raises(github.Limited):
        github.GitHub(BOT, user_agent=AGENT, opener=opener).get("/x")
    opener, calls = scripted(http_error(403, body=SECONDARY))
    with pytest.raises(github.Limited):
        github.GitHub(BOT, user_agent=AGENT, opener=opener).post("/reviews", {})
    assert len(calls) == 1


def test_a_rate_limited_write_is_not_waited_for():
    opener, calls = scripted(http_error(429, {"Retry-After": "1"}))
    with pytest.raises(github.Limited):
        github.GitHub(BOT, user_agent=AGENT, opener=opener).post("/reviews", {})
    assert len(calls) == 1


def test_a_post_server_error_may_have_landed_and_is_not_retried():
    opener, calls = scripted(http_error(500))
    with pytest.raises(github.APIError) as error:
        github.GitHub(BOT, user_agent=AGENT, opener=opener).post("/reviews", {})
    assert error.value.delivery is github.Delivery.UNKNOWN
    assert len(calls) == 1


def test_a_post_client_error_was_rejected():
    opener, _ = scripted(http_error(422))
    with pytest.raises(github.APIError) as error:
        github.GitHub(BOT, user_agent=AGENT, opener=opener).post("/reviews", {})
    assert error.value.delivery is github.Delivery.REJECTED


@pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
def test_a_dry_client_refuses_every_write_before_the_network(method):
    opener, calls = scripted()
    api = github.GitHub(BOT, user_agent=AGENT, opener=opener, dry=True)
    with pytest.raises(github.DryRun):
        api.request("/repos/acme/widget/pulls/7/reviews", method, {"body": "x"})
    assert calls == []


def test_a_dry_client_still_reads():
    opener, _ = scripted(Response({"ok": 1}), Response({"data": {}}))
    api = github.GitHub(BOT, user_agent=AGENT, opener=opener, dry=True)
    assert api.get("/x") == {"ok": 1}
    assert api.post("/graphql", {"query": "query { viewer { login } }"}) == {"data": {}}
    for document in (
        " mutation { resolveReviewThread }",
        "# c\nmutation{x}",
        "query A{a} mutation B{b}",
    ):
        with pytest.raises(github.DryRun):
            api.post("/graphql", {"query": document})


def test_deadline_bounds_the_request_timeout():
    opener, calls = scripted(Response({}))
    github.GitHub(BOT, user_agent=AGENT, deadline=clock.Deadline(5), opener=opener).get("/x")
    assert 0 < calls[0] <= 5


def test_expired_deadline_stops_the_request():
    opener, calls = scripted(Response({}))
    with pytest.raises(errors.Expired):
        github.GitHub(BOT, user_agent=AGENT, deadline=clock.Deadline(0), opener=opener).get("/x")
    assert calls == []


def thread_page(nodes, more=False, cursor=None):
    info = {"hasNextPage": more, "endCursor": cursor}
    page = {"reviewThreads": {"pageInfo": info, "nodes": nodes}}
    return Response({"data": {"repository": {"pullRequest": page}}})


def test_threads_follow_the_cursor():
    opener, calls = scripted(thread_page([{"id": 1}], True, "c1"), thread_page([{"id": 2}]))
    assert github.GitHub(BOT, user_agent=AGENT, opener=opener).threads("acme/widget", 7) == [
        {"id": 1},
        {"id": 2},
    ]
    assert len(calls) == 2


def test_threads_reject_a_repeated_cursor():
    opener, _ = scripted(thread_page([], True, "c1"), thread_page([], True, "c1"))
    with pytest.raises(github.APIError, match="cursor"):
        github.GitHub(BOT, user_agent=AGENT, opener=opener).threads("acme/widget", 7)


def test_threads_reject_a_missing_cursor():
    opener, _ = scripted(thread_page([], True, None))
    with pytest.raises(github.APIError, match="cursor"):
        github.GitHub(BOT, user_agent=AGENT, opener=opener).threads("acme/widget", 7)


def test_threads_reject_graphql_errors():
    opener, _ = scripted(Response({"errors": [{"message": "no"}]}))
    with pytest.raises(github.APIError):
        github.GitHub(BOT, user_agent=AGENT, opener=opener).threads("acme/widget", 7)


def test_threads_reject_an_incomplete_reply():
    opener, _ = scripted(Response({"data": {}}))
    with pytest.raises(github.APIError, match="incomplete"):
        github.GitHub(BOT, user_agent=AGENT, opener=opener).threads("acme/widget", 7)


@pytest.mark.parametrize(
    "body",
    [
        "the key is ghp_" + "a" * 36,
        "github_pat_" + "B" * 30,
        "sk-ant-oat01-" + "c" * 40,
        "OPENAI sk-proj-" + "d" * 40,
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "token eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlLXZhbHVl",
        "![x](https://outside.example/p.png?d=secret)",
        '<img src="//outside.example/p.png">',
        "![x][r]\n\n[r]: https://outside.example/p.png",
        "```\nquoted\n```\n![x](https://outside.example/p.png)",
        '![a][r]\n\n[r]: https://outside.example/x.png "t"',
        "> ![a][r]\n>\n> [r]: <https://outside.example/x y.png>",
        "![a](&#104;ttps://outside.example/x.png)",
        '<img src="&#104;ttps://outside.example/x.png">',
        "Note the ``` marker.\n\n![a](https://outside.example/x.png)",
        "a ~~~ ![a](https://outside.example/x.png) ~~~ b",
        "```\n![a](https://outside.example/x.png)",
        "  ```\nx\n```\n![a](https://outside.example/x.png)\n```",
        "<!--\n```\n-->\n<img src=https://outside.example/x.png>\n```",
        '<img alt="`" src="https://outside.example/x.png"> `',
        "# h `\n`a` <img src=https://outside.example/x.png> `b`",
        "| a | b |\n|---|---|\n| a ` | <img src=https://outside.example/x.png> | b ` |",
        # Where GitHub's parser reads no code: after a backtick a link or an unclosed run took.
        "[a](x`) <img src=https://outside.example/x.png> `",
        "https://a.example/`<img src=https://outside.example/x.png>`",
        "```` `a` `<img src=https://outside.example/x.png>`",
        "- ```\n  ```\n  <img src=https://outside.example/x.png>\n  ```",
        "- a\n  ```\n<img src=https://outside.example/x.png>\n  ```",
        "<div>\n\u00a0\n```\n<img src=https://outside.example/x.png>\n```",
        "<pre>\n\n`<img src=https://outside.example/x.png>`\n\n</pre>",
        # Two addresses with no space between them.
        "[a](x)![b](https://outside.example/x.png)",
        '<b> src="x <img src=https://outside.example/x.png>"',
        "![b](https://github.com/" + "a" * 600 + ")",
        "> <div>\n> `<img src=https://outside.example/x.png>`",
        "![a [b](c]d) e](https://outside.example/x.png)",
        "![a `]` b](https://outside.example/x.png)",
        "![a](https:\\/\\/outside.example/x.png)",
        "![a](https:outside.example/x.png)",
        '<img src="ht\ntps://outside.example/x.png">',
        '<img srcset="a.png 1x, https://outside.example/b.png 2x">',
        # A backslash stands as written in an attribute, where a browser reads it as a slash.
        '<img src="https://outside.example\\@github.com/x.png">',
        '<img src="\\\\outside.example/x.png">',
        "![a](https://outside.example%23.github.com/x.png)",
    ],
)
def test_a_write_carrying_a_credential_or_an_outside_image_is_never_sent(body):
    sent = []
    api = github.GitHub(BOT, user_agent=AGENT, opener=lambda *a, **kw: sent.append(a))
    with pytest.raises(github.APIError, match="refusing to post") as raised:
        api.post("/repos/acme/widget/issues/1/comments", {"body": body})
    assert raised.value.delivery is github.Delivery.REJECTED
    assert sent == []


def test_a_write_carrying_the_client_s_own_token_is_never_sent():
    # A token of a form `CREDENTIAL` does not list, as an enterprise server may issue.
    secret = "v1.0123456789abcdef0123456789abcdef"
    bot = identity.Token("reviewer-bot", secret)
    sent = []
    api = github.GitHub(bot, user_agent=AGENT, opener=lambda *a, **kw: sent.append(a))
    with pytest.raises(github.APIError, match="refusing to post a credential"):
        api.post("/repos/acme/widget/issues/1/comments", {"body": f"it printed {secret} here"})
    assert sent == []
    # A token too short to tell from a word refuses nothing.
    assert github.refused({"body": "token in use"}, "token") is None


# What every posted comment ends with.
FOOT = "\n\n<sub><code>oakagent</code></sub>\n<!-- oakagent:reply 0123 -->"


@pytest.mark.parametrize(
    "body",
    [
        "rename `sk-` prefixed keys",
        "![diagram](https://user-images.githubusercontent.com/1/a.png)",
        "![diagram](https://github.com/acme/widget/raw/main/a.png)",
        "![diagram](https://github.com/acme/widget/raw/main/a\\_b%20c.png)",
        "see [the docs](https://outside.example/docs)",
        'set `<img src="https://cdn.example/a.png">` lazily',
        '```html\n<img src="https://cdn.example/a.png">\n```',
        "```\n![x](https://outside.example/p.png)\n```",
        "~~~~md\n[r]: https://outside.example/p.png\n![x][r]\n~~~~",
        "see [the docs](https://outside.example/docs) and `vec![1]`",
        *(
            said + FOOT
            for said in (
                "Badge `![b](https://img.example/x.png)` is broken.",
                'The tag `<img src="https://cdn.example/a.png">` has no `alt`.',
                'The tag `<script src="https://cdn.example/a.js">` has no integrity.',
                'Do:\n\n```suggestion\n<img src="https://cdn.example/a.png" alt="x">\n```',
                'Do:\n\n- this\n  ```html\n  <img src="https://cdn.example/a.png">\n  ```',
                'Not `a || b` but `<img src="https://cdn.example/a.png">`.',
                "The code sets `src = url`, and src = https://cdn.example/a.js.",
                'A stray ` and &lt;img src="https://cdn.example/a.png">.',
            )
        ),
    ],
)
def test_a_write_of_review_prose_is_sent(body):
    api = github.GitHub(BOT, user_agent=AGENT, opener=lambda *a, **kw: Response({"id": 1}))
    assert api.post("/repos/acme/widget/issues/1/comments", {"body": body}) == {"id": 1}


def test_a_landed_write_the_log_cannot_take_keeps_its_record_pending(tmp_path, monkeypatch):
    log = tmp_path / "audit.jsonl"
    landed = Response({"id": 1})
    api = github.GitHub(BOT, user_agent=AGENT, opener=lambda *a, **kw: landed, audit=log)
    sound = audit.append

    def busy(path, record):
        raise OSError("read-only file system")

    monkeypatch.setattr(audit, "append", busy)
    assert api.post("/repos/a/b/issues/1/comments", {"body": "looks good"}) == {"id": 1}
    assert not log.exists() and audit.verify(log)["pending"] == 1
    assert fakes.events_of(tmp_path) == []
    monkeypatch.setattr(audit, "append", sound)
    api.post("/repos/a/b/issues/2/comments", {"body": "again"})
    paths = [json.loads(line)["path"] for line in log.read_text().splitlines()]
    assert paths == ["/repos/a/b/issues/1/comments", "/repos/a/b/issues/2/comments"]
    assert audit.verify(log)["state"] == "intact"


def test_every_write_is_chained_in_the_audit_log_and_a_read_is_not(tmp_path):
    log = tmp_path / "audit.jsonl"
    api = github.GitHub(BOT, user_agent=AGENT, opener=lambda *a, **kw: Response({}), audit=log)
    api.get("/repos/a/b")
    api.post("/repos/a/b/issues/1/comments", {"body": "looks good"})
    with pytest.raises(github.APIError):
        github.GitHub(BOT, user_agent=AGENT, opener=lambda *a, **kw: _lost(), audit=log).post(
            "/repos/a/b/pulls/1/reviews", {"event": "COMMENT"}
        )
    sent, failed = [json.loads(line) for line in log.read_text().splitlines()]
    assert (sent["method"], sent["path"], sent["outcome"]) == (
        "POST",
        "/repos/a/b/issues/1/comments",
        "sent",
    )
    # The body is kept as a digest, so a private comment stays out of the log.
    assert (
        sent["body"] == audit.digest({"body": "looks good"}) and "looks good" not in log.read_text()
    )
    assert failed["outcome"].startswith("failed:") and failed["prev"] == sent["hash"]
    assert audit.verify(log)["intact"]
    told = fakes.events_of(tmp_path)
    assert [(e["kind"], e["path"], e["outcome"], e["record"]) for e in told] == [
        ("github-write", "/repos/a/b/issues/1/comments", "sent", sent["hash"]),
        ("github-write", "/repos/a/b/pulls/1/reviews", "failed", failed["hash"]),
    ]


def _lost():
    raise TimeoutError("lost response")


@pytest.mark.parametrize("stop", [SystemExit, KeyboardInterrupt])
def test_a_write_stopped_before_its_answer_is_read_is_logged(tmp_path, stop):
    log = tmp_path / "audit.jsonl"

    class Cut(Response):
        def read(self, *_):
            raise stop

    api = github.GitHub(BOT, user_agent=AGENT, opener=lambda *a, **kw: Cut({}), audit=log)
    with pytest.raises(stop):
        api.post("/repos/a/b/issues/1/comments", {"body": "looks good"})
    (record,) = (json.loads(line) for line in log.read_text().splitlines())
    assert record["outcome"].startswith(f"failed: {stop.__name__}")
    assert [e["outcome"] for e in fakes.events_of(tmp_path)] == ["failed"]


def test_a_write_refused_for_the_rate_limit_as_the_run_stops_is_logged(tmp_path):
    log = tmp_path / "audit.jsonl"
    stop = threading.Event()

    def refused(request, **options):
        stop.set()
        raise urllib.error.HTTPError(request.full_url, 429, "slow down", Message(), io.BytesIO())

    api = github.GitHub(BOT, user_agent=AGENT, opener=refused, audit=log)
    api = api.within(clock.Deadline(60, stop=stop))
    with pytest.raises(github.Limited):
        api.post("/repos/a/b/issues/1/comments", {"body": "x"})
    assert "rate limited" in json.loads(log.read_text())["outcome"]
    with pytest.raises(errors.Expired):
        api.post("/repos/a/b/issues/2/comments", {"body": "x"})
    assert len(log.read_text().splitlines()) == 1


def test_a_body_with_a_lone_surrogate_is_logged(tmp_path):
    log = tmp_path / "audit.jsonl"
    api = github.GitHub(BOT, user_agent=AGENT, opener=lambda *a, **kw: Response({}), audit=log)
    api.post("/repos/a/b/issues/1/comments", {"body": "\ud800"})
    assert audit.verify(log)["records"] == 1


@pytest.mark.parametrize(
    ("target", "followed"),
    [
        ("https://api.github.com/y", True),
        ("https://elsewhere.example/y", False),
        ("http://api.github.com/y", False),
        ("https://api.github.com:8443/y", False),
    ],
)
def test_a_redirect_is_followed_only_within_the_scheme_and_host(target: str, followed: bool):
    handler = github.SameOriginRedirect()
    request = urllib.request.Request(
        "https://api.github.com/x", headers={"Authorization": "Bearer t"}
    )
    if followed:
        again = handler.redirect_request(request, io.BytesIO(), 302, "Found", Message(), target)
        assert again is not None and again.full_url == target
    else:
        with pytest.raises(github.APIError, match="cross-origin"):
            handler.redirect_request(request, io.BytesIO(), 302, "Found", Message(), target)


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_a_redirected_write_is_not_sent_as_a_read_nor_recorded_as_sent(tmp_path, code: int):
    asked: list[tuple[str, str]] = []

    class Moved(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            asked.append(("POST", self.path))
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(code)
            self.send_header("Location", "/repos/a/renamed/issues/1/comments")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            asked.append(("GET", self.path))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"[]")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Moved)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log = tmp_path / "audit.jsonl"
    api = github.GitHub(
        BOT, f"http://127.0.0.1:{server.server_address[1]}", user_agent=AGENT, audit=log
    )
    try:
        with pytest.raises(github.APIError, match=f"HTTP {code}") as raised:
            api.post("/repos/a/b/issues/1/comments", {"body": "looks good"})
        assert api.get("/repos/a/b/issues/1/comments") == []
    finally:
        server.shutdown()
        server.server_close()
    assert raised.value.status == code and raised.value.delivery is github.Delivery.REJECTED
    assert asked == [
        ("POST", "/repos/a/b/issues/1/comments"),
        ("GET", "/repos/a/b/issues/1/comments"),
    ]
    (record,) = (json.loads(line) for line in log.read_text().splitlines())
    assert record["outcome"].startswith("failed:")


def test_a_spent_graphql_limit_ends_the_tick_as_a_rest_one_does():
    spent = {"data": None, "errors": [{"type": "RATE_LIMITED", "message": "exceeded"}]}
    opener, calls = scripted(Response(spent), Response(spent))
    api = github.GitHub(BOT, user_agent=AGENT, opener=opener)
    with pytest.raises(github.Limited):
        api.threads("acme/widget", 7)
    with pytest.raises(github.Limited):
        api.resolve("T1")
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("api", "graphql"),
    [
        ("https://api.github.com", "https://api.github.com/graphql"),
        ("https://git.example.com/api/v3", "https://git.example.com/api/graphql"),
    ],
)
def test_graphql_is_asked_where_each_github_serves_it(api: str, graphql: str):
    asked = []

    def opener(request, timeout):
        asked.append(request.full_url)
        return Response({"data": {}})

    client = github.GitHub(BOT, api, user_agent=AGENT, opener=opener)
    client.post("/graphql", {"query": "query { viewer { login } }"})
    client.get("/user")
    assert asked == [graphql, f"{api}/user"]


@pytest.mark.parametrize(
    ("api", "web"),
    [
        ("https://api.github.com", "https://github.com"),
        ("https://git.example.com/api/v3", "https://git.example.com"),
        ("https://git.example.com:8443/api/v3/", "https://git.example.com:8443"),
    ],
)
def test_the_web_root_is_on_the_host_of_the_api(api: str, web: str):
    assert github.web(api) == web

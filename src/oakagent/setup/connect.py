"""`oakagent connect`: gets the model key from OpenRouter through the browser, with PKCE and a
callback on the loopback, and the GitHub token from GitHub's token page filled in, so nobody copies
a key from a guide.

A secret goes where `secret set` puts it and never into an argument, the output or a log.
"""

import base64
import getpass
import hashlib
import hmac
import http.server
import io
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import IO, Any, cast

import oakagent
from oakagent import config
from oakagent.basis import errors, github, identity
from oakagent.runtimes import configured, provider
from oakagent.setup import checkup, secret, wizard

# The shape `connect openrouter --json` prints; see `cli._show`.
SCHEMA_VERSION = 1
AUTH_PAGE = "https://openrouter.ai/auth"
EXCHANGE_URL = "https://openrouter.ai/api/v1/auth/keys"
_CHOICE = wizard.PROVIDERS["openrouter"]
BASE_URL = _CHOICE.base_url
OPENROUTER = {
    "id": _CHOICE.id,
    "npm": _CHOICE.npm,
    "base_url": BASE_URL,
    "api_key_env": _CHOICE.key_env,
}
PAGE = "oakagent got the key; you can close this tab.\n"
TIMEOUT = 300.0

# Returns the status and the decoded body of a JSON POST on a URL. It raises `OSError` when no
# answer came back.
Post = Callable[[str, Mapping[str, Any]], tuple[int, Any]]


def verifier() -> str:
    """Returns a fresh PKCE code verifier: 86 unreserved characters."""
    return secrets.token_urlsafe(64)


def challenge(verifier: str) -> str:
    """Returns the S256 code challenge of `verifier`: its SHA-256 in base64url without padding."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def auth_url(port: int, challenge: str, state: str, limit: float | None = None) -> str:
    """Returns OpenRouter's page that asks the person for a key labelled oakagent, spending at most
    `limit` dollars, and sends the browser back to the callback on `port`."""
    fields = {
        "callback_url": f"http://localhost:{port}/callback",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "key_label": "oakagent",
    }
    if limit is not None:
        fields["limit"] = f"{limit:g}"
    return f"{AUTH_PAGE}?{urllib.parse.urlencode(fields, quote_via=urllib.parse.quote)}"


def browser(url: str) -> bool:
    """Opens `url` in the default browser, with the launcher's output on stderr so it never mixes
    into JSON on stdout. Returns whether a browser took it."""
    sys.stdout.flush()
    held = os.dup(1)
    try:
        os.dup2(2, 1)
        return webbrowser.open(url)
    finally:
        os.dup2(held, 1)
        os.close(held)


class Callback(http.server.HTTPServer):
    """A server on 127.0.0.1 that takes the one request carrying the code and the expected state,
    and answers every other request with an error."""

    def __init__(self, state: str, port: int = 0) -> None:
        super().__init__(("127.0.0.1", port), _Back)
        self.state = state
        self.code: str | None = None

    @property
    def port(self) -> int:
        """Returns the port the server listens on."""
        return int(self.server_address[1])

    def wait(self, timeout: float = TIMEOUT) -> str:
        """Returns the code once the browser brings it back, and raises `ConfigError` after
        `timeout` seconds without it. The time is checked between requests: a local client
        that keeps one request open by sending it slowly holds the wait until it stops."""
        deadline = time.monotonic() + timeout
        while self.code is None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise errors.ConfigError(
                    f"OpenRouter sent no code back within {timeout:g} seconds; "
                    "run oakagent connect openrouter again"
                )
            self.timeout = left
            self.handle_request()
        return self.code


class _Back(http.server.BaseHTTPRequestHandler):
    # A connection that sends nothing must not hold the server past its deadline.
    timeout = 10

    def do_GET(self) -> None:
        """Takes the code from a request on /callback with the expected state, once."""
        server = cast(Callback, self.server)
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)
        code = query.get("code", [""])[0]
        state = query.get("state", [""])[0].encode()
        if url.path != "/callback":
            self.send_error(404)
            return
        if (
            not code
            or server.code is not None
            or not hmac.compare_digest(state, server.state.encode())
        ):
            self.send_error(400, "not the answer oakagent waits for")
            return
        server.code = code
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        """Logs nothing, since a request line holds the code."""


def post(url: str, body: Mapping[str, Any]) -> tuple[int, Any]:
    """Returns the status and the decoded JSON body of a JSON POST of `body` on `url`, or None for
    a body that is not JSON. A redirect to another host is refused."""
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": oakagent.USER_AGENT,
        },
        method="POST",
    )
    return provider.answered(request, 30)


def exchange(code: str, verifier: str, send: Post | None = None) -> str:
    """Returns the key OpenRouter gives for `code` and its `verifier`, asked through `send`, else
    `post`. A refusal or an answer without a key raises `ProviderError`."""
    sent = {"code": code, "code_verifier": verifier, "code_challenge_method": "S256"}
    try:
        status, body = (send or post)(EXCHANGE_URL, sent)
    except OSError as error:
        raise errors.ProviderError(f"no answer from {EXCHANGE_URL}: {error}") from error
    key = body.get("key") if isinstance(body, Mapping) else None
    if not 200 <= status < 300 or not isinstance(key, str) or not key.strip():
        raise errors.ProviderError(f"OpenRouter did not exchange the code (HTTP {status})")
    return key.strip()


def planned(home: Path, *, replace: bool = False) -> tuple[dict[str, Any], bool]:
    """Returns `agents.provider` set to OpenRouter with a key file, and whether that changes the
    config. A provider already on OpenRouter keeps its id, variable, key file and options. Another
    provider raises `ConfigError` unless `replace`, since its reviews would move to OpenRouter."""
    held = configured.shown(config.load(home / "config.json"))["agents"]["provider"]
    same = held["base_url"].rstrip("/") == BASE_URL
    if held["base_url"] and not same and not replace:
        raise errors.ConfigError(
            f"agents.provider is {held['id'] or held['base_url']}, not OpenRouter; pass --replace "
            "to move the reviews to OpenRouter",
            code="replace",
        )
    if not same:
        return OPENROUTER | {"api_key_file": "model-key"}, True
    kept = {k: v for k, v in held.items() if v not in (None, {})}
    wanted = kept | {
        "npm": OPENROUTER["npm"],
        "base_url": BASE_URL,
        "api_key_file": held["api_key_file"] or "model-key",
    }
    return wanted, wanted != kept


def store(home: Path, key: str, provider: Mapping[str, Any], change: bool) -> dict[str, Any]:
    """Writes `provider` as `agents.provider` when `change` says it differs, with a backup, then
    the key through `secret set model-key`. Returns the provider's id, its URL, the key's file and
    the `config set` result, or None."""
    assigned = None
    if change:
        assigned = configured.assign(home, "agents.provider", json.dumps(provider), recipe_ok=False)
    written = secret.put(home, "model-key", key)
    return {
        "provider": provider["id"],
        "base_url": BASE_URL,
        "key_file": written["path"],
        "config": assigned,
    }


def openrouter(
    home: Path,
    *,
    replace: bool = False,
    limit: float | None = None,
    port: int = 0,
    browse: Callable[[str], object] | None = None,
    send: Post | None = None,
    timeout: float = TIMEOUT,
) -> dict[str, Any]:
    """Asks OpenRouter for a key in the browser and stores it as `store` does. The page opens
    through `browse` unless it is None, and its link is printed either way, so it also works on a
    machine without a browser when the callback's port reaches it."""
    provider, change = planned(home, replace=replace)
    held = verifier()
    state = secrets.token_urlsafe(24)
    with Callback(state, port) as callback:
        url = auth_url(callback.port, challenge(held), state, limit)
        print(f"Open this page to give oakagent an OpenRouter key:\n{url}")
        print(f"Waiting up to {timeout:g} seconds for http://localhost:{callback.port}/callback")
        if browse is not None:
            browse(url)
        code = callback.wait(timeout)
    return store(home, exchange(code, held, send), provider, change)


def exchanged(
    home: Path, code: str, verifier: str, *, replace: bool = False, send: Post | None = None
) -> dict[str, Any]:
    """Exchanges a code that a browser brought back elsewhere, such as on the dashboard's machine,
    and stores the key as `store` does."""
    provider, change = planned(home, replace=replace)
    return store(home, exchange(code, verifier, send), provider, change)


def summary(found: Mapping[str, Any]) -> str:
    """Writes the result of `openrouter` for a person, with the next step."""
    lines = [f"OpenRouter key saved to {found['key_file']}"]
    if found["config"]:
        lines.append(configured.assigned(found["config"]))
    lines.append(
        "Next: oakagent models lists the model ids; set two with "
        "oakagent config set models.review ID and models.verify ID"
    )
    return "\n".join(lines)


def token_page(settings: config.Config) -> str:
    """Returns GitHub's page that creates the token for the configured owner, with the chat's
    permissions when the chat runs. A config without an owner raises `ConfigError`."""
    if not settings.github.owner:
        raise errors.ConfigError("github.owner is not set; the token page needs the owner")
    chat = settings.chat.run is not config.Running.OFF
    web = github.web(settings.github.api)
    return wizard.token_url(settings.github.owner, chat=chat, web=web)


def typed(stream: IO[str] | None = None) -> str:
    """Returns the token pasted on the terminal without echo, or the first line of `stream`, else
    of standard input, when it is not a terminal."""
    source: IO[str] = stream or sys.stdin
    line = getpass.getpass("Token: ") if source.isatty() else source.readline()
    return secret.read(io.StringIO(line))


def github_token(
    home: Path,
    *,
    paste: Callable[[], str] = typed,
    browse: Callable[[str], object] | None = None,
    connecting: checkup.Connect | None = None,
) -> dict[str, Any]:
    """Opens GitHub's token page through `browse` unless it is None, printing its link either way,
    stores the token `paste` returns through `secret set github-token`, and returns the page and
    the GitHub items of `check`, read through `connecting`, else `checkup.connect`."""
    settings = config.load(home / "config.json")
    url = token_page(settings)
    print(f"Create a token as {settings.identity.login} on this page and paste it here:\n{url}")
    if browse is not None:
        browse(url)
    secret.put(home, "github-token", paste())
    if os.environ.get(identity.TOKEN_ENV, "").strip():
        print(f"{identity.TOKEN_ENV} is set, so oakagent reads that token instead")
    return {
        "url": url,
        "check": checkup.github_items(home, settings, connecting or checkup.connect),
    }

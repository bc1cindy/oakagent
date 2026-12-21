"""The model provider's own list of models, read with the configured key, for `check` and
`models`."""

import dataclasses
import json
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

import oakagent
from oakagent.basis import config as coreconfig
from oakagent.basis import github

# Returns the status and the decoded body of a GET on a URL with these headers. It raises
# `OSError` when no answer came back.
Fetch = Callable[[str, Mapping[str, str]], tuple[int, Any]]
ANTHROPIC_VERSION = "2023-06-01"


def answered(request: urllib.request.Request, timeout: float) -> tuple[int, Any]:
    """Returns the status of the answer to `request` and its body decoded as JSON, or None for
    a body that is not JSON or that came with an error status. A redirect to another host is
    refused, and that or no answer within `timeout` seconds raises `OSError`."""
    opener = urllib.request.build_opener(github.SameOriginRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            status, payload = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, payload = error.code, b""
        error.close()
    except github.APIError as error:
        raise OSError(str(error)) from error
    try:
        return status, json.loads(payload) if payload else None
    except ValueError:
        return status, None


def fetch(url: str, headers: Mapping[str, str]) -> tuple[int, Any]:
    """Returns the status and the decoded JSON body of a GET on `url`, or None for a body that is
    not JSON. A redirect to another host is refused, so the key never leaves the provider."""
    return answered(urllib.request.Request(url, headers=dict(headers)), 20)


def headers(provider: coreconfig.Provider, key: str) -> dict[str, str]:
    """Returns the headers that carry `key` the way the provider takes it."""
    sent = {"Accept": "application/json", "User-Agent": oakagent.USER_AGENT}
    if provider.npm == "@ai-sdk/anthropic":
        return sent | {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION}
    return sent | {"Authorization": f"Bearer {key}"}


@dataclasses.dataclass(frozen=True)
class Listing:
    """What `GET {base_url}/models` answered: its status, None when nothing answered, the model
    ids it listed, None when it lists none, and why it failed."""

    status: int | None
    ids: tuple[str, ...] | None
    problem: str | None = None

    @property
    def refused(self) -> bool:
        """Says whether the provider refused the key."""
        return self.status in (401, 403)


def listing(provider: coreconfig.Provider, key: str, get: Fetch = fetch) -> Listing:
    """Returns the provider's list of models, asked with `key`. Every failure is a `Listing` with
    its `problem`, never an exception."""
    url = provider.base_url.rstrip("/") + "/models"
    try:
        status, body = get(url, headers(provider, key))
    except OSError as error:
        return Listing(None, None, f"no answer from {url}: {error}")
    if status in (401, 403):
        return Listing(status, None, f"the provider refused the key (HTTP {status})")
    if not 200 <= status < 300:
        return Listing(status, None, f"{url} answered HTTP {status}")
    data = body.get("data") if isinstance(body, Mapping) else None
    if not isinstance(data, list):
        return Listing(status, None, f"{url} answered without a list of models")
    found = (m.get("id") for m in data if isinstance(m, Mapping))
    return Listing(status, tuple(i for i in found if isinstance(i, str)))


def model_id(provider: coreconfig.Provider, model: str) -> str:
    """Returns the id the provider knows `model` by, without the `provider/` prefix OpenCode
    accepts."""
    return model.removeprefix(f"{provider.id}/")

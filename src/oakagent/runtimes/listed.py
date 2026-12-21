"""What the token and the provider can see, for choosing from lists instead of typing:
the owner's repositories, its people and the provider's models."""

from collections.abc import Mapping
from typing import Any

from oakagent.basis import errors, github
from oakagent.config import Config
from oakagent.review import pipeline
from oakagent.runtimes import provider

# The shape `repos`, `people` and `models` print with `--json`; see `cli._show`.
SCHEMA_VERSION = 1
# GitHub's role names, the strongest first, as a repository's `permissions` flags them.
ROLES = (("admin", "admin"), ("maintain", "maintain"), ("push", "write"), ("triage", "triage"))
# The association a login takes when several lists name it, the strongest first.
RANKS = ("OWNER", "MEMBER", "COLLABORATOR")


def visible(client: github.Client, settings: Config) -> list[dict[str, Any]]:
    """Returns the repositories the token sees: the owner's, every page of them, or with no owner
    the ones `github.repos` names and GitHub shows."""
    owner = settings.github.owner
    if owner is not None:
        return pipeline.owned(client, owner)[0]
    found = []
    for repo in settings.github.repos:
        try:
            found.append(client.get(f"/repos/{repo}"))
        except errors.Error as error:
            if getattr(error, "status", None) != 404:
                raise
    return found


def role(repo: Mapping[str, Any]) -> str | None:
    """Returns the token's strongest role on `repo`, or None when GitHub does not say."""
    flags = repo.get("permissions")
    if not isinstance(flags, Mapping):
        return None
    pull = "read" if flags.get("pull") else None
    return next((name for flag, name in ROLES if flags.get(flag)), pull)


def repos(client: github.Client, settings: Config) -> dict[str, Any]:
    """Returns the repositories the token sees, each with whether it is private or archived, the
    token's role and whether the reviews take it: named in `github.repos`, or that list empty."""
    named = {r.lower() for r in settings.github.repos}
    found = [
        {
            "full_name": repo["full_name"],
            "private": bool(repo.get("private")),
            "permission": role(repo),
            "archived": bool(repo.get("archived")),
            "selected": not named or repo["full_name"].lower() in named,
        }
        for repo in visible(client, settings)
    ]
    return {"owner": settings.github.owner, "repos": sorted(found, key=lambda r: r["full_name"])}


def people(client: github.Client, settings: Config) -> dict[str, Any]:
    """Returns the owner's people with their association: an organization's members and outside
    collaborators, or a user and the collaborators of each repository. Each says whether the
    reviews trust or skip it, and the logins the configuration names come too. A list GitHub
    refuses to this token goes under `unreadable`."""
    held = settings.github
    owner = held.owner
    found: dict[str, str | None] = {}
    unreadable: list[dict[str, str]] = []

    def take(path: str, association: str) -> None:
        try:
            listed = client.pages(path)
        except errors.Error as error:
            if getattr(error, "status", None) not in (403, 404):
                raise
            unreadable.append({"source": path, "error": str(error)})
            return
        for person in listed:
            login = person.get("login")
            if login and _stronger(association, found.get(login)):
                found[login] = association

    if owner is not None:
        if client.get(f"/users/{owner}").get("type") == "Organization":
            take(f"/orgs/{owner}/members", "MEMBER")
            take(f"/orgs/{owner}/outside_collaborators", "COLLABORATOR")
        else:
            found[owner] = "OWNER"
            for repo in visible(client, settings):
                take(f"/repos/{repo['full_name']}/collaborators?affiliation=direct", "COLLABORATOR")
    for login in (*held.trusted_authors, *held.skip_authors):
        found.setdefault(login, None)
    listed = [
        {
            "login": login,
            "association": association,
            "trusted": held.trusts_login(login, association),
            "skipped": login in held.skip_authors,
        }
        for login, association in sorted(found.items(), key=lambda pair: pair[0].lower())
    ]
    return {"owner": owner, "people": listed, "unreadable": unreadable}


def _stronger(association: str, held: str | None) -> bool:
    return held is None or RANKS.index(association) < RANKS.index(held)


def models(settings: Config, found: provider.Listing | None, problem: str | None) -> dict[str, Any]:
    """Returns the model ids the provider lists, each with the real name `models.names` gives an
    alias and whether review or verification runs on it. The configured ids come too, listed or
    not; with no listing, `listed` is null and `problem` says why."""
    given = settings.agents.provider
    review = provider.model_id(given, settings.models.review)
    verify = provider.model_id(given, settings.models.verify)
    ids = found.ids if found is not None else None
    problem = problem or (found.problem if found is not None else None)
    names = settings.models.names

    def entry(model: str) -> dict[str, Any]:
        name = names.get(model)
        return {
            "id": model,
            "name": name if isinstance(name, str) else None,
            "listed": None if ids is None else model in ids,
            "review": model == review,
            "verify": model == verify,
        }

    every = list(dict.fromkeys([*(ids or ()), review, verify]))
    return {"listed": ids is not None, "problem": problem, "models": [entry(m) for m in every]}


def summary(found: Mapping[str, Any]) -> str:
    """Returns a listing as text, one line per repository, person or model."""
    if "repos" in found:
        return "\n".join(_repo_line(r) for r in found["repos"])
    if "people" in found:
        lines = [_person_line(p) for p in found["people"]]
        return "\n".join([*lines, *(f"unreadable: {u['source']}" for u in found["unreadable"])])
    lines = [_model_line(m) for m in found["models"]]
    return "\n".join([*lines, *([f"not listed: {found['problem']}"] if found["problem"] else [])])


def _repo_line(repo: Mapping[str, Any]) -> str:
    notes = [repo["permission"] or "unknown role"]
    notes += [word for word in ("private", "archived") if repo[word]]
    mark = "*" if repo["selected"] else " "
    return f"{mark} {repo['full_name']} ({', '.join(notes)})"


def _person_line(person: Mapping[str, Any]) -> str:
    marks = [word for word in ("trusted", "skipped") if person[word]]
    association = person["association"] or "named in the config"
    return f"{person['login']} ({association}){': ' + ', '.join(marks) if marks else ''}"


def _model_line(model: Mapping[str, Any]) -> str:
    notes = [word for word in ("review", "verify") if model[word]]
    if model["name"]:
        notes.insert(0, f"named {model['name']}")
    if model["listed"] is False:
        notes.append("not listed")
    return f"{model['id']}{' (' + ', '.join(notes) + ')' if notes else ''}"

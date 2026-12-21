"""The draft pull request a ready fix of an issue opens. It goes from a branch on the bot's fork,
named for the change, onto the repository's default branch. Its title and description, like its
commit's, speak only of the code it changes."""

import re
from collections.abc import Mapping
from typing import Any

from oakagent.basis import errors, markdown

SLUG = 20
RESERVED = {"main", "master", "develop", "head", "trunk", "gh-pages"}
FILLER = {"a", "an", "the", "to", "of", "and", "or", "in", "on", "for", "it", "is", "be", "fix"}


def slug(value: Any) -> str | None:
    """Returns `value` when it names a branch as a fix does, else None. A fix's branch is one or
    two lowercase words joined by a hyphen, at most `SLUG` characters, and never a name in
    `RESERVED`."""
    if not isinstance(value, str) or len(value) > SLUG or value.lower() in RESERVED:
        return None
    return value if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)?", value) else None


def branch(wanted: Any, title: str) -> str:
    """Returns the branch a fix pushes to. The name the request stage gave wins. Otherwise the
    branch takes the first two title words outside `FILLER`, or the first of them, cut to `SLUG`
    characters when needed, and falls back to `fix`."""
    if found := slug(wanted):
        return found
    words = [w for w in re.findall(r"[a-z0-9]+", title.lower()) if w not in FILLER]
    tried = ["-".join(words[:2]), *words[:1], *(w[:SLUG] for w in words[:1])]
    return next((name for name in tried if slug(name)), "fix")


TITLE = 50
# A type prefix, the category of a change rather than the component it touches.
TYPED = re.compile(
    r"^(feat|fix|chore|docs|refactor|test|tests|style|perf|build|ci|revert)(\([^)]*\))?!?:", re.I
)
# Words of how a change was made and checked, which its description leaves out.
PROCESS = re.compile(
    r"\b(acceptance criteri\w*|criteri(on|a)|judges?|scored?|scores|rounds?|oakagent|verified)\b"
    r"|\bC\d+\b",
    re.I,
)


def described(value: Mapping[str, Any]) -> dict[str, Any]:
    """Returns the title, why and `closes` of a change, normalized. It raises `ContractError`
    unless they speak of the code alone: a one-line title of at most `TITLE` characters, with no
    type prefix and no full stop, and a why that names nothing of how the change was made or
    checked. Neither mentions an account, refers to an issue or links anywhere: they become a
    commit message, which is pushed as written."""
    title, why = " ".join(str(value["title"]).split()), str(value["why"]).strip()
    wrong = []
    if not title or len(title) > TITLE:
        wrong.append(f"title is 1 to {TITLE} characters, not {len(title)}")
    if TYPED.match(title):
        wrong.append("title has no type prefix such as feat: or fix:")
    if title.endswith("."):
        wrong.append("title has no full stop")
    if not why:
        wrong.append("why says why the code changes")
    if markdown.refers(title) or markdown.refers(why):
        wrong.append(
            "title and why mention no account, refer to no issue and hold no link, not even as code"
        )
    if found := sorted({m.group(0).lower() for m in PROCESS.finditer(why)}):
        wrong.append(f"why is about the code, not how it was made or checked: {', '.join(found)}")
    if wrong:
        raise errors.ContractError("; ".join(wrong))
    return {"title": title, "why": why, "closes": value["closes"] is True}


def message(said: Mapping[str, Any]) -> str:
    """Returns the commit message: the title, a blank line, then why the code changes."""
    return f"{said['title']}\n\n{said['why']}"


def request(
    repo: str, number: int, owner: str, base: str, said: Mapping[str, Any], name: str
) -> dict[str, Any]:
    """Returns the pull request: a draft from `owner`'s branch `name` onto `base` that
    maintainers may push to. Its body says why the code changes. A last line closes issue
    `number` when the change does all the issue asks, and otherwise names the change as part of
    it."""
    reference = "Closes" if said["closes"] else "Part of"
    return {
        "repo": repo,
        "branch": name,
        "head": f"{owner}:{name}",
        "base": base,
        "title": said["title"],
        "body": f"{markdown.inert(said['why'])}\n\n{reference} #{number}",
        "message": message(said),
        "draft": True,
        "maintainer_can_modify": True,
    }

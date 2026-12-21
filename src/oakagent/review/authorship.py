"""Who made a pull request's commits, compared with who made the commits an earlier review read.

A compromised account, or a contributor's infected machine, shows in how its commits are made
before it shows in their code: a signature that stops, a committer the author never used, or a
force-push that rewrites reviewed commits while keeping their messages and dates, so the branch
looks unchanged.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any

from oakagent.basis import text

# GitHub commits a change made on its website as this committer, and signs it.
WEB_FLOW = "noreply@github.com"
# The authors a sentence names, a login or an email. Whoever makes a commit writes its email, which
# may hold any text, and these sentences are posted.
_NAMED = re.compile(r"[A-Za-z0-9][\w.+@\[\]-]{0,99}", re.ASCII)


def _person(commit: Mapping[str, Any], role: str) -> Mapping[str, Any]:
    return (commit.get("commit") or {}).get(role) or {}


def author(commit: Mapping[str, Any]) -> str:
    """Returns who wrote a commit: the GitHub login it is linked to, else its author's email."""
    login = (commit.get("author") or {}).get("login")
    return login or str(_person(commit, "author").get("email") or "")


def committer(commit: Mapping[str, Any]) -> str:
    """Returns who committed a commit, as its name and email."""
    person = _person(commit, "committer")
    return f"{person.get('name', '')} <{person.get('email', '')}>"


def verified(commit: Mapping[str, Any]) -> bool:
    """Returns whether GitHub verified the commit's signature."""
    return ((commit.get("commit") or {}).get("verification") or {}).get("verified") is True


def described(commit: Mapping[str, Any]) -> dict[str, Any]:
    """Returns what a later review compares of a reviewed commit: its author, its message's
    digest and its dates."""
    return {
        "author": author(commit),
        "message": text.digest((commit.get("commit") or {}).get("message") or ""),
        "authored": _person(commit, "author").get("date"),
        "committed": _person(commit, "committer").get("date"),
    }


def changes(seen: Mapping[str, Any], commits: Sequence[Mapping[str, Any]]) -> list[str]:
    """Returns how the commits of a head changed identity since the commits recorded in `seen`,
    as `seen` returns it, one sentence each. A pull request never reviewed has none; on one that
    was, an author never seen before is one."""
    authors: Mapping[str, Any] = seen.get("authors") or {}
    reviewed: Mapping[str, Any] = seen.get("commits") or {}
    found = []
    for commit in commits:
        sha = commit.get("sha") or ""
        if sha in reviewed:
            continue
        who, short = author(commit), sha[:7]
        known = authors.get(who)
        name = who if _NAMED.fullmatch(who) else "an unnamed author"
        web = verified(commit) and WEB_FLOW in committer(commit)
        # Another account pushing to a reviewed branch is the change a takeover shows; a commit
        # made on GitHub's website, such as its update of the branch, is GitHub's own.
        if authors and known is None and not web:
            found.append(f"commit {short} is by {name}, never seen here")
        if known and known.get("verified") and not verified(commit):
            found.append(f"commit {short} by {name} is not signed, though every earlier one was")
        if known and not web and committer(commit) not in known.get("committers", ()):
            found.append(f"commit {short} by {name} has a committer never seen for them here")
        mine = described(commit)
        dated = mine["authored"] and mine["committed"]
        for old, was in reviewed.items():
            if dated and was == mine:
                found.append(
                    f"commit {short} rewrites the reviewed commit {old[:7]} with its message "
                    "and dates"
                )
    return found


def vouched(seen: Mapping[str, Any], commits: Sequence[Mapping[str, Any]]) -> bool:
    """Returns whether GitHub verified every commit of a head the commits recorded in `seen` do
    not hold, each authored and committed by one login that authored a reviewed commit, so the
    key that signed it belongs to that account."""
    authors: Mapping[str, Any] = seen.get("authors") or {}
    reviewed: Mapping[str, Any] = seen.get("commits") or {}
    new = [c for c in commits if (c.get("sha") or "") not in reviewed]

    def signed(commit: Mapping[str, Any]) -> bool:
        login = (commit.get("author") or {}).get("login")
        committed = (commit.get("committer") or {}).get("login")
        return verified(commit) and bool(login) and login in authors and committed == login

    return bool(new) and all(map(signed, new))


def seen(earlier: Mapping[str, Any], commits: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Returns `earlier`, the record of the commits reviewed before, with `commits` added."""
    authors = {k: dict(v) for k, v in (earlier.get("authors") or {}).items()}
    reviewed = dict(earlier.get("commits") or {})
    for commit in commits:
        who = author(commit)
        known = authors.setdefault(who, {"verified": True, "committers": []})
        known["verified"] = known["verified"] and verified(commit)
        if committer(commit) not in known["committers"]:
            known["committers"] = [*known["committers"], committer(commit)]
        reviewed[commit.get("sha") or ""] = described(commit)
    return {"authors": authors, "commits": reviewed}

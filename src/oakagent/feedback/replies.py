"""Replies in prose read by a model, for comments whose code was left untouched."""

from collections.abc import Callable, Mapping
from typing import Any

from oakagent import prompts
from oakagent.basis import disk, errors, stage, text
from oakagent.basis.privacy import Visibility
from oakagent.feedback.labels import (
    LABELS,
    QUOTE_LIMIT,
    Label,
    Outcome,
    SettledBy,
    Source,
    observe,
    revised,
    visibilities,
)
from oakagent.review.context import Context

READINGS = {
    "accepts": (Outcome.ACK, "a reply agrees; unchanged"),
    "rejects": (Outcome.PUSHBACK, "a reply objects; unchanged"),
    "unclear": (Outcome.NO_SIGNAL, "the replies neither agree nor object; unchanged"),
}

# Why a comment of a closed pull request whose every reply was withheld settles as no signal.
WITHHELD = "every reply was withheld over a private repository; unchanged"


def _replies_validator(items: Mapping[str, dict[str, Any]]) -> Callable[[Any, Any], Any]:
    def validate(value: Any, work: Any) -> Any:
        verdicts = value.get("comments") if isinstance(value, dict) else None
        if not isinstance(verdicts, dict) or set(verdicts) != set(items):
            told = f": {errors.unmatched(verdicts, items)}" if isinstance(verdicts, dict) else ""
            raise errors.ContractError(f"comment-replies needs a verdict for every comment{told}")
        for key, v in verdicts.items():
            with errors.located(f"comments[{key!r}]"):
                if not isinstance(v, dict) or v.get("verdict") not in READINGS:
                    raise errors.ContractError("each comment is accepts, rejects or unclear")
                if v["verdict"] == "unclear":
                    continue
                reply = next((r for r in items[key]["replies"] if r["id"] == v.get("reply")), None)
                words = v.get("quote")
                if (
                    not reply
                    or not isinstance(words, str)
                    or not words.strip()
                    or len(words) > QUOTE_LIMIT
                    or text.flat(words) not in text.flat(reply["body"])
                ):
                    raise errors.ContractError(
                        "accepts and rejects quote, word for word, the reply that decides"
                    )
        return value

    return validate


def read_replies(ctx: Context, per_tick: int = 10) -> dict[str, str]:
    """Reads the prose replies that decide a comment the code left untouched. A model reads them,
    and its verdict stands only with the deciding words quoted from the reply it names."""
    bot = ctx.config.identity.login
    labels = ctx.store.document(LABELS)

    def spoken(e: Label) -> list[Source]:
        # A passer-by's reply decides nothing. A reply stored without the mark of who is heard
        # counts only from a trusted login.
        trusts = ctx.config.github.trusts_login
        return [
            r
            for r in e.get("replies", [])
            if r.get("user") != bot and r.get("heard", trusts(r.get("user"), None))
        ]

    marked = [
        (k, e)
        for k, e in sorted(labels.read({}).items())
        if isinstance(e.get("settled"), dict)
        and e["settled"].get("needs_reading")
        and not e.get("deleted")
        # A fixed refusal already decided the comment.
        and not e.get("observed_grounds")
        # The outcome reader reads a closed comment whose line changed, code and replies alike.
        and not (
            e["settled"].get("final") and (e["settled"].get("signals") or {}).get("line_changed")
        )
        and spoken(e)
    ]
    hidden = visibilities(ctx)
    waiting: list[tuple[str, dict[str, Any]]] = []
    groups: dict[Visibility, dict[str, dict[str, Any]]] = {}
    withheld = 0
    silent: list[tuple[str, dict[str, Any]]] = []
    for k, e in marked:
        if len(waiting) == per_tick:
            break
        visibility = hidden(k.split("#", 1)[0], e)
        replies = [
            {"id": r["id"], "author": r.get("user"), "body": r.get("body", "")}
            for r in spoken(e)
            # Over a private repository the session reads only what trusted people wrote.
            if visibility is Visibility.PUBLIC or ctx.config.github.heard(r.get("user"), None, bot)
        ]
        # A comment whose every reply is withheld is not read: a session that saw none of them
        # could only call it unclear. It stays marked while its pull request is open, and is
        # settled as no signal once the pull request closes, so it does not wait forever.
        if not replies:
            if e["settled"].get("final"):
                silent.append((k, e))
            continue
        waiting.append((k, e))
        withheld += len(spoken(e)) - len(replies)
        groups.setdefault(visibility, {})[k] = {
            "id": k,
            "path": e.get("path"),
            "comment": e["comment"]["body"],
            "replies": replies,
        }
    verdicts: dict[str, Any] = {k: {"verdict": "unclear", "withheld": True} for k, _ in silent}
    for visibility, items in groups.items():
        trusted = visibility is Visibility.PRIVATE
        inputs = ctx.store.workdir("replies") / "input"
        inputs.mkdir()
        try:
            if trusted:
                stage.hold_trusted(
                    inputs, {"comments.json": list(items.values())}, {"comments": withheld}
                )
            else:
                disk.write(inputs / "comments.json", list(items.values()))
            prompt = prompts.message("comment-replies", bot=bot)
            result, _ = ctx.agent.run(
                inputs,
                "comment-replies",
                prompt,
                _replies_validator(items),
                with_references=False,
                holds=visibility,
                schema="comment-replies",
            )
        finally:
            disk.remove_tree(inputs.parent)
        verdicts.update(result["comments"])
    if not waiting and not silent:
        return {}
    read: dict[str, str] = {}
    with labels.mutate({}) as latest:
        for key, entry in [*waiting, *silent]:
            now = latest.get(key, {})
            # A discussion that moved while it was being read is read again from the next harvest.
            moved = (now.get("settled") or {}).get("mark") != entry["settled"]["mark"]
            if moved or now.get("observed_grounds"):
                continue
            v = verdicts[key]
            outcome, reason = READINGS[v["verdict"]]
            if v.get("withheld"):
                reason = WITHHELD
            reading = {k: v.get(k) for k in ("verdict", "reply", "quote") if v.get(k)}
            settled = now["settled"] | {
                "outcome": outcome,
                "how": reason,
                "needs_reading": False,
                "outcome_source": SettledBy.REPLIES,
                "read": reading,
            }
            now["settled"] = settled
            if settled["final"]:
                observe(now, outcome)
            # The reading is the harness's own, not a revision of the discussion.
            now["source_hash"] = revised(now)
            read[key] = outcome
    return read

"""The decision whether a trusted person's message asks for a change a fix could make. A cheap
stage of its own decides it, so the conversations check's classification stays as it is, and a
request that check reads as a question still reaches the fix."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any, TypedDict

from oakagent import prompts
from oakagent.basis import disk, errors, stage
from oakagent.basis.privacy import Visibility
from oakagent.fix import run
from oakagent.review.context import Context

STAGE = "fix-detect"
DOCUMENT = "fix-detect"


class Detected(TypedDict):
    """The stage's decision on one message. `change` is empty exactly when `asks_change` is
    false."""

    asks_change: bool
    change: str
    reason: str


def validate(value: Any, work: Path) -> Detected:
    """Returns the stage's answer, validated, with `change` stripped. Raises `ContractError` when
    `change` is given without `asks_change`, or the other way round, or the reason is blank."""
    if not isinstance(value, Mapping) or type(value.get("asks_change")) is not bool:
        raise errors.ContractError("asks_change is true or false")
    change, reason = value.get("change", ""), value.get("reason")
    if not isinstance(change, str) or bool(change.strip()) != value["asks_change"]:
        raise errors.ContractError("change names what is asked, and only when a change is asked")
    if not isinstance(reason, str) or not reason.strip():
        raise errors.ContractError("the decision gives its reason")
    return {"asks_change": value["asks_change"], "change": change.strip(), "reason": reason}


def detect(ctx: Context, case: run.Case) -> Detected:
    """Returns the stage's decision on one message. Over private code, as GitHub says the
    repository is now, the stage reads only the words of trusted people."""
    holds = Visibility.of(ctx.github.get(f"/repos/{case.repo}").get("private"))
    inputs = ctx.store.workdir(DOCUMENT) / "input"
    inputs.mkdir()
    try:
        disk.write(inputs / "meta.json", {"repo": case.repo})
        disk.write(inputs / "message.json", {"author": case.author, "body": case.body})
        conversation = dict(case.conversation)
        if holds is Visibility.PRIVATE:
            kept, left = ctx.config.github.kept(
                conversation.get("messages", []), ctx.identity.login, lambda m: (m["author"], None)
            )
            stage.hold_trusted(
                inputs, {"context.json": conversation | {"messages": kept}}, {"comments": left}
            )
        else:
            disk.write(inputs / "context.json", conversation)
        prompt = prompts.message(STAGE, bot=ctx.config.identity.login)
        agent = ctx.agent_for(ctx.config.fix.detect, {STAGE})
        value, _ = agent.run(
            inputs,
            STAGE,
            prompt,
            validate,
            with_references=False,
            repo=case.repo,
            holds=holds,
            schema=STAGE,
        )
        return value
    finally:
        disk.remove_tree(inputs.parent)

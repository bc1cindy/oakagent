"""The check of whether findings are still borne out by the code, from the findings and the code
alone."""

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from oakagent import prompts
from oakagent.basis import disk, errors
from oakagent.basis.privacy import Visibility
from oakagent.checks import claims
from oakagent.review.context import Context

STAGE = "followup-recheck"
VERDICTS = ("fixed", "present", "inconclusive")


def judged(
    ctx: Context, inputs: Path, findings: Sequence[dict[str, Any]], holds: Visibility
) -> dict[str, dict[str, Any]]:
    """Returns, for each finding, whether the tree at `inputs/repo` still has the defect it
    states: `fixed` with where the code does it right, `present` with the line that still has it,
    or `inconclusive`. No reply is given, so a claim that it was fixed cannot move the verdict."""
    disk.write(inputs / "findings.json", findings)
    ids = sorted(finding["id"] for finding in findings)

    def validate(value: Any, work: Path) -> Any:
        verdicts = value.get("verdicts") if isinstance(value, dict) else None
        if (
            not isinstance(verdicts, list)
            or sorted(str(v.get("id")) for v in verdicts if isinstance(v, dict)) != ids
        ):
            raise errors.ContractError(f"{STAGE} needs one verdict per finding")
        for v in verdicts:
            with errors.located(f"verdicts[{v['id']!r}]"):
                if v.get("verdict") not in VERDICTS:
                    raise errors.ContractError("each finding is fixed, present or inconclusive")
                if v["verdict"] != "inconclusive" and not claims.cited(
                    str(v.get("evidence", "")), work
                ):
                    raise errors.ContractError(
                        "a fixed or present finding cites path:line in the head"
                    )
        return value

    result, _ = ctx.agent.run(
        inputs,
        STAGE,
        prompts.message(STAGE, bot=ctx.identity.login),
        claims.as_given(inputs, validate),
        holds=holds,
        schema=STAGE,
        with_references=False,
    )
    return {
        v["id"]: {k: v[k] for k in ("verdict", "evidence", "reason", "left") if k in v}
        for v in result["verdicts"]
    }

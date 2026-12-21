"""The fix's request detection run over every message trusted people wrote, beside the
conversations check's own classification of it. It is research only and posts nothing."""

from collections import Counter
from concurrent import futures
from typing import Any

from oakagent.basis import errors
from oakagent.fix import detect, trigger
from oakagent.review.context import Context


def run(ctx: Context, workers: int = 2) -> dict[str, Any]:
    """Returns each recorded message by a trusted person with the detection's decision and the kind
    the conversations check gave it, and the count of each pair."""
    found = trigger.candidates(ctx.store, ctx.config.identity.login, trigger.trusted(ctx.config))
    kinds = trigger.kinds(ctx.store)

    def read(case: Any) -> dict[str, Any]:
        record = {
            "key": trigger.key(case),
            "kind": kinds.get(trigger.key(case)),
            "author": case.author,
            "body": case.body,
        }
        try:
            return record | dict(detect.detect(ctx, case))
        except errors.OPERATIONAL as error:
            return record | {"error": str(error)}

    with futures.ThreadPoolExecutor(workers) as pool:
        records = list(pool.map(read, [case for case, _ in found]))
    counts = Counter(f"{r['kind']}:{r.get('asks_change', 'error')}" for r in records)
    return {"records": records, "counts": dict(sorted(counts.items()))}

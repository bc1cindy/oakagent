"""Confidence intervals for rates."""

import math
import statistics
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

# The level of every interval oakagent reports. Each report that gives intervals states it as
# `level`.
LEVEL = 0.9


def _fraction(a: float, b: float, x: float) -> float:
    """Evaluates the continued fraction of the incomplete beta function by the modified Lentz
    method."""
    tiny = 1e-300
    c, d = 1.0, 1.0 - (a + b) * x / (a + 1)
    d = 1 / (d if abs(d) > tiny else tiny)
    total = d
    for m in range(1, 300):
        for step in (
            m * (b - m) * x / ((a + 2 * m - 1) * (a + 2 * m)),
            -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1)),
        ):
            d, c = 1 + step * d, 1 + step / c
            d, c = 1 / (d if abs(d) > tiny else tiny), c if abs(c) > tiny else tiny
            total *= d * c
        if abs(d * c - 1) < 1e-12:
            break
    return total


def beta_cdf(x: float, a: float, b: float) -> float:
    """Returns the regularized incomplete beta function I_x(a, b)."""
    if x <= 0 or x >= 1:
        return 0.0 if x <= 0 else 1.0
    front = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    )
    if x < (a + 1) / (a + b + 2):
        return front * _fraction(a, b, x) / a
    return 1 - front * _fraction(b, a, 1 - x) / b


def beta_quantile(p: float, a: float, b: float) -> float:
    """Returns the `p` quantile of Beta(`a`, `b`) by bisection on `beta_cdf`, to within
    2^-60."""
    low, high = 0.0, 1.0
    for _ in range(60):
        mid = (low + high) / 2
        low, high = (mid, high) if beta_cdf(mid, a, b) < p else (low, mid)
    return (low + high) / 2


# Below this many degrees of freedom a t quantile above one half overflows a float.
FEWEST_DF = 0.01


def t_quantile(p: float, df: float) -> float:
    """Returns the `p` quantile of Student's t with `df` degrees of freedom, infinite below
    `FEWEST_DF`. Holds only for `p` above one half."""
    if df < FEWEST_DF:
        return math.inf
    upper = 1 - p
    low, high = 0.0, 1.0
    while beta_cdf(df / (df + high * high), df / 2, 0.5) / 2 > upper:
        low, high = high, high * 2
    for _ in range(60):
        mid = (low + high) / 2
        low, high = (
            (mid, high) if beta_cdf(df / (df + mid * mid), df / 2, 0.5) / 2 > upper else (low, mid)
        )
    return (low + high) / 2


def clopper_pearson(k: float, n: float, level: float = LEVEL) -> list[float] | None:
    """Returns the Clopper-Pearson interval for `k` successes in `n` trials, rounded outward to
    three places. `k` and `n` may be fractional, as an effective sample is. Returns `None` when
    `n` is not positive."""
    if n <= 0:
        return None
    tail = (1 - level) / 2
    low = beta_quantile(tail, k, n - k + 1) if k > 0 else 0.0
    high = beta_quantile(1 - tail, k + 1, n - k) if k < n else 1.0
    return [math.floor(low * 1000) / 1000, math.ceil(high * 1000) / 1000]


def mcnemar(b: int, c: int) -> float:
    """Returns the p-value of McNemar's exact test that, of paired outcomes that disagree, the
    first succeeds more often: `b` pairs where only the first succeeded and `c` where only the
    second did. It is the one-sided binomial test of `b` among `b + c` at one half. The smallest
    attainable value is 2^-(b + c), so five discordant pairs never go below 0.031."""
    n = b + c
    return sum(math.comb(n, i) for i in range(b, n + 1)) / 2**n


def holm(p_values: Mapping[str, float | None]) -> dict[str, float | None]:
    """Returns Holm's step-down adjustment of a family of p-values, each multiplied by the number
    of tests not yet passed and kept from falling below the one before it. A `None` stays `None`
    and is no member of the family."""
    tested = sorted((p, name) for name, p in p_values.items() if p is not None)
    adjusted: dict[str, float | None] = dict.fromkeys(p_values)
    floor = 0.0
    for rank, (p, name) in enumerate(tested):
        floor = max(floor, min(1.0, (len(tested) - rank) * p))
        adjusted[name] = floor
    return adjusted


def tally(units: dict[str, list[int]], group: str, hits: int, of: int = 1) -> None:
    """Adds `hits` successes in `of` trials to the counts of `group`."""
    counts = units.setdefault(group, [0, 0])
    counts[0] += hits
    counts[1] += of


def rate(units: Iterable[Sequence[int]]) -> dict[str, Any]:
    """Returns the share of `(successes, trials)` groups with its counts and its interval over the
    groups."""
    groups = [(k, n) for k, n in units]
    hits, of = sum(k for k, _ in groups), sum(n for _, n in groups)
    return {
        "value": round(hits / of, 3) if of else None,
        "hits": hits,
        "of": of,
        "interval": clustered(groups),
    }


def percent(value: float | None) -> str:
    """Returns a share as a report shows it."""
    return "-" if value is None else f"{value:.1%}"


def clustered(units: Sequence[tuple[int, int]], level: float = LEVEL) -> list[float] | None:
    """Returns Korn and Graubard's interval for `(successes, trials)` groups: Clopper-Pearson on
    the sample shrunk by the design effect of the groups, the ratio of the variance of the rate
    between groups to its variance were the trials independent, then by (z / t)^2 for the groups'
    degrees of freedom. The degrees of freedom are one less than N^2 / sum(n^2), Kish's effective
    number of groups, not the number of groups less one, so one group holding most of the sample
    counts as about one. That is more conservative than Korn and Graubard's own count when sizes
    differ. The between-group variance is corrected for that effective number as well, which
    leaves equal groups as they were and covers better when sizes differ. With successes in fewer
    than two groups, or failures in fewer than two, the groups' disagreement cannot be estimated,
    so the interval is Clopper-Pearson on that count of groups instead: one group's hits are
    then one observation, not one per trial. Past that, the interval also spans that fallback for
    the most successes one group holds, and for the most failures, so among groups of one size a
    success in another group never moves a bound down where the estimate starts. Returns `None`
    with fewer than two non-empty groups."""
    groups = [(k, n) for k, n in units if n]
    if len(groups) < 2:
        return None
    hits, total = sum(k for k, _ in groups), sum(n for _, n in groups)
    effective = total**2 / sum(n * n for _, n in groups)

    def one_group(k: float) -> list[float] | None:
        return clopper_pearson(k / total * effective, effective, level)

    if sum(k > 0 for k, _ in groups) < 2 or sum(k < n for k, n in groups) < 2:
        return one_group(hits)
    pooled = _korn_graubard(groups, hits, total, effective, level)
    most = one_group(max(k for k, _ in groups))
    fewest = one_group(total - max(n - k for k, n in groups))
    assert pooled and most and fewest
    return [min(pooled[0], fewest[0]), max(pooled[1], most[1])]


def _korn_graubard(
    groups: Sequence[tuple[int, int]], hits: int, total: int, effective: float, level: float
) -> list[float] | None:
    rate = hits / total
    within = rate * (1 - rate) / total
    between = effective / (effective - 1) * sum((k - rate * n) ** 2 for k, n in groups) / total**2
    deff = max(1.0, between / within) if within else 1.0
    tail = 1 - (1 - level) / 2
    t = t_quantile(tail, effective - 1)
    if math.isinf(t):
        return [0.0, 1.0]
    shrink = (statistics.NormalDist().inv_cdf(tail) / t) ** 2
    return clopper_pearson(hits / deff * shrink, total / deff * shrink, level)

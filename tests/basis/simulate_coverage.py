"""Simulates how often `stats.clustered` covers the true rate, for the claims in docs/research.md.

Each pull request draws its own rate from a beta distribution with mean `rate` and intraclass
correlation `icc`, then its comments succeed independently at that rate. Run it with
`uv run python tests/basis/simulate_coverage.py [REPS]`; it prints one line per cell and the range
per design.
"""

import random
import sys
import zlib
from collections.abc import Callable

from oakagent.basis import stats

RATES = (0.02, 0.1, 0.3, 0.5, 0.7, 0.9, 0.98)
Sizes = Callable[[random.Random], list[int]]


def alike(groups: int) -> Sizes:
    return lambda rng: [rng.randint(3, 9) for _ in range(groups)]


def beside(singles: int, large: int, size: int) -> Sizes:
    return lambda rng: [1] * singles + [size] * large


DESIGNS: dict[str, tuple[tuple[float, ...], dict[str, Sizes]]] = {
    "three to nine comments each": (
        (0.3, 0.5),
        {f"{g} pull requests": alike(g) for g in (2, 5, 10, 30, 60)},
    ),
    "single comments beside a few large": (
        (0.3, 0.5, 0.7),
        {"20 x 1 + 3 x 15": beside(20, 3, 15), "60 x 1 + 3 x 30": beside(60, 3, 30)},
    ),
}


def coverage(sizes: Sizes, rate: float, icc: float, reps: int, seed: int) -> float:
    rng = random.Random(seed)
    spread = (1 - icc) / icc
    a, b = rate * spread, (1 - rate) * spread
    hits = 0
    for _ in range(reps):
        units = []
        for n in sizes(rng):
            own = rng.betavariate(a, b)
            units.append((sum(rng.random() < own for _ in range(n)), n))
        interval = stats.clustered(units)
        hits += interval is not None and interval[0] <= rate <= interval[1]
    return hits / reps


def main(reps: int) -> None:
    print(f"level {stats.LEVEL}, {reps} samples per cell")
    for design, (iccs, layouts) in DESIGNS.items():
        found = []
        for name, sizes in layouts.items():
            for icc in iccs:
                for rate in RATES:
                    seed = zlib.crc32(f"{design} {name} {icc} {rate}".encode())
                    covered = coverage(sizes, rate, icc, reps, seed)
                    found.append(covered)
                    print(f"{design}: {name}, icc {icc}, rate {rate}: {covered:.3f}")
        print(f"{design}: from {min(found):.3f} to {max(found):.3f}\n")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 2000)

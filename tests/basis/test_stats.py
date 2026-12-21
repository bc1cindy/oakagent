import random

import pytest
from hypothesis import given
from hypothesis import strategies as st

from oakagent.basis import stats


@pytest.mark.parametrize(
    ("k", "n", "expected"),
    [(0, 10, [0.0, 0.259]), (10, 10, [0.741, 1.0]), (5, 10, [0.222, 0.778])],
)
def test_clopper_pearson_matches_known_values(k, n, expected):
    assert stats.clopper_pearson(k, n) == pytest.approx(expected, abs=0.001)


def test_clustered_needs_two_groups():
    assert stats.clustered([(1, 2)]) is None
    assert stats.clustered([(1, 2), (0, 0)]) is None
    interval = stats.clustered([(1, 2), (2, 4), (0, 3)])
    assert interval is not None
    lo, hi = interval
    assert 0 <= lo <= hi <= 1


@pytest.mark.parametrize(
    ("df", "p95", "p975"),
    [
        (1, 6.313752, 12.706205),
        (2, 2.919986, 4.302653),
        (9, 1.833113, 2.262157),
        (29, 1.699127, 2.04523),
    ],
)
def test_t_quantile_matches_known_values(df, p95, p975):
    assert stats.t_quantile(0.95, df) == pytest.approx(p95, abs=1e-5)
    assert stats.t_quantile(0.975, df) == pytest.approx(p975, abs=1e-5)


def test_clustered_with_groups_that_agree_counts_only_the_groups_degrees_of_freedom():
    shrink = 0.3173168  # (z / t with 2 degrees of freedom)^2 at 90%
    assert stats.clustered([(2, 4), (2, 4), (2, 4)]) == stats.clopper_pearson(
        6 * shrink, 12 * shrink
    )
    many = [(2, 4)] * 300
    assert stats.clustered(many) == stats.clopper_pearson(600, 1200)


def test_clustered_widens_when_groups_disagree():
    split = stats.clustered([(5, 5), (0, 5)])
    even = stats.clustered([(1, 2)] * 5)
    assert split is not None and even is not None
    assert split[1] - split[0] > even[1] - even[0]


def test_all_accepted_is_not_certain():
    interval = stats.clustered([(2, 2), (1, 1), (3, 3), (1, 1)])
    assert interval is not None
    assert interval[0] < 1.0 == interval[1]


@pytest.mark.parametrize("groups", [2, 3, 5])
def test_clustered_covers_the_true_rate(groups):
    rng, hits, trials = random.Random(groups), 0, 2000
    for _ in range(trials):
        truth = rng.uniform(0.3, 0.9)
        units = []
        for _ in range(groups):
            rate = min(max(rng.gauss(truth, 0.1), 0.0), 1.0)
            n = rng.randint(1, 8)
            units.append((sum(rng.random() < rate for _ in range(n)), n))
        interval = stats.clustered(units)
        assert interval is not None
        hits += interval[0] <= truth <= interval[1]
    assert hits / trials >= 0.88


def test_clustered_covers_the_rate_of_two_pull_requests_that_disagree():
    rng, hits, trials = random.Random(2), 0, 2000
    for _ in range(trials):
        truth, units = 0.5, []
        for _ in range(2):
            rate = rng.betavariate(0.33, 0.33)
            n = rng.randint(3, 9)
            units.append((sum(rng.random() < rate for _ in range(n)), n))
        interval = stats.clustered(units)
        assert interval is not None
        hits += interval[0] <= truth <= interval[1]
    assert hits / trials >= 0.85


def test_one_group_holding_most_of_the_sample_counts_as_about_one():
    dominated = stats.clustered([(20, 40), (1, 1), (0, 1), (1, 1), (0, 1)])
    spread = stats.clustered([(5, 9), (4, 9), (4, 8), (4, 9), (5, 9)])
    assert dominated and spread
    assert dominated[1] - dominated[0] > 2 * (spread[1] - spread[0])


@pytest.mark.parametrize(("groups", "rate"), [(8, 0.15), (15, 0.9), (15, 0.5)])
def test_clustered_covers_the_rate_of_findings_that_cluster_in_their_pull_requests(groups, rate):
    rng, hits, trials = random.Random(groups), 0, 600
    a, b = rate * 7 / 3, (1 - rate) * 7 / 3  # an intraclass correlation of 0.3
    for _ in range(trials):
        units = []
        for _ in range(groups):
            own = rng.betavariate(a, b)
            units.append((sum(rng.random() < own for _ in range(4)), 4))
        interval = stats.clustered(units)
        assert interval is not None
        hits += interval[0] <= rate <= interval[1]
    assert hits / trials >= 0.88


@pytest.mark.parametrize("rate", [0.02, 0.98])
def test_clustered_covers_a_rate_near_an_end_where_hits_fall_in_few_pull_requests(rate):
    rng, hits, trials = random.Random(int(rate * 100)), 0, 600
    a, b = rate, 1 - rate  # an intraclass correlation of 0.5
    for _ in range(trials):
        units = []
        for _ in range(30):
            own = rng.betavariate(a, b)
            n = rng.randint(3, 9)
            units.append((sum(rng.random() < own for _ in range(n)), n))
        interval = stats.clustered(units)
        assert interval is not None
        hits += interval[0] <= rate <= interval[1]
    assert hits / trials >= 0.88


groups_of = st.lists(
    st.integers(1, 40).flatmap(lambda n: st.tuples(st.integers(0, n), st.just(n))),
    min_size=2,
    max_size=30,
)


@given(groups_of, st.sampled_from([0.8, 0.9, 0.95]))
def test_a_clustered_interval_lies_in_the_unit_range_around_the_observed_rate(groups, level):
    interval = stats.clustered(groups, level)
    assert interval is not None
    low, high = interval
    rate = sum(k for k, _ in groups) / sum(n for _, n in groups)
    assert 0 <= low <= high <= 1
    assert low - 0.0005 <= rate <= high + 0.0005


@given(st.integers(1, 200).flatmap(lambda n: st.tuples(st.integers(0, n - 1), st.just(n))))
def test_one_more_success_never_lowers_a_clopper_pearson_bound(sample):
    k, n = sample
    fewer, more = stats.clopper_pearson(k, n), stats.clopper_pearson(k + 1, n)
    assert fewer is not None and more is not None
    assert fewer[0] <= more[0] and fewer[1] <= more[1]


@given(st.integers(2, 30), st.integers(2, 40), st.data())
def test_a_success_in_another_group_never_lowers_a_clustered_bound(groups, size, data):
    k = data.draw(st.integers(0, groups - 1))
    fewer = stats.clustered([(1, size)] * k + [(0, size)] * (groups - k))
    more = stats.clustered([(1, size)] * (k + 1) + [(0, size)] * (groups - k - 1))
    assert fewer is not None and more is not None
    assert fewer[0] <= more[0] and fewer[1] <= more[1]


def test_a_second_hit_group_keeps_the_upper_bound_of_the_first():
    assert stats.clustered([(1, 5)] + [(0, 5)] * 9) == [0.0, 0.289]
    assert stats.clustered([(1, 5)] * 2 + [(0, 5)] * 8) == [0.005, 0.289]


@given(st.integers(1, 200).flatmap(lambda n: st.tuples(st.integers(0, n), st.just(n))))
def test_a_clopper_pearson_interval_is_rounded_outward(sample):
    k, n = sample
    interval = stats.clopper_pearson(k, n)
    assert interval is not None
    low = stats.beta_quantile(0.05, k, n - k + 1) if k else 0.0
    high = stats.beta_quantile(0.95, k + 1, n - k) if k < n else 1.0
    assert interval[0] <= low and high <= interval[1]


def test_too_few_degrees_of_freedom_give_the_whole_unit_range():
    assert stats.t_quantile(0.95, stats.FEWEST_DF / 2) == float("inf")
    assert stats.t_quantile(0.95, 0.05) == pytest.approx(1.1404359422183168e19, rel=1e-9)
    assert stats.clustered([(500, 1000), (1, 2)]) == [0.0, 1.0]


def test_clustered_covers_the_rate_of_many_single_comments_beside_a_few_large_pull_requests():
    rng, hits, trials = random.Random(1), 0, 1000
    a, b = 0.6 * 7 / 3, 0.4 * 7 / 3  # an intraclass correlation of 0.3
    for _ in range(trials):
        units = []
        for n in [1] * 20 + [15] * 3:
            own = rng.betavariate(a, b)
            units.append((sum(rng.random() < own for _ in range(n)), n))
        interval = stats.clustered(units)
        assert interval is not None
        hits += interval[0] <= 0.6 <= interval[1]
    assert hits / trials >= 0.88


def test_one_sided_mcnemar_is_the_upper_tail():
    assert stats.mcnemar(5, 0) == 1 / 32
    assert stats.mcnemar(0, 5) == 1.0
    assert stats.mcnemar(9, 1) == pytest.approx(11 / 1024)


def test_holm_scales_by_the_tests_left_and_never_decreases():
    adjusted = stats.holm({"a": 0.01, "b": 0.04, "c": 0.03, "d": None})
    assert adjusted == {"a": 0.03, "b": 0.06, "c": 0.06, "d": None}

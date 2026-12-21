from pathlib import Path
from typing import Any

import pytest

from oakagent.basis import clock, disk, errors
from oakagent.research import noise


def snapshot(head: str, number: int = 1) -> dict[str, Any]:
    return {"repo": "o/r", "number": number, "head": head, "base": "b" * 40}


STATE = {
    "publications": [
        {"snapshot": snapshot(f"p{i}", i), "at": "2026-11-20T10:00:00+00:00"} for i in range(6)
    ]
    + [{"snapshot": snapshot("p0"), "at": "2026-11-21T10:00:00+00:00"}],
    "reviewed": {
        f"o/r#{i}": {
            "snapshot": snapshot(f"c{i}", i),
            "status": "clean",
            "reviewed_at": "2026-11-22T10:00:00Z",
        }
        for i in range(6)
    }
    | {
        "o/r#9": {"snapshot": snapshot("p1"), "status": "clean", "reviewed_at": "2026-11-23Z"},
        "o/r#8": {"snapshot": snapshot("x"), "status": "pending", "reviewed_at": "2026-11-23"},
    },
}


def test_draws_half_posted_and_half_clean_heads_read_before_their_review():
    drawn = noise.heads(STATE, 4, seed=1)
    assert [h["head"][0] for h in drawn] == ["p", "p", "c", "c"]
    assert [h["stratum"] for h in drawn] == ["posted", "posted", "clean", "clean"]
    assert len({h["head"] for h in drawn}) == 4
    clean = next(h for h in drawn if h["head"].startswith("c"))
    assert clean["cutoff"] == "2026-11-22T09:55:00+00:00" and clean["base"] == "b" * 40
    assert noise.heads(STATE, 4, seed=1) == drawn
    assert "x" not in {h["head"] for h in noise.heads(STATE, 20, seed=0)}
    assert len(noise.heads(STATE, 20, seed=0)) == 12


def test_a_head_posted_on_twice_is_read_before_its_first_review():
    later = {"snapshot": snapshot("p0"), "at": "2026-11-21T10:00:00+00:00"}
    first = {"snapshot": snapshot("p0"), "at": "2026-11-20T07:00:00-03:00"}
    for order in ([later, first], [first, later]):
        [drawn] = noise.heads({"publications": order, "reviewed": {}}, 1, seed=0)
        assert drawn["cutoff"] == "2026-11-20T06:55:00-03:00"


def found(id: str, path: str = "a.rs", line: int = 10, title: str = "") -> dict[str, Any]:
    title = title or f"Overflow in parse {id}"
    return {"id": id, "path": path, "line": line, "title": title, "body": ""}


def test_findings_pair_by_identity_or_by_place_and_title():
    assert noise.same(found("x", line=1), found("x", path="b.rs", line=90))
    alike = found("1", title="Length overflow in `parse_header`")
    assert noise.same(alike, found("2", line=12, title="Length overflow in `parse_header` here"))
    assert not noise.same(alike, found("2", line=20, title=alike["title"]))
    assert not noise.same(alike, found("2", path="b.rs", title=alike["title"]))
    assert not noise.same(alike, found("2", title="Unused import"))
    first = [alike, found("3", title="Unused import")]
    second = [found("4", title=alike["title"]), found("5", title=alike["title"])]
    assert noise.matched(first, second) == 1


def test_findings_pair_as_many_as_one_to_one_allows():
    wide = found("a", title="Overflow in parse header")
    narrow = found("x", path="b.rs", title="Unused import")
    either = [found("x", line=11, title=wide["title"]), found("y", line=12, title=wide["title"])]
    assert noise.matched([wide, narrow], either) == 2


def reviewed(clean: bool | None, *posted: dict[str, Any]) -> dict[str, Any]:
    return {"posted": list(posted), "clean": clean, "steps": {"posted": len(posted)}, "seconds": 3}


def test_compares_two_reviews_and_reports_the_flip_rate():
    same = found("a")
    pairs = [
        (reviewed(False, same, found("b", title="Unused import")), reviewed(False, same)),
        (reviewed(True), reviewed(False, found("c"))),
        (reviewed(True), reviewed(True)),
        (reviewed(None), reviewed(True)),
    ]
    strata = ["posted", "clean", "clean", "posted"]
    compared = [
        {"repo": "o/r", "number": n % 2, "stratum": s} | noise.compare(a, b) | {"reviews": [a, b]}
        for n, (s, (a, b)) in enumerate(zip(strata, pairs, strict=True))
    ]
    assert {k: compared[0][k] for k in ("posted", "matched", "overlap", "clean", "flipped")} == {
        "posted": [2, 1],
        "matched": 1,
        "overlap": 0.5,
        "clean": [False, False],
        "flipped": False,
    }
    assert compared[2]["overlap"] is None and compared[3]["flipped"] is None
    summary = noise.report(compared)
    assert (summary["compared"], summary["flipped"], summary["flip_rate"]) == (3, 1, 0.333)
    assert (summary["matched"], summary["overlap"]) == (1, 0.333)
    assert summary["clean"] == [2, 1] and summary["posted"] == [2, 2]
    assert summary["steps"] == [{"posted": 2}, {"posted": 2}] and summary["seconds"] == 24
    low, high = summary["flip_interval"]
    assert low < 0.333 < high
    assert summary["pull_requests"] == 2 and summary["pr_interval"] is not None
    posted, clean = summary["strata"]["posted"], summary["strata"]["clean"]
    assert (posted["compared"], posted["flipped"]) == (1, 0)
    assert (clean["compared"], clean["flipped"], clean["flip_rate"]) == (2, 1, 0.5)
    assert clean["pr_interval"] is not None and posted["pr_interval"] is None
    assert summary["summary"].startswith("1 of 3 heads flip")


def test_summarizes_a_head_from_its_run_files(tmp_path: Path):
    root = tmp_path / "run"
    disk.write(root / "candidates.json", {"post": [found("a"), found("b")], "suppressed": []})
    disk.write(root / "final.json", {"post": [found("a")], "suppressed": []})
    disk.write(root / "triage.json", {"deep": True})
    usage = {"input_tokens": 100, "output_tokens": 5, "peak_prompt_tokens": 9000}
    disk.write(root / "stages" / "commit-s1" / "attempt-1" / "context-usage.json", usage)
    disk.write(root / "stages" / "verify" / "attempt-2" / "context-usage.json", usage)
    held = noise.summary([root])
    assert (held["clean"], held["trivial"], held["tokens"]) == (False, False, 210)
    assert held["steps"] == {"candidates": 2, "posted": 1}
    assert held["posted"] == [found("a")]
    (root / "failure.json").write_text("{}")
    assert noise.summary([root])["clean"] is None
    assert noise.summary([])["clean"] is None


def test_each_review_has_a_deadline_of_its_own(tmp_path: Path, monkeypatch):
    class Ctx:
        store = type("Store", (), {"root": tmp_path})()
        config = type("Config", (), {"tick": type("Tick", (), {"run_timeout_secs": 600})()})()
        deadline = clock.Deadline(0)

        def within(self, deadline):
            held = Ctx()
            held.deadline = deadline
            return held

    seen = []

    def reviewed(ctx, *args, **flags):
        seen.append(ctx.deadline.remaining())
        return {"runs": [], "result": "clean"}

    monkeypatch.setattr(noise.asof, "review", reviewed)
    given = noise.head(snapshot("h"), "2026-11-20T10:00:00Z")
    noise.review(Ctx(), given)  # pyright: ignore[reportArgumentType]
    assert 590 < seen[0] <= 600


def test_a_review_sampled_afresh_leaves_the_home_s_cache_as_it_was(tmp_path: Path, monkeypatch):
    class Ctx:
        store = type("Store", (), {"root": tmp_path})()
        config = type("Config", (), {"tick": type("Tick", (), {"run_timeout_secs": 600})()})()
        deadline = clock.Deadline(0)

        def within(self, deadline):
            return self

    cache = tmp_path / "commit-cache"
    disk.write(cache / "kept/samples/0.json", {"result": "the reviewer's"})
    seen = []

    def reviewed(ctx, *args, **flags):
        seen.append(sorted(p.name for p in cache.glob("*")))
        disk.write(cache / f"fresh{len(seen)}/samples/0.json", {})
        return {"runs": [], "result": "clean"}

    monkeypatch.setattr(noise.asof, "review", reviewed)
    given = noise.head(snapshot("h"), "2026-11-20T10:00:00Z")
    for _ in range(2):
        noise.review(Ctx(), given)  # pyright: ignore[reportArgumentType]
    assert seen == [[], []]
    assert sorted(p.name for p in tmp_path.glob("*")) == ["commit-cache"]
    # The samples each review made stay for a review from the same samples.
    assert sorted(p.name for p in cache.glob("*")) == ["fresh1", "fresh2", "kept"]
    assert disk.read(cache / "kept/samples/0.json") == {"result": "the reviewer's"}
    noise.review(Ctx(), given, samples=False)  # pyright: ignore[reportArgumentType]
    assert seen[-1] == ["fresh1", "fresh2", "kept"]


def _given(n: int) -> dict[str, Any]:
    return {"repo": "acme/w", "number": n, "head": f"h{n}", "stratum": "clean"}


def test_a_run_stopped_midway_goes_on_from_the_heads_it_has(tmp_path: Path, monkeypatch):
    reviewed: list[str] = []

    def review(ctx: Any, given: Any, **kw: Any) -> dict[str, Any]:
        reviewed.append(given["head"])
        if given["head"] == "h2" and reviewed.count("h2") == 1:
            raise KeyboardInterrupt
        return {"clean": True, "posted": [], "steps": {}, "seconds": 1.0, "tokens": 0}

    monkeypatch.setattr(noise, "review", review)
    out = tmp_path / "aa.json"
    chosen = [_given(1), _given(2), _given(3)]
    with pytest.raises(KeyboardInterrupt):
        noise.run(object(), chosen, out, drawn={})
    assert [h["head"] for h in disk.read(out)["heads"]] == ["h1"]
    found = noise.run(object(), chosen, out, drawn={})
    assert reviewed == ["h1", "h1", "h2", "h2", "h2", "h3", "h3"]
    assert [h["head"] for h in found["heads"]] == ["h1", "h2", "h3"]
    assert found["summary"] == noise.report(found["heads"])


def test_a_run_records_its_draw_and_goes_on_only_under_the_same_one(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        noise,
        "review",
        lambda ctx, given, **kw: {"clean": True, "posted": [], "steps": {}, "seconds": 1.0},
    )
    out = tmp_path / "aa.json"
    noise.run(object(), [_given(1)], out, drawn={"count": 1, "seed": 3})
    assert disk.read(out)["drawn"] == {"count": 1, "seed": 3}
    with pytest.raises(errors.Error, match="'seed': 3"):
        noise.run(object(), [_given(1)], out, drawn={"count": 1, "seed": 4})

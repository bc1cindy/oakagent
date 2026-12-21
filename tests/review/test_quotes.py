import time
from pathlib import Path
from typing import Any

import pytest

from oakagent.basis import disk
from oakagent.checks import claims
from oakagent.review import quotes, reconcile
from stages import World, finding

SOURCE = "".join(f"let value_{n} = compute({n});\n" for n in range(1, 21))
PATCH = (
    "diff --git a/a.rs b/a.rs\n--- a/a.rs\n+++ b/a.rs\n@@ -10,3 +10,3 @@\n"
    " let value_10 = compute(10);\n-let old_value = compute(11);\n+let value_11 = compute(11);\n"
    " let value_12 = compute(12);\n"
)


@pytest.fixture
def head(tmp_path: Path) -> Path:
    (tmp_path / "a.rs").write_text(SOURCE)
    return tmp_path


@pytest.mark.parametrize(
    ("line", "quote", "found"),
    [
        (11, "let value_11 = compute(11);", True),
        (11, "  let   value_11 =\tcompute(11);  ", True),
        (11, "compute(11);", True),
        (11, "compute(11); let value_12", True),
        (8, "let value_11 = compute(11);", True),
        (14, "let value_11 = compute(11);", True),
        (7, "let value_11 = compute(11);", False),
        (15, "let value_11 = compute(11);", False),
        (11, "let value_11 = compute(12);", False),
        (11, "(11)", False),
        (11, "", False),
        (11, None, False),
    ],
)
def test_a_quote_stands_at_or_near_its_line(
    head: Path, line: int, quote: str | None, found: bool
) -> None:
    item = finding(line=line, quote=quote)
    assert quotes.found(item, head, PATCH) is found


def test_a_short_line_is_quoted_whole(head: Path) -> None:
    (head / "a.rs").write_text("}\nnew\n")
    assert quotes.found(finding(line=2, quote="new"), head, PATCH)
    assert not quotes.found(finding(line=2, quote="ne"), head, PATCH)


def test_a_removed_line_is_quoted_from_the_diff(head: Path) -> None:
    removed = finding(line=11, side="LEFT", quote="let old_value = compute(11);")
    assert quotes.found(removed, head, PATCH)
    assert not quotes.found(dict(removed, side="RIGHT"), head, PATCH)


def test_a_quote_outside_the_tree_is_not_found(head: Path) -> None:
    assert not quotes.found(finding(path="../a.rs", quote="let value_1"), head, PATCH)
    assert not quotes.found(finding(path="missing.rs", quote="let value_1"), head, PATCH)


def test_a_misquoted_finding_is_suppressed_with_why_and_recorded(tmp_path: Path) -> None:
    world = World(tmp_path)
    good, bad = finding("good one", quote="new"), finding("bad one", quote="old line")
    notice = finding("rebase", quote=None, evidence={"kind": "history"})
    checked = quotes.check(
        world.run, {"post": [good, bad, notice], "suppressed": []}, exempt=[notice["id"]]
    )
    assert [c["id"] for c in checked["post"]] == [good["id"], notice["id"]]
    [dropped] = checked["suppressed"]
    assert dropped | {"finding": "bad one"} == {
        "id": bad["id"],
        "finding": "bad one",
        "reason": "quote not found at a.rs:1",
        "cause": "unquoted",
        "quote": "old line",
        "elsewhere": False,
    }
    record = disk.read(world.run.root / "quotes.json")
    assert record == {
        "checked": [good["id"], bad["id"], notice["id"]],
        "reanchored": [],
        "dropped": [dropped],
        "findings": [bad],
    }
    tagged = finding("tagged", quote=None, evidence={"kind": "history"})
    assert quotes.check(world.run, {"post": [tagged], "suppressed": []})["post"] == []


def test_a_misquoted_finding_never_reaches_the_verifier(tmp_path: Path) -> None:
    world = World(tmp_path)
    final = reconcile.run(
        world.context(), world.run, world.run.snapshot, world.candidates(finding(quote="old"))
    )
    assert final["post"] == []
    assert [x["cause"] for x in final["suppressed"]] == ["unquoted"]
    assert "review-verify" not in world.agent.stages()


def test_a_curator_that_moves_an_anchor_must_move_its_quote(tmp_path: Path) -> None:
    world = World(tmp_path)
    (world.run.root / "head/a.rs").write_text(SOURCE)
    (world.run.root / "diff.patch").write_text(PATCH)

    def moved(work: Path, prompt: str) -> dict[str, Any]:
        result = disk.read(work / "candidates.json")
        result["post"][0]["line"] = 11
        return result

    world.agent.script["review-curate"] = moved
    start = finding(line=10, quote="let value_10 = compute(10);")
    final = reconcile.run(world.context(), world.run, world.run.snapshot, world.candidates(start))
    assert [c["line"] for c in final["post"]] == [11]
    start["quote"] = "let value_5 = compute(5);"
    world = World(tmp_path / "again")
    (world.run.root / "head/a.rs").write_text(SOURCE)
    (world.run.root / "diff.patch").write_text(PATCH)
    world.agent.script["review-curate"] = moved
    final = reconcile.run(world.context(), world.run, world.run.snapshot, world.candidates(start))
    assert final["post"] == []


@pytest.mark.parametrize("odd", ["\x0c", chr(0x2028), "\r", "\x0b\x1c\x85"])
def test_lines_are_numbered_as_git_numbers_them(head: Path, odd: str) -> None:
    lines = [f"line {n} {odd * 4}end" if n < 10 else f"line {n} of the file" for n in range(1, 21)]
    (head / "a.rs").write_bytes("\n".join(lines).encode() + b"\n")
    assert quotes.found(finding(line=15, quote="line 15 of the file"), head, PATCH)
    assert claims.lines_from("a.rs:15", head) == lines[14:]
    patch = "@@ -1,2 +1,2 @@\n-gone " + odd * 4 + "x\n-line 2 removed here\n"
    removed = finding(line=2, side="LEFT", quote="line 2 removed here")
    assert quotes.found(removed, head, "--- a/a.rs\n+++ b/a.rs\n" + patch)


@pytest.mark.parametrize(
    "quote", ["`let value_11 = compute(11);`", "+let value_11 = compute(11);", "+ `compute(11);`"]
)
def test_a_quote_copied_with_its_backticks_or_diff_marker_still_stands(
    head: Path, quote: str
) -> None:
    assert quotes.found(finding(line=11, quote=quote), head, PATCH)


def test_a_file_the_archive_left_out_is_quoted_from_the_diff(head: Path) -> None:
    (head / "a.rs").unlink()
    assert quotes.found(finding(line=11, quote="let value_11 = compute(11);"), head, PATCH)
    assert not quotes.found(finding(line=11, quote="let value_5 = compute(5);"), head, PATCH)


def test_a_quote_of_several_lines_copied_from_the_patch_stands(head: Path) -> None:
    quote = "+let value_11 = compute(11);\n let value_12 = compute(12);"
    assert quotes.found(finding(line=11, quote=quote), head, PATCH)


def test_finding_where_a_quote_starts_is_linear_in_the_file(head: Path) -> None:
    lines = [f"let value_{n} = compute({n});" for n in range(200_000)]
    (head / "a.rs").write_text("\n".join(lines) + "\n")
    began = time.perf_counter()
    assert quotes.starts(finding(line=11, quote="let missing = compute(0);"), head, PATCH) == []
    assert quotes.starts(finding(line=11, quote="value_199999 = compute(199999);"), head, PATCH)
    assert time.perf_counter() - began < 20

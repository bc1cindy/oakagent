from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

import checking
from checking import Bench
from oakagent.basis import disk, errors
from oakagent.basis.privacy import Visibility
from oakagent.checks import claims


class Verifier:
    """Confirms every issue but those whose id is in `dismiss`."""

    def __init__(self, dismiss: tuple[str, ...] = ()) -> None:
        self.dismiss = set(dismiss)
        self.calls: list[tuple[str, Path, dict[str, Any]]] = []

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        self.calls.append((stage, inputs, kw))
        offered = disk.read(inputs / "issues.json", {"issues": []})["issues"]
        verdicts = {
            i["id"]: {
                "verdict": "dismiss" if i["id"] in self.dismiss else "confirm",
                "reason": "checked the head",
            }
            for i in offered
        }
        return validate({"issues": verdicts}, inputs), inputs


@pytest.fixture
def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    return checking.bench(tmp_path, monkeypatch, {}, Verifier(dismiss=("a",)))


def issue(id: str) -> claims.Issue:
    return claims.Issue(id=id, quote="q", problem=f"problem {id}", evidence="src/plan.rs:1")


def workspace(bench: Bench) -> Callable[..., Path]:
    def make(payload: Mapping[str, Any] | None = None) -> Path:
        inputs = bench.ctx.store.workdir("claims") / "input"
        inputs.mkdir()
        if payload is not None:
            disk.write(inputs / "issues.json", payload)
        return inputs

    return make


def confirm(bench: Bench, issues: list[claims.Issue]) -> claims.Confirmed[claims.Issue]:
    return claims.confirm(
        bench.ctx,
        issues,
        workspace(bench),
        verifier="comment-commits-verify",
        verify=lambda value, work: value,
        crosschecker="comment-commits-crosscheck",
        repo="acme/widget",
        holds=Visibility.PUBLIC,
        untrusted=False,
    )


def test_confirm_keeps_what_both_confirm_and_says_who_dismissed_the_rest(bench: Bench) -> None:
    a, b, c = issue("a"), issue("b"), issue("c")
    bench.crossing.dismiss = {"problem b"}
    result = confirm(bench, [a, b, c])
    assert [i["id"] for i in result.kept] == ["c"]
    assert result.dismissed == [
        a | {"reason": "checked the head"},
        b | {"reason": "read the diff", "by": "codex"},
    ]
    [call] = bench.crossing.calls
    assert [i["id"] for i in call["offered"]["issues"]] == ["b", "c"]


def test_confirm_runs_nothing_without_issues(bench: Bench) -> None:
    assert confirm(bench, []) == claims.Confirmed([], [], {})
    assert bench.agent.calls == [] and bench.crossing.calls == []


@pytest.mark.parametrize("planted", [None, "context.json"])
def test_untrusted_words_reach_no_checker_holding_a_login(bench: Bench, planted: str | None):
    inputs = workspace(bench)({"issues": [issue("a")]})
    if planted:
        disk.write(inputs / planted, {"messages": []})
    with pytest.raises(errors.Error, match="untrusted"):
        claims.crossed(
            bench.ctx,
            inputs,
            "comment-commits-crosscheck",
            {"a"},
            repo="acme/widget",
            holds=Visibility.PUBLIC,
            untrusted=planted is None,
        )
    assert bench.crossing.calls == []
    assert not inputs.parent.exists()


def test_stage_passes_the_snapshot_repo_and_removes_its_inputs(bench: Bench) -> None:
    claims.stage(
        bench.ctx,
        workspace(bench)(),
        "comment-commits",
        lambda value, work: value,
        repo="acme/widget",
        holds=Visibility.PRIVATE,
    )
    [(stage, inputs, kw)] = bench.agent.calls
    assert (stage, kw["repo"], kw["holds"], kw["with_references"]) == (
        "comment-commits",
        "acme/widget",
        Visibility.PRIVATE,
        False,
    )
    assert not inputs.parent.exists()


def test_an_open_point_lists_its_keys_in_order() -> None:
    point = claims.open_point(id="x", kind="description", issue={}, author="a", body="b", at=None)
    assert list(point) == [
        "id",
        "kind",
        "issue",
        "comment_id",
        "author",
        "path",
        "line",
        "commit",
        "hunk",
        "body",
        "replies",
        "at",
        "url",
    ]


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_a_quote_on_its_cited_line_holds(tmp_path: Path):
    write(tmp_path / "repo/a.md", "one\nthe seed MUST be set\nthree\n")
    assert claims.quoted("repo/a.md:2", "seed MUST  be set", tmp_path)


def test_a_quote_elsewhere_in_the_file_does_not_hold(tmp_path: Path):
    write(tmp_path / "repo/a.md", "one\nthe seed MUST be set\nthree\n")
    assert not claims.quoted("repo/a.md:3", "seed MUST be set", tmp_path)


def test_a_quote_may_wrap_onto_the_next_line(tmp_path: Path):
    write(tmp_path / "repo/a.md", "the seed MUST\nbe set\n")
    assert claims.quoted("repo/a.md:1", "seed MUST be set", tmp_path)


def test_a_trivial_quote_does_not_hold(tmp_path: Path):
    write(tmp_path / "repo/a.py", "total = a + b\n")
    assert not claims.quoted("repo/a.py:1", "=", tmp_path)
    assert not claims.quoted("repo/a.py:1", "a + b", tmp_path)
    assert claims.quoted("repo/a.py:1", "total = a +", tmp_path)


def test_a_quote_starting_on_the_next_line_does_not_hold(tmp_path: Path):
    write(tmp_path / "repo/a.rs", "fn plan() {\n    return queue.len();\n}\n")
    assert not claims.quoted("repo/a.rs:1", "return queue.len();", tmp_path)
    assert claims.quoted("repo/a.rs:2", "return queue.len();", tmp_path)
    assert claims.quoted("repo/a.rs:1", "plan() { return queue", tmp_path)


def test_an_escaping_or_empty_citation_does_not_hold(tmp_path: Path):
    write(tmp_path / "repo/a.md", "x\n")
    assert not claims.quoted("../a.md:1", "x", tmp_path)
    assert not claims.quoted("repo/a.md:1", "  ", tmp_path)


def test_a_symlink_out_of_the_tree_does_not_hold(tmp_path: Path):
    write(tmp_path / "outside/secret.txt", "token = abc\n")
    work = tmp_path / "work"
    write(work / "repo/a.md", "token = abc\n")
    (work / "repo/link.txt").symlink_to(tmp_path / "outside/secret.txt")
    (work / "repo/inside.txt").symlink_to(work / "repo/a.md")
    assert not claims.quoted("repo/link.txt:1", "token = abc", work)
    assert not claims.cited("link.txt:1", work)
    assert claims.quoted("repo/inside.txt:1", "token = abc", work)
    assert claims.cited("inside.txt:1", work)


def test_a_citation_a_code_span_cannot_show_does_not_hold(tmp_path: Path):
    write(tmp_path / "repo/a`b.md", "x\n")
    assert claims.cited("a`b.md:1", tmp_path) is False
    write(tmp_path / "repo/ab.md", "x\n")
    assert claims.cited("ab.md:1", tmp_path)


def test_a_blank_line_shows_nothing(tmp_path: Path):
    write(tmp_path / "repo/a.md", "x\n  \ny\n")
    assert [claims.cited(f"a.md:{n}", tmp_path) for n in (1, 2, 3)] == [True, False, True]


def test_a_quote_is_rooted_at_its_own_tree(tmp_path: Path):
    write(tmp_path / "context.json", '{"token": "abcdefgh"}\n')
    write(tmp_path / "repo/a.md", "the seed MUST be set\n")
    (tmp_path / "repo/link.json").symlink_to("../context.json")
    assert not claims.quoted("link.json:1", '"token": "abcdefgh"', tmp_path / "repo")
    assert claims.quoted("a.md:1", "seed MUST be set", tmp_path / "repo")

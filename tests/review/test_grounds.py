import json
from pathlib import Path
from typing import Any

import pytest

from oakagent.basis import errors, process, store
from oakagent.review import grounds

LIB = """pub fn api() {}

#[cfg_attr(not(test), expect(dead_code, reason = "the planner will add payoff curves"))]
fn payoff(point: i64) -> i64 {
    let shown = "}";
    -point
}

#[cfg(feature = "curves")]
fn curve(point: i64) -> i64 {
    -point
}

#[cfg(test)]
mod tests {
    fn helper() {}
}
"""


class Cargo:
    """Answers each cargo command from `answers` by its subcommand, and keeps each call."""

    def __init__(self, **answers: process.Completed | errors.Error) -> None:
        self.answers = answers
        self.calls: list[dict[str, Any]] = []

    def __call__(self, argv: list[str], **options: Any) -> process.Completed:
        self.calls.append(options | {"argv": argv, "tree": sorted(options["cwd"].iterdir())})
        answer = self.answers[argv[1]]
        if isinstance(answer, errors.Error):
            raise answer
        return answer


def unfulfilled(file: str, line: int) -> str:
    message = {
        "reason": "compiler-message",
        "message": {
            "code": {"code": grounds.UNFULFILLED},
            "spans": [{"file_name": file, "line_start": line}],
        },
    }
    return json.dumps(message) + "\n"


def head(tmp_path: Path) -> Path:
    tree = tmp_path / "head"
    (tree / "src").mkdir(parents=True)
    (tree / "Cargo.toml").write_text('[package]\nname = "core"\n')
    (tree / "src/lib.rs").write_text(LIB)
    return tree


def bench(tmp_path: Path, cargo: Cargo) -> grounds.Bench:
    return grounds.Bench(cargo, store.Disk(tmp_path / "state"), 60)


def test_code_rustc_finds_dead_outside_tests_is_unreached(tmp_path: Path) -> None:
    cargo = Cargo(check=process.Completed(0, '{"reason": "build-finished"}\nnot json\n', ""))
    tree, checks = head(tmp_path), bench(tmp_path, cargo)
    proof = grounds.dead(checks, tree, "src/lib.rs:3", "src/lib.rs", 6)
    assert proof.holds and "fulfilled" in proof.said
    assert grounds.dead(checks, tree, "src/lib.rs:3", "src/lib.rs", 5).holds
    # One check of the head serves every claim, run over a copy of it with the project's PATH.
    [call] = cargo.calls
    assert call["argv"] == list(grounds.CHECK)
    assert call["extra"] == {}
    assert [p.name for p in call["tree"]] == ["Cargo.toml", "src"]
    assert call["cwd"] != tree and not call["cwd"].exists()


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (process.Completed(0, unfulfilled("src/lib.rs", 3), ""), "unfulfilled"),
        (process.Completed(101, "", "error[E0425]"), "failed with exit 101"),
        (errors.Error("cargo is not installed"), "did not run: cargo is not installed"),
    ],
)
def test_code_rustc_does_not_prove_dead_is_not_unreached(
    tmp_path: Path, answer: Any, said: str
) -> None:
    proof = grounds.dead(
        bench(tmp_path, Cargo(check=answer)), head(tmp_path), "src/lib.rs:3", "src/lib.rs", 6
    )
    assert not proof.holds and said in proof.said


def test_an_unfulfilled_expectation_elsewhere_leaves_the_ground_standing(tmp_path: Path) -> None:
    cargo = Cargo(check=process.Completed(0, unfulfilled("src/other.rs", 3), ""))
    assert grounds.dead(
        bench(tmp_path, cargo), head(tmp_path), "src/lib.rs:3", "src/lib.rs", 6
    ).holds


@pytest.mark.parametrize(
    ("evidence", "line", "said"),
    [
        ("src/lib.rs:1", 6, "not the attribute"),
        ("src/lib.rs:3", 11, "does not hold src/lib.rs:11"),
        ("src/lib.rs:3", 3, "does not hold"),
        ("src/lib.rs:99", 6, "no line of the head"),
        ("../lib.rs:3", 6, "no line of the head"),
    ],
)
def test_an_attribute_that_does_not_cover_the_line_runs_nothing(
    tmp_path: Path, evidence: str, line: int, said: str
) -> None:
    cargo = Cargo()
    proof = grounds.dead(bench(tmp_path, cargo), head(tmp_path), evidence, "src/lib.rs", line)
    assert not proof.holds and said in proof.said
    assert cargo.calls == []


def test_a_tree_without_a_cargo_manifest_at_its_top_proves_nothing(tmp_path: Path) -> None:
    tree = head(tmp_path)
    (tree / "Cargo.toml").unlink()
    proof = grounds.dead(bench(tmp_path, Cargo()), tree, "src/lib.rs:3", "src/lib.rs", 6)
    assert proof == grounds.Proof(False, "the tree has no Cargo.toml at its top")


@pytest.mark.parametrize(
    ("file", "source", "path", "holds"),
    [
        ("src/lib.rs", "#[expect(dead_code)]\nmod planner;\n", "src/planner.rs", True),
        ("src/lib.rs", "#[expect(dead_code)]\npub mod planner;\n", "src/planner/curve.rs", True),
        ("src/lib.rs", "#[expect(dead_code)]\nmod planner;\n", "src/plans.rs", False),
        ("src/net.rs", "#[cfg(test)]\nmod mock;\n", "src/net/mock.rs", True),
        ("src/net.rs", "#![cfg(test)]\nfn a() {}\n", "src/net/deep.rs", True),
        ("src/lib.rs", "#![cfg(test)]\nfn a() {}\n", "src/other.rs", False),
        ("src/lib.rs", "#![cfg(test)]\nfn a() {}\n", "src/lib.rs", True),
    ],
)
def test_an_attribute_covers_its_item_and_the_files_of_the_module_it_declares(
    file: str, source: str, path: str, holds: bool
) -> None:
    lines = source.splitlines()
    assert grounds.covers(lines, file, 1, path, 2) is holds


def test_the_extent_of_an_item_skips_braces_in_literals_and_comments() -> None:
    lines = ['#[x(a = "{")]', "fn f() { // }", "    let c = '{';", "}", "fn g() {}"]
    assert grounds.extent(lines, 1) == (1, 4)
    assert grounds.extent(["#[x]", "struct S([u8; 4]);"], 1) == (1, 2)
    assert grounds.extent(["#[x]", "fn f() {"], 1) is None


def metadata(*packages: dict[str, Any]) -> process.Completed:
    return process.Completed(0, json.dumps({"workspace_root": "/w", "packages": packages}), "")


CORE = {
    "name": "core",
    "manifest_path": "/w/Cargo.toml",
    "features": {"default": ["std"], "std": ["alloc"], "alloc": [], "curves": []},
    "dependencies": [],
}


def app(**changes: Any) -> dict[str, Any]:
    return {
        "name": "app",
        "manifest_path": "/w/app/Cargo.toml",
        "features": {},
        "dependencies": [{"name": "core", "features": []}],
    } | changes


@pytest.mark.parametrize(
    ("packages", "said"),
    [
        ([CORE, app()], None),
        ([CORE | {"features": {"default": ["curves"], "curves": []}}], "on by default"),
        ([CORE, app(dependencies=[{"name": "core", "features": ["curves"]}])], "app turns"),
        ([CORE, app(features={"plot": ["core/curves"]})], "a feature of app"),
        ([CORE, app(features={"plot": ["core?/curves"]})], "a feature of app"),
        (
            [
                CORE,
                app(
                    dependencies=[{"name": "core", "rename": "base", "features": []}],
                    features={"plot": ["base/curves"]},
                ),
            ],
            "a feature of app",
        ),
        ([CORE | {"features": {}}], "has no feature curves"),
    ],
)
def test_a_feature_gates_the_code_only_when_no_default_build_turns_it_on(
    tmp_path: Path, packages: list[dict[str, Any]], said: str | None
) -> None:
    cargo = Cargo(metadata=metadata(*packages))
    proof = grounds.gated(
        bench(tmp_path, cargo), head(tmp_path), "src/lib.rs:9", "curves", "src/lib.rs", 11
    )
    assert proof.holds is (said is None)
    assert said is None or said in proof.said
    assert cargo.calls[0]["argv"] == list(grounds.METADATA)


def test_a_feature_attribute_must_name_the_feature_claimed(tmp_path: Path) -> None:
    cargo = Cargo(metadata=metadata(CORE))
    checks, tree = bench(tmp_path, cargo), head(tmp_path)
    assert not grounds.gated(checks, tree, "src/lib.rs:9", "std", "src/lib.rs", 11).holds
    assert not grounds.gated(checks, tree, "src/lib.rs:9", 'x"]', "src/lib.rs", 11).holds
    assert cargo.calls == []


def test_the_owner_of_a_path_is_the_closest_package() -> None:
    found = grounds.owner({"workspace_root": "/w", "packages": [CORE, app()]}, "app/src/main.rs")
    assert found is not None and found["name"] == "app"


def test_a_test_only_scope_is_unreached(tmp_path: Path) -> None:
    tree = head(tmp_path)
    assert grounds.tested(tree, "src/lib.rs:14", "src/lib.rs", 16).holds
    assert not grounds.tested(tree, "src/lib.rs:14", "src/lib.rs", 6).holds
    assert not grounds.tested(tree, "src/lib.rs:9", "src/lib.rs", 11).holds


INLINE = [
    {
        "id": 7,
        "path": "src/lib.rs",
        "line": 6,
        "own": True,
        "body": "This negation overflows at i64::MIN.",
    },
    {"id": 8, "path": "src/lib.rs", "in_reply_to_id": 7, "body": "Known: wraps at the minimum."},
    {"id": 9, "path": "src/lib.rs", "line": None, "body": "Overflows at the minimum value."},
    {"id": 10, "path": "src/lib.rs", "line": None, "body": "Negating i64::MIN overflows."},
    {"id": 11, "path": "src/lib.rs", "in_reply_to_id": 10, "trusted": True, "body": "Intended."},
    {"id": 12, "path": "src/lib.rs", "line": None, "trusted": True, "body": "MIN overflows here."},
    {"id": 13, "path": "src/lib.rs", "line": None, "body": "Wraps at i64::MIN, by design."},
    {"id": 14, "path": "src/lib.rs", "in_reply_to_id": 13, "body": "Agreed, wraps at i64::MIN."},
    {"id": 15, "path": "src/lib.rs", "line": 6, "body": "Covered: overflow at MIN is known."},
    {"id": 16, "path": "src/lib.rs", "line": None, "own": True, "body": "MIN overflows, as said."},
]


@pytest.mark.parametrize(
    ("id", "quote", "path", "said", "thread"),
    [
        (7, "overflows at i64::MIN", "src/lib.rs", "raises it", 7),
        (8, "wraps at the minimum", "src/lib.rs", "raises it", 7),
        (7, "overflows at i64::MIN", "src/main.rs", "not src/main.rs", None),
        (7, "MIN", "src/lib.rs", "does not hold the quote", None),
        (7, "underflows somewhere", "src/lib.rs", "does not hold the quote", None),
        (9, "Overflows at the minimum", "src/lib.rs", "nobody trusted wrote", None),
        (15, "overflow at MIN is known", "src/lib.rs", "nobody trusted wrote", None),
        (16, "MIN overflows, as said", "src/lib.rs", "lines the head changed", None),
        (10, "Negating i64::MIN overflows", "src/lib.rs", "a trusted person spoke in", 10),
        (12, "MIN overflows here", "src/lib.rs", "a trusted person spoke in", 12),
        (14, "wraps at i64::MIN", "src/lib.rs", "nobody trusted wrote", None),
        (5, "overflows at i64::MIN", "src/lib.rs", "no review comment 5", None),
    ],
)
def test_a_cover_is_a_quoted_comment_on_the_same_file_on_the_head_or_heard(
    id: int, quote: str, path: str, said: str, thread: int | None
) -> None:
    proof, root = grounds.said(INLINE, id, quote, path)
    assert said in proof.said and proof.holds is (thread is not None) and root == thread


def test_an_attribute_in_a_comment_or_a_string_proves_nothing(tmp_path: Path) -> None:
    tree = head(tmp_path)
    cases = [
        "/*\n#[cfg(test)]\n*/\npub fn live() {\n    run();\n}\n",
        "/* /* */\n#[cfg(test)]\n*/\npub fn live() {\n    run();\n}\n",
        'const A: &str = "\n#[cfg(test)]\n";\npub fn live() {\n    run();\n}\n',
        'const A: &str = r#"\n#[cfg(test)]\n"#;\npub fn live() {\n    run();\n}\n',
    ]
    for source in cases:
        (tree / "src/lib.rs").write_text(source)
        proof = grounds.tested(tree, "src/lib.rs:2", "src/lib.rs", 5)
        assert not proof.holds and "comment or a string" in proof.said, source
    # A quote in a char, a lifetime and a closed comment leave the next line as code.
    (tree / "src/lib.rs").write_text(
        "const Q: char = '\"'; /* a */ fn f<'a>(x: &'a str) {}\n"
        "#[cfg(test)]\nmod t {\n    fn x() {}\n}\n"
    )
    assert grounds.tested(tree, "src/lib.rs:2", "src/lib.rs", 4).holds


def test_a_string_continued_on_the_next_line_keeps_the_count_of_lines() -> None:
    lines = ['let s = "one \\', 'two";', "#[expect(dead_code)]", "fn f() {}"]
    assert grounds.code(lines) == {1, 3, 4}


def test_a_head_that_can_silence_the_warning_proves_no_code_dead(tmp_path: Path) -> None:
    tree = head(tmp_path)
    cargo = Cargo(check=process.Completed(0, "", ""))
    assert grounds.dead(bench(tmp_path, cargo), tree, "src/lib.rs:3", "src/lib.rs", 6).holds
    (tree / "src/main.rs").write_text("#![allow(unfulfilled_lint_expectations)]\n")
    proof = grounds.dead(bench(tmp_path, cargo), tree, "src/lib.rs:3", "src/lib.rs", 6)
    assert not proof.holds and "src/main.rs can silence" in proof.said

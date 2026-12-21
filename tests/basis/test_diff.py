import pytest

from oakagent.basis import diff, repository
from oakagent.basis.diff import Kind, Line
from oakagent.checks import typos

PATCH = (
    "diff --git a/a.md b/a.md\n--- a/a.md\n+++ b/a.md\n@@ -1,3 +1,4 @@\n keep\n"
    "--- a/x\n+++ b/evil.md\n+\n same\n\\ No newline at end of file\n"
    "diff --git a/x y b/x y\n--- a/x y\t\n+++ b/x y\t\n@@ -0,0 +1 @@\n+z\n"
    "diff --git a/old.rs b/new.rs\nsimilarity index 100%\nrename from old.rs\nrename to new.rs\n"
)


def test_a_hunk_holds_the_lines_its_header_counts_whatever_they_start_with() -> None:
    first, spaced, renamed = diff.files(PATCH)
    assert (first.old, first.new) == ("a.md", "a.md")
    assert list(first.lines()) == [
        Line(1, 1, "keep"),
        Line(2, None, "-- a/x"),
        Line(None, 2, "++ b/evil.md"),
        Line(None, 3, ""),
        Line(3, 4, "same"),
    ]
    assert [line.kind for line in first.lines()][:3] == [Kind.CONTEXT, Kind.REMOVED, Kind.ADDED]
    assert first.text.startswith("diff --git a/a.md") and first.text.endswith("of file\n")
    assert spaced.path == "x y" and spaced.old == "x y"
    assert renamed.path == "new.rs" and renamed.names == {"new.rs", "old.rs"}
    assert "".join(file.text for file in diff.files(PATCH)) == PATCH


def test_every_reader_agrees_on_the_lines_a_patch_adds() -> None:
    right = {(p, n): t for (p, n, s), t in repository.lines(PATCH).items() if s == "RIGHT"}
    added = {(p, n): t for p, n, t in typos.added(PATCH)}
    assert added == {key: right[key] for key in added}
    assert set(added) == {("a.md", 2), ("a.md", 3), ("x y", 1)}


@pytest.mark.parametrize(
    "patch",
    [
        "+++ b/a\n@@ -1 +1,2 @@\n x\n",
        "@@ -0,0 +1 @@\n+x\n",
        "+++ b/a\n+x\n",
        "+++ b/a\n@@ -0,0 +1 @@\n+x\n+y\n",
    ],
)
def test_a_strict_read_refuses_what_git_would_read_otherwise(patch: str) -> None:
    with pytest.raises(diff.Unreadable, match=diff.UNREADABLE):
        list(diff.files(patch, strict=True))


def test_an_adding_read_refuses_a_removed_line() -> None:
    with pytest.raises(diff.Unreadable, match=diff.ADDING):
        list(diff.files("+++ b/a\n@@ -1 +1 @@\n-x\n+y\n", strict=True, adding=True))


@pytest.mark.parametrize(
    ("row", "path"),
    [
        ('diff --git "a/x\\"y.rs" "b/x\\"y.rs"', 'x"y.rs'),
        ('diff --git "a/caf\\303\\251\\t.rs" "b/caf\\303\\251\\t.rs"', "café\t.rs"),
        ("diff --git a/evil b/build.rs b/evil b/build.rs", "evil b/build.rs"),
        ("diff --git a/old.rs b/new.rs", "new.rs"),
    ],
)
def test_a_file_without_headers_is_named_as_git_wrote_it(row: str, path: str) -> None:
    [file] = diff.files(f"{row}\nold mode 100644\nnew mode 100755\n")
    assert file.path == path and not file.garbled

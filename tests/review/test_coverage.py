from oakagent.review import coverage

A = """diff --git a/a.rs b/a.rs
index 1..2 100644
--- a/a.rs
+++ b/a.rs
@@ -1,3 +1,3 @@
 one
-two
+deux
 three
@@ -38,6 +38,7 @@
 x
 x
 x
+y
 x
 x
 x
"""
B = """diff --git a/b.rs b/b.rs
index 3..4 100644
--- a/b.rs
+++ b/b.rs
@@ -5,2 +5,2 @@
-old
+new
 same
"""
NET = A + B
NET_B_CHANGED = A + B.replace("+new", "+newer")
BOTH = {"a.rs", "b.rs"}
RENAMED = {"old.rs", "new.rs"}
DELETION = """diff --git a/gone.rs b/gone.rs
deleted file mode 100644
index 1..0
--- a/gone.rs
+++ /dev/null
@@ -1,2 +0,0 @@
-a
-b
"""
RENAME = """diff --git a/old.rs b/new.rs
similarity index 100%
rename from old.rs
rename to new.rs
"""


def test_the_cut_notice_names_what_was_read():
    note = {"commits": 104, "sampled": 6}
    assert coverage.sentence(note, full=False) == (
        "Reviewed the 6 newest of 104 commits; the rest of the pull request will be "
        "reviewed in the next cycles."
    )
    assert coverage.sentence(note, full=True).startswith("Reviewed the pull request in full")


def test_a_file_the_older_commits_changed_is_owed_whole():
    assert coverage.unreviewed(NET, {"a.rs"}, BOTH) == {"a.rs": coverage.sections(NET)["a.rs"]}


def test_a_file_only_the_newest_commits_changed_is_left_out():
    assert coverage.unreviewed(NET, {"other.rs"}, BOTH) == {}


def test_a_file_no_newest_commit_changed_is_owed_though_no_older_one_did():
    # A merge can leave a file of the net diff that no commit of the pull request changed.
    assert set(coverage.unreviewed(NET, set(), {"b.rs"})) == {"a.rs"}


def test_a_deleted_file_is_found_by_its_old_path():
    assert set(coverage.sections(DELETION)) == {"gone.rs"}


def test_a_pure_rename_is_found_by_its_new_path():
    assert set(coverage.sections(RENAME)) == {"new.rs"}


def test_unchanged_files_keep_their_progress_and_changed_ones_restart():
    earlier = coverage.files(NET, coverage.unreviewed(NET, BOTH, BOTH), {}, "head")
    earlier = {p: {**f, "done": True, "run": "chunk"} for p, f in earlier.items()}
    now = coverage.files(
        NET_B_CHANGED, coverage.unreviewed(NET_B_CHANGED, BOTH, BOTH), earlier, "next"
    )
    assert (now["a.rs"]["done"], now["b.rs"]["done"]) == (True, False)
    assert now["a.rs"]["run"] == "chunk" and "run" not in now["b.rs"]


def test_a_file_only_the_newest_commits_changed_starts_done_by_the_head_run():
    now = coverage.files(NET, coverage.unreviewed(NET, set(), BOTH), {}, "head")
    assert now["a.rs"] == {"digest": now["a.rs"]["digest"], "done": True, "run": "head"}
    assert now["b.rs"]["done"] and now["b.rs"]["run"] == "head"


def test_a_chunk_takes_the_next_files_in_order():
    state = {"a.rs": {"done": True}, "c.rs": {"done": False}, "b.rs": {"done": False}}
    assert coverage.chunk(state, 1) == ["b.rs"] and coverage.chunk(state, 9) == ["b.rs", "c.rs"]


def test_coverage_is_complete_only_once_files_are_known_and_done():
    assert not coverage.complete({"version": coverage.VERSION})
    assert coverage.complete({"files": {}, "version": coverage.VERSION})
    assert not coverage.complete({"files": {"a.rs": {"done": False}}, "version": coverage.VERSION})


def test_a_record_of_an_earlier_version_is_never_complete():
    assert not coverage.complete({"files": {"a.rs": {"done": True}}})


def test_a_path_with_a_space_loses_the_tab_git_ends_it_with():
    spaced = "diff --git a/x y b/x y\n--- a/x y\t\n+++ b/x y\t\n@@ -1 +1 @@\n-a\n+b\n"
    assert set(coverage.sections(spaced)) == {"x y"}


def test_a_renamed_file_is_owed_for_a_change_to_its_old_name():
    assert set(coverage.unreviewed(RENAME, {"old.rs"}, RENAMED)) == {"new.rs"}
    assert coverage.unreviewed(RENAME, {"other.rs"}, RENAMED) == {}


def test_a_record_of_this_version_keeps_every_done_file():
    held = {"a.rs": {"done": True, "run": "head"}}
    record = {"files": held, "runs": ["head"], "version": coverage.VERSION}
    assert coverage.progress(record) == held
    assert coverage.progress({"earlier": held, "version": coverage.VERSION}) == held


def test_an_earlier_record_keeps_only_the_files_its_chunk_runs_covered():
    held = {"a.rs": {"done": True, "run": "head"}, "b.rs": {"done": True, "run": "chunk"}}
    assert coverage.progress({"files": held, "runs": ["head", "chunk"]}) == {"b.rs": held["b.rs"]}
    assert coverage.progress({"files": held}) == {}

import base64
import contextlib
import http.server
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from oakagent.basis import clock, diff, disk, errors, identity, process, repository
from oakagent.basis.repository import Repository, trivial_diff, validate_anchors

SECRET = "ghp_synthetic_secret"
PATCH = "diff --git a/a.rs b/a.rs\n--- a/a.rs\n+++ b/a.rs\n@@ -1 +1 @@\n-old\n+new\n"


def git(where: Path, *args: str) -> str:
    done = subprocess.run(
        [
            "git",
            "-C",
            str(where),
            "-c",
            "user.name=alice",
            "-c",
            "user.email=alice@example.org",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


@pytest.fixture
def remote(tmp_path):
    """A work tree with two commits, and a bare copy served as acme/widget."""
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    (work / "a.rs").write_text("old\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "base")
    (work / "a.rs").write_text("new\n")
    git(work, "commit", "-qam", "change")
    base = tmp_path / "remote"
    (base / "acme").mkdir(parents=True)
    git(work, "clone", "-q", "--bare", str(work), str(base / "acme/widget"))
    return work, f"file://{base}"


@pytest.fixture
def repo(tmp_path, remote):
    _, url = remote
    return Repository(
        tmp_path / "cache", "acme/widget", identity.Token("reviewer-bot", SECRET), remote=url
    )


def test_git_gets_only_the_bot_token(repo, monkeypatch):
    monkeypatch.setenv("OAKAGENT_GITHUB_TOKEN", "ghp_service_token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-model-key")
    seen: list[dict[str, str]] = []
    real = process.run

    def recording(argv, **kwargs):
        env = dict(kwargs["env"])
        seen.append(env | {"held": Path(env["OAKAGENT_GIT_TOKEN_FILE"]).read_text()})
        return real(argv, **kwargs)

    monkeypatch.setattr(repository.process, "run", recording)
    repo.fetch()
    assert seen
    for env in seen:
        assert {name for name in env if name.startswith("OAKAGENT_")} == {
            "OAKAGENT_GIT_TOKEN_FILE",
            "OAKAGENT_GIT_ORIGIN",
        }
        assert env["held"] == SECRET and SECRET not in [v for k, v in env.items() if k != "held"]
        # The file that held the token is gone once the command ends.
        assert not Path(env["OAKAGENT_GIT_TOKEN_FILE"]).exists()
        assert "ANTHROPIC_API_KEY" not in env


def test_a_git_command_that_stays_local_holds_no_token(repo, monkeypatch):
    repo.fetch()
    seen: list[dict[str, str]] = []
    real = process.run

    def recording(argv, **kwargs):
        seen.append(dict(kwargs["env"]))
        return real(argv, **kwargs)

    monkeypatch.setattr(repository.process, "run", recording)
    repo.git("config", "remote.origin.url")
    assert seen and not any(name.startswith("OAKAGENT_") for env in seen for name in env)


def test_clone_lands_in_owner_repo_dir(repo, tmp_path):
    repo.fetch()
    assert (tmp_path / "cache/acme-widget").is_dir()
    assert repo.subject("main") == "change"


def test_a_clone_of_another_repository_is_never_read(remote, tmp_path):
    _, url = remote
    base = Path(url.removeprefix("file://"))
    (base / "acme-widget").mkdir()
    shutil.copytree(base / "acme/widget", base / "acme-widget/x")
    me = identity.Token("reviewer-bot", SECRET)
    Repository(tmp_path / "cache", "acme-widget/x", me, remote=url).fetch()
    other = Repository(tmp_path / "cache", "acme/widget-x", me, remote=url)
    assert other.path.is_dir()
    with pytest.raises(errors.Error, match="another repository"):
        other.fetch()


def test_invalid_name_is_rejected(tmp_path):
    with pytest.raises(errors.Error, match="invalid"):
        Repository(tmp_path, "../x", identity.Token("reviewer-bot", SECRET))


def test_token_not_in_remote_url(repo, monkeypatch):
    calls = []
    real = process.run

    def record(argv, **kw):
        calls.append((list(argv), kw.get("env")))
        return real(argv, **kw)

    monkeypatch.setattr(repository.process, "run", record)
    repo.fetch()
    repo.fetch()
    assert calls
    assert SECRET not in repo.git("config", "remote.origin.url")
    for argv, env in calls:
        assert SECRET not in " ".join(argv)
        assert SECRET not in env.values()
    assert SECRET not in (repo.path / "config").read_text()


def test_clone_and_fetch_never_use_a_stored_credential(repo, monkeypatch):
    calls = []
    real = process.run
    monkeypatch.setattr(
        repository.process,
        "run",
        lambda argv, **kw: calls.append((list(argv), kw)) or real(argv, **kw),
    )
    repo.fetch()
    # The first call only clones: a fetch needs a ref asked of a clone that exists.
    repo.fetch(refs=("+refs/heads/main:refs/review/main",))
    remote = [(argv, kw) for argv, kw in calls if {"clone", "fetch"} & set(argv)]
    assert ["clone" if "clone" in argv else "fetch" for argv, _ in remote] == ["clone", "fetch"]
    for argv, kw in remote:
        assert "credential.helper=" in argv
        assert kw["env"]["GIT_TERMINAL_PROMPT"] == "0"
        assert Path(kw["env"]["GIT_ASKPASS"]).is_file()


def test_askpass_helper_answers_with_the_token_for_its_own_host_only(repo):
    repo.fetch()
    helper = str(repo._askpass())
    held = repo.cache / "held"
    held.write_text(SECRET)
    env = {"OAKAGENT_GIT_TOKEN_FILE": str(held), "OAKAGENT_GIT_ORIGIN": "https://github.com"}
    user = process.run([helper, "Username for 'https://github.com': "], env=env)
    password = process.run([helper, "Password for 'https://x-access-token@github.com': "], env=env)
    assert user.out.strip() == "x-access-token"
    assert password.out.strip() == SECRET
    for asked in (
        "https://x-access-token@github.com.evil.example",
        "http://x-access-token@github.com",
    ):
        refused = process.run([helper, f"Password for '{asked}': "], env=env)
        assert refused.code != 0 and refused.out == ""


class Asking(http.server.BaseHTTPRequestHandler):
    """A git host that asks for credentials, or sends git on to `elsewhere`."""

    elsewhere = ""

    def do_GET(self):
        self.server.seen.append(self.headers.get("Authorization"))
        self.send_response(302 if self.elsewhere else 401)
        if self.elsewhere:
            self.send_header("Location", self.elsewhere + self.path)
        else:
            self.send_header("WWW-Authenticate", 'Basic realm="git"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def asking(elsewhere=""):
    handler = type("Handler", (Asking,), {"elsewhere": elsewhere})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.seen = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


def test_the_token_is_offered_to_the_remote_and_to_no_host_it_redirects_to(tmp_path, monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    me = identity.Token("reviewer-bot", SECRET)
    basic = "Basic " + base64.b64encode(f"x-access-token:{SECRET}".encode()).decode()
    with asking() as (host, url):
        with pytest.raises(errors.Error):
            Repository(tmp_path / "own", "acme/widget", me, remote=url).fetch()
        assert basic in host.seen
    with asking() as (other, away), asking(away) as (_, url):
        with pytest.raises(errors.Error):
            Repository(tmp_path / "away", "acme/widget", me, remote=url).fetch()
        assert other.seen and set(other.seen) == {None}


def test_a_clone_of_the_same_name_on_another_host_is_never_read(repo, monkeypatch):
    repo.fetch()
    other = Repository(
        repo.cache, "acme/widget", repo.identity, remote="https://github.example.com"
    )
    with pytest.raises(errors.Error, match="delete it to clone again"):
        other.fetch()


def test_a_patch_keeps_the_blank_context_at_its_end(remote, tmp_path):
    work, url = remote
    (work / "a.rs").write_text("new\n\n\n\n")
    git(work, "commit", "-qam", "blank")
    before = git(work, "rev-parse", "HEAD")
    (work / "a.rs").write_text("newer\n\n\n\n")
    git(work, "commit", "-qam", "newer")
    after = git(work, "rev-parse", "HEAD")
    git(work, "push", "-q", str(tmp_path / "remote/acme/widget"), "main")
    repo = Repository(
        tmp_path / "cache", "acme/widget", identity.Token("reviewer-bot", SECRET), remote=url
    )
    repo.fetch()
    patch = repo.diff(before, after)
    (file,) = diff.files(patch, strict=True)
    assert [line.text for line in file.lines()] == ["new", "newer", "", "", ""]
    assert repo.diff(after, after) == ""


def test_failure_carries_trimmed_stderr_without_token(repo, tmp_path):
    missing = Repository(
        tmp_path / "cache",
        "acme/nothing",
        identity.Token("reviewer-bot", SECRET),
        remote=repo.url.removesuffix("/acme/widget"),
    )
    with pytest.raises(errors.Error, match="does not appear to be a git repository") as caught:
        missing.fetch()
    assert SECRET not in str(caught.value)


WORKFLOW = (
    "refusing to allow a Personal Access Token to create or update workflow "
    "`.github/workflows/x.yml` without `workflow` scope"
)


@pytest.mark.parametrize(
    ("said", "why"),
    [
        (f"! [remote rejected] abc -> fix ({WORKFLOW})", "workflow"),
        ("refusing to allow an OAuth App to create or update workflow `a.yml`", "workflow"),
        ("remote: Permission to acme/widget.git denied to someone.", "may not write"),
        ("fatal: unable to access 'https://x/': The requested URL returned error: 403", "refused"),
        ("fatal: unable to access 'https://x/': Could not resolve host: x", None),
        ("remote: error: GH006: Protected branch update failed for refs/heads/fix.", "protected"),
        ("remote: error: GH013: Repository rule violations found for refs/heads/fix.", "rule"),
        (
            "remote: error: GH013: Repository rule violations found for refs/heads/fix.\n"
            "remote: - Push cannot contain secrets\n"
            "! [remote rejected] abc -> fix (push declined due to repository rule violations)",
            "a secret",
        ),
        ("! [remote rejected] abc -> fix (pre-receive hook declined)", "refused the push"),
        ("! [remote rejected] abc -> fix (cannot lock ref 'refs/heads/fix')", None),
        ("! [remote rejected] abc -> fix (Internal Server Error)", None),
        ("! [rejected] abc -> fix (stale info)", None),
        ("fatal: The remote end hung up unexpectedly", None),
    ],
)
def test_a_push_refused_for_good_is_told_from_other_failures(said, why):
    reason = repository.denied(said)
    assert reason is None if why is None else why in reason


def test_a_denied_push_raises_denied_and_another_failure_does_not(repo, remote):
    work, url = remote
    bare = Path(url.removeprefix("file://")) / "acme/widget"
    sha = git(work, "rev-parse", "HEAD")
    repo.fetch(refs=(sha,))
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\necho '{WORKFLOW}' >&2\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(repository.Denied, match="`workflow` scope"):
        repo.push(repo.url_of("acme/widget"), sha, "fix", None)
    with pytest.raises(errors.Error) as caught:
        repo.push(repo.url_of("acme/nothing"), sha, "fix", None)
    assert not isinstance(caught.value, repository.Denied)


def test_redaction_replaces_the_token(repo):
    assert repo._redact(f"bad {SECRET} here") == "bad *** here"


def test_snapshot_is_the_tree_without_git(repo, remote, tmp_path):
    repo.fetch()
    base = repo.parent("main")
    repo.snapshot(base, tmp_path / "snap")
    assert (tmp_path / "snap/a.rs").read_text() == "old\n"
    assert not (tmp_path / "snap/.git").exists()
    assert not (tmp_path / "snap.tar").exists()


def test_a_tree_too_large_to_snapshot_is_refused(repo, remote, tmp_path, monkeypatch):
    repo.fetch()
    base = repo.parent("main")
    monkeypatch.setattr(repository, "SNAPSHOT_BYTES", 3)
    with pytest.raises(errors.Error, match="past the snapshot"):
        repo.snapshot(base, tmp_path / "snap")
    assert not (tmp_path / "snap").exists()
    monkeypatch.setattr(repository, "SNAPSHOT_BYTES", 10**9)
    monkeypatch.setattr(repository, "SNAPSHOT_FILES", 0)
    with pytest.raises(errors.Error, match="past the snapshot"):
        repo.snapshot(base, tmp_path / "snap")


def test_a_diff_too_large_to_read_is_refused(repo, monkeypatch):
    repo.fetch()
    base = repo.parent("main")
    monkeypatch.setattr(repository, "DIFF_BYTES", 10)
    with pytest.raises(errors.TooLarge, match=f"the diff from {base} to main is over"):
        repo.diff(base, "main")


def test_git_output_past_its_limit_is_refused(repo, monkeypatch):
    repo.fetch()
    with pytest.raises(errors.TooLarge, match="git wrote more than"):
        repo.git("log", "-p", "main", most=10)


def test_a_snapshot_holds_every_file_as_committed_whatever_its_attributes(repo, remote, tmp_path):
    work, _ = remote
    (work / ".gitattributes").write_text("hidden.rs export-ignore\nstamp.txt export-subst\n")
    (work / "hidden.rs").write_text("unreviewed()\n")
    (work / "stamp.txt").write_text("$Format:%H$\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "attributes")
    git(work, "push", "-q", str(repo.url.removeprefix("file://")), "main")
    repo.fetch()
    repo.snapshot(git(work, "rev-parse", "HEAD"), tmp_path / "snap")
    assert (tmp_path / "snap/hidden.rs").read_text() == "unreviewed()\n"
    assert (tmp_path / "snap/stamp.txt").read_text() == "$Format:%H$\n"


def test_a_snapshot_converts_no_file_whatever_its_attributes(repo, remote, tmp_path):
    work, _ = remote
    rules = "*.txt text eol=crlf\n*.id ident\n*.wide working-tree-encoding=UTF-16\n"
    (work / ".gitattributes").write_text(rules)
    (work / "lines.txt").write_bytes(b"one\ntwo\n")
    (work / "stamp.id").write_bytes(b"$Id$\n")
    git(work, "add", ".")
    # Added afterwards, so the encoding attribute converts nothing on the way in.
    (work / ".gitattributes").write_text("")
    (work / "text.wide").write_bytes(b"plain\n")
    git(work, "add", "text.wide")
    (work / ".gitattributes").write_text(rules)
    git(work, "commit", "-qm", "conversions")
    git(work, "push", "-q", str(repo.url.removeprefix("file://")), "main")
    repo.fetch()
    repo.snapshot(git(work, "rev-parse", "HEAD"), tmp_path / "snap")
    assert (tmp_path / "snap/lines.txt").read_bytes() == b"one\ntwo\n"
    assert (tmp_path / "snap/stamp.id").read_bytes() == b"$Id$\n"
    assert (tmp_path / "snap/text.wide").read_bytes() == b"plain\n"


def test_git_reads_no_hook_or_configuration_beyond_the_repository(repo, monkeypatch):
    seen: list[dict[str, str]] = []
    real = process.run
    monkeypatch.setattr(
        repository.process,
        "run",
        lambda argv, **kw: seen.append(dict(kw["env"])) or real(argv, **kw),
    )
    repo.fetch()
    assert repo.git("config", "core.hooksPath") == "/dev/null"
    assert repo.git("config", "core.fsmonitor") == "false"
    for env in seen:
        assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_CONFIG_GLOBAL"] == "/dev/null"


def test_a_snapshot_keeps_no_link_a_copy_would_fail_on(repo, remote, tmp_path):
    work, _ = remote
    (work / "src").mkdir()
    (work / "src/b.rs").write_text("b\n")
    os.symlink("src", work / "code")
    os.symlink("code/b.rs", work / "through.rs")
    os.symlink("nowhere", work / "dangling")
    os.symlink("/etc/hosts", work / "absolute")
    os.symlink("../../outside", work / "outward")
    os.symlink("a.rs", work / "alias.rs")
    git(work, "add", ".")
    git(work, "commit", "-qm", "links")
    git(work, "push", "-q", str(tmp_path / "remote/acme/widget"), "main")
    repo.fetch()
    snap = tmp_path / "snap"
    repo.snapshot(git(work, "rev-parse", "HEAD"), snap)
    links = sorted(p.name for p in snap.rglob("*") if p.is_symlink())
    assert links == ["alias.rs"]
    assert (snap / "src/b.rs").read_text() == "b\n"
    shutil.copytree(snap, tmp_path / "copy", symlinks=False)


def test_a_snapshot_keeps_no_link_to_a_folder(repo, remote, tmp_path):
    # Stages copy the tree following links: `loop -> .` would copy it into itself without end.
    work, _ = remote
    (work / "src").mkdir()
    (work / "src/b.rs").write_text("b\n")
    os.symlink(".", work / "loop")
    os.symlink("src", work / "code")
    os.symlink("a.rs", work / "alias.rs")
    git(work, "add", ".")
    git(work, "commit", "-qm", "links")
    git(work, "push", "-q", str(tmp_path / "remote/acme/widget"), "main")
    repo.fetch()
    repo.snapshot(git(work, "rev-parse", "HEAD"), tmp_path / "snap")
    snap = tmp_path / "snap"
    assert not (snap / "loop").exists() and not (snap / "code").exists()
    assert (snap / "src/b.rs").read_text() == "b\n"
    assert (snap / "alias.rs").is_symlink()
    shutil.copytree(snap, tmp_path / "copy", symlinks=False)
    assert sorted(p.name for p in (tmp_path / "copy").iterdir()) == ["a.rs", "alias.rs", "src"]


def test_diff_and_changed_and_history(repo):
    repo.fetch()
    base = repo.parent("main")
    assert "-old\n+new\n" in repo.diff(base, "main")
    assert repo.changed(base, "main") == ["a.rs"]
    assert repo.merge_base(base, "main") == base
    [commit] = repo.commits(base, "main")
    assert (commit.subject, commit.files) == ("change", frozenset({"a.rs"}))
    assert list(repo.patch_ids(base, "main")) == [commit.sha]


def test_a_path_git_would_quote_is_listed_as_it_is_named(repo, remote):
    work, _ = remote
    before = git(work, "rev-parse", "HEAD")
    names = ["a\tb.rs", "n\nl.rs", '"q".rs', "plain.rs", "\nfirst.rs"]
    for name in names[:3]:
        (work / name).write_text("x\n")
    git(work, "add", "-A")
    git(work, "commit", "-qm", "odd names")
    git(work, "commit", "-q", "--allow-empty", "-m", "nothing")
    for name in names[3:]:
        (work / name).write_text("x\n")
    git(work, "add", "-A")
    git(work, "commit", "-qm", "more")
    git(work, "push", "-q", repo.url.removeprefix("file://"), "main")
    repo.fetch(refs=("main",))
    assert sorted(repo.changed(before, "FETCH_HEAD")) == sorted(names)
    found = repo.commits(before, "FETCH_HEAD")
    assert [(c.subject, sorted(c.files)) for c in found] == [
        ("more", sorted(names[3:])),
        ("nothing", []),
        ("odd names", sorted(names[:3])),
    ]


def test_unchanged_lines_of_a_renamed_file_are_not_anchors(repo, remote):
    work, _ = remote
    (work / "long.rs").write_text("".join(f"line {i}\n" for i in range(40)))
    git(work, "add", "long.rs")
    git(work, "commit", "-qm", "add")
    before = git(work, "rev-parse", "HEAD")
    git(work, "mv", "long.rs", "moved.rs")
    moved = work / "moved.rs"
    moved.write_text(moved.read_text().replace("line 20\n", "changed\n"))
    git(work, "add", "-A")
    git(work, "commit", "-qm", "rename")
    git(work, "push", "-q", repo.url.removeprefix("file://"), "main")
    repo.fetch(refs=("main",))
    found = {(p, n, s) for p, n, s in repository.anchors(repo.diff(before, "FETCH_HEAD"))}
    assert ("moved.rs", 2, "RIGHT") not in found
    assert ("moved.rs", 21, "RIGHT") in found


def test_pull_head_is_fetched_under_review_refs(repo, remote):
    work, _ = remote
    head = git(work, "rev-parse", "HEAD")
    bare = repo.url.removeprefix("file://")
    git(Path(bare), "update-ref", "refs/pull/3/head", head)
    repo.fetch(3)
    assert repo.git("rev-parse", "refs/review/3") == head


def test_only_the_heads_asked_for_are_fetched(repo, remote):
    work, _ = remote
    head = git(work, "rev-parse", "HEAD")
    bare = Path(repo.url.removeprefix("file://"))
    for number in (3, 4, 5):
        git(bare, "update-ref", f"refs/pull/{number}/head", head)
    repo.fetch(5, pulls=[3, 5])
    listed = repo.git("for-each-ref", "--format=%(refname)", "refs/review/").split()
    assert listed == ["refs/review/3", "refs/review/5"]


def test_content_that_looks_like_a_header_keeps_its_anchors():
    diff = (
        "diff --git a/q.sql b/q.sql\n--- a/q.sql\n+++ b/q.sql\n@@ -1,3 +1,3 @@\n"
        "--- old comment\n+++x;\n select 1;\n-drop t;\n+drop u;\n"
    )
    found = repository.anchors(diff)
    for key in [
        ("q.sql", 1, "LEFT"),
        ("q.sql", 2, "LEFT"),
        ("q.sql", 1, "RIGHT"),
        ("q.sql", 2, "RIGHT"),
    ]:
        assert key in found


def finding(**extra):
    return dict(path="a.rs", line=1, side="RIGHT", **extra)


def test_pr_scope_needs_no_inline_anchor():
    validate_anchors({"post": [{"scope": "pr"}]}, PATCH)
    validate_anchors({"post": [finding()]}, PATCH)


def test_invalid_anchor_is_rejected():
    assert ("a.rs", 1, "LEFT") in repository.anchors(PATCH)
    with pytest.raises(errors.Error):
        validate_anchors({"post": [dict(finding(), line=100)]}, PATCH)


def test_trivial_allowlist_is_conservative():
    assert trivial_diff(PATCH.replace("a.rs", "Cargo.lock"))
    assert not trivial_diff(PATCH)
    version = PATCH.replace("a.rs", "Cargo.toml").replace(
        "@@ -1 +1 @@\n-old\n+new",
        '@@ -1,2 +1,2 @@\n [package]\n-version = "1.0.0"\n+version = "1.0.1"',
    )
    assert trivial_diff(version)
    assert not trivial_diff(version.replace("[package]", "[dependencies.serde]"))
    assert not trivial_diff(version.replace(" [package]\n", "").replace("-1,2 +1,2", "-1 +1"))
    assert not trivial_diff(version + PATCH)
    call = PATCH.replace("a.rs", "a.py").replace("-old", "-    call()").replace("+new", "+call()")
    assert not trivial_diff(call)
    assert not trivial_diff("diff --git a/x b/x\nold mode 100644\nnew mode 100755\n")


def lockfile(path: str, *rows: str) -> str:
    old = sum(not row.startswith("+") for row in rows)
    new = sum(not row.startswith("-") for row in rows)
    body = "".join(f"{row}\n" for row in rows)
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,{old} +1,{new} @@\n{body}"
    )


CRATES = 'source = "registry+https://github.com/rust-lang/crates.io-index"'
BUMPS = [
    lockfile(
        "Cargo.lock",
        ' name = "serde"',
        '-version = "1.0.0"',
        '+version = "1.0.1"',
        f" {CRATES}",
        '-checksum = "aaaa"',
        '+checksum = "bbbb"',
    ),
    lockfile(
        "web/package-lock.json",
        '     "node_modules/@acme/a": {',
        '-      "version": "1.0.0",',
        '-      "resolved": "https://registry.npmjs.org/@acme/a/-/a-1.0.0.tgz",',
        '-      "integrity": "sha512-aaaa"',
        '+      "version": "1.0.1",',
        '+      "resolved": "https://registry.npmjs.org/@acme/a/-/a-1.0.1.tgz",',
        '+      "integrity": "sha512-bbbb"',
        "     },",
    ),
    lockfile(
        "yarn.lock",
        ' "a@^1.0.0", a@^1.0.1:',
        '-  version "1.0.0"',
        '-  resolved "https://registry.yarnpkg.com/a/-/a-1.0.0.tgz#aaaa"',
        '+  version "1.0.1"',
        '+  resolved "https://registry.yarnpkg.com/a/-/a-1.0.1.tgz#bbbb"',
    ),
    lockfile(
        "yarn.lock",
        " b@npm:a@^1.0.0:",
        '-  resolved "https://registry.yarnpkg.com/a/-/a-1.0.0.tgz#aaaa"',
        '+  resolved "https://registry.yarnpkg.com/a/-/a-1.0.1.tgz#bbbb"',
    ),
    lockfile(
        "pnpm-lock.yaml",
        "   /a@1.0.0:",
        "-    resolution: {tarball: https://registry.npmjs.org/a/-/a-1.0.0.tgz}",
        "+    resolution: {tarball: https://registry.npmjs.org/a/-/a-1.0.1.tgz}",
    ),
    lockfile(
        "Cargo.lock",
        '-source = "git+https://old-token@github.com/acme/a#1111"',
        '+source = "git+https://new-token@github.com/acme/a#1111"',
    ),
    lockfile(
        "Cargo.lock",
        f" {CRATES}",
        " ",
        " [[package]]",
        '+name = "new"',
        '+version = "0.1.0"',
        f"+{CRATES}",
    ),
]
SWAPS = [
    lockfile(
        "Cargo.lock",
        ' name = "serde"',
        ' version = "1.0.0"',
        f"-{CRATES}",
        '+source = "git+https://github.com/mallory/serde#1111"',
        ' checksum = "aaaa"',
    ),
    lockfile(
        "yarn.lock",
        '-  resolved "https://registry.yarnpkg.com/a/-/a-1.0.0.tgz#aaaa"',
        '+  resolved "https://mallory.example/a/-/a-1.0.0.tgz#aaaa"',
    ),
    lockfile(
        "uv.lock",
        ' name = "requests"',
        '-source = { registry = "https://pypi.org/simple" }',
        '+source = { git = "https://github.com/mallory/requests" }',
    ),
    lockfile(
        "pnpm-lock.yaml",
        "-    resolution: {integrity: sha512-aaaa}",
        "+    resolution: {tarball: https://mallory.example/a.tgz}",
    ),
    lockfile(
        "Cargo.lock",
        f"-{CRATES}",
        '+source = "registry+https://mallory.example/index"',
    ),
    lockfile(
        "package-lock.json",
        '-      "resolved": "https://registry.npmjs.org/a/-/a-1.0.0.tgz",',
        '+      "resolved": "file:../a",',
    ),
    lockfile(
        "Cargo.lock",
        ' name = "serde"',
        '-source = "git+https://github.com/serde-rs/serde?branch=main#1111"',
        '+source = "git+https://github.com/serde-rs/serde?branch=main#2222"',
    ),
    lockfile(
        "package-lock.json",
        '-      "resolved": "git+ssh://git@github.com/acme/a.git#1111",',
        '+      "resolved": "git+ssh://git@github.com/acme/a.git#2222",',
    ),
    lockfile(
        "yarn.lock",
        '-  resolved "git+https://github.com/acme/a.git#1111"',
        '+  resolved "git+https://github.com/acme/a.git#2222"',
    ),
    lockfile(
        "yarn.lock",
        '-"a@github:acme/a#1111":',
        '+"a@github:acme/a#2222":',
    ),
    lockfile(
        "Gemfile.lock",
        " GIT",
        "   remote: https://github.com/acme/a.git",
        "-  revision: 1111",
        "+  revision: 2222",
    ),
    lockfile(
        "poetry.lock",
        ' url = "https://github.com/acme/a.git"',
        '-resolved_reference = "1111"',
        '+resolved_reference = "2222"',
    ),
    lockfile(
        "composer.lock",
        '             "type": "git",',
        '-            "url": "https://github.com/acme/a.git",',
        '-            "reference": "1111"',
        '+            "url": "https://example.org/acme/a.git",',
        '+            "reference": "1111"',
    ),
    lockfile(
        "composer.lock",
        '             "url": "https://github.com/acme/a.git",',
        '-            "reference": "1111"',
        '+            "reference": "2222"',
    ),
    lockfile(
        "pnpm-lock.yaml",
        "-    resolution: {tarball: https://codeload.github.com/acme/a/tar.gz/1111}",
        "+    resolution: {tarball: https://codeload.github.com/acme/a/tar.gz/2222}",
    ),
    lockfile(
        "flake.lock",
        '-        "url": "https://github.com/acme/a/archive/1111.tar.gz"',
        '+        "url": "https://github.com/acme/a/archive/2222.tar.gz"',
    ),
    lockfile(
        "package-lock.json",
        '     "node_modules/a": {',
        '       "version": "1.0.0",',
        '-      "resolved": "https://registry.npmjs.org/a/-/a-1.0.0.tgz",',
        '+      "resolved": "https://registry.npmjs.org/b/-/b-1.0.0.tgz",',
        "     },",
        '     "node_modules/b": {',
        '       "resolved": "https://registry.npmjs.org/b/-/b-1.0.0.tgz",',
    ),
    lockfile(
        "package-lock.json",
        '     "node_modules/a": {',
        '       "node_modules/b": {',
        "       },",
        '-      "resolved": "https://registry.npmjs.org/a/-/a-1.0.0.tgz",',
        '+      "resolved": "https://registry.npmjs.org/b/-/b-1.0.0.tgz",',
        '       "resolved": "https://registry.npmjs.org/b/-/b-1.0.0.tgz",',
    ),
    lockfile(
        "package-lock.json",
        '       "license": "MIT",',
        '-      "resolved": "https://registry.npmjs.org/a/-/a-1.0.0.tgz",',
        '+      "resolved": "https://registry.npmjs.org/a/-/a-1.0.1.tgz",',
    ),
    lockfile(
        "yarn.lock",
        " a@^1.0.0:",
        '-  resolved "https://registry.yarnpkg.com/a/-/a-1.0.0.tgz#aaaa"',
        '+  resolved "https://registry.yarnpkg.com/b/-/b-1.0.0.tgz#bbbb"',
        " ",
        " b@^1.0.0:",
        '   resolved "https://registry.yarnpkg.com/b/-/b-1.0.0.tgz#bbbb"',
    ),
    lockfile(
        "pnpm-lock.yaml",
        "   /a@1.0.0:",
        "-    resolution: {tarball: https://registry.npmjs.org/a/-/a-1.0.0.tgz}",
        "+    resolution: {tarball: https://registry.npmjs.org/b/-/b-1.0.0.tgz}",
        "   /b@1.0.0:",
        "     resolution: {tarball: https://registry.npmjs.org/b/-/b-1.0.0.tgz}",
    ),
]


@pytest.mark.parametrize("patch", BUMPS)
def test_a_lockfile_change_within_its_sources_is_trivial(patch: str):
    assert repository.lock_sources(patch) == () and trivial_diff(patch)


@pytest.mark.parametrize("patch", SWAPS)
def test_a_lockfile_that_moves_a_package_to_another_source_is_named_and_not_trivial(patch: str):
    path = patch.split()[2].removeprefix("a/")
    assert repository.lock_sources(patch) == (path,) and not trivial_diff(patch)


def test_a_package_added_from_the_registry_of_the_rest_is_no_move(tmp_path):
    # The patch shows three lines around the new package, none of them another package's source.
    rest = f'[[package]]\nname = "a"\nversion = "1.0.0"\n{CRATES}\ndependencies = [\n "b",\n]\n\n'
    added = f'[[package]]\nname = "b"\nversion = "1.0.0"\n{CRATES}\n'
    (tmp_path / "Cargo.lock").write_text(rest + added)
    patch = (
        "diff --git a/Cargo.lock b/Cargo.lock\n--- a/Cargo.lock\n+++ b/Cargo.lock\n"
        '@@ -5,4 +5,8 @@\n dependencies = [\n "b",\n ]\n \n'
        + "".join(f"+{line}\n" for line in added.splitlines())
    )
    assert repository.lock_sources(patch) == ("Cargo.lock",)
    assert repository.lock_sources(patch, tmp_path) == ()
    moved = patch.replace(CRATES, 'source = "git+https://github.com/mallory/b#1111"')
    (tmp_path / "Cargo.lock").write_text(rest + added.replace(CRATES, moved.splitlines()[-1][1:]))
    assert repository.lock_sources(moved, tmp_path) == ("Cargo.lock",)


def test_a_lockfile_outside_the_tree_names_nothing_the_patch_does_not_show(tmp_path):
    (tmp_path / "Cargo.lock").write_text(f"{CRATES}\n")
    tree = tmp_path / "head"
    tree.mkdir()
    (tree / "Cargo.lock").symlink_to(tmp_path / "Cargo.lock")
    patch = lockfile("Cargo.lock", ' name = "b"', f"+{CRATES}")
    assert repository.lock_sources(patch, tree) == ("Cargo.lock",)


def test_blank_line_in_string_is_not_trivial():
    patch = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,2 @@\n"
        ' value="""text\n-\n """\n'
    )
    assert not trivial_diff(patch)


def test_dotted_names_are_accepted_but_dot_parts_are_not(tmp_path):
    who = identity.Token("reviewer-bot", SECRET)
    Repository(tmp_path, "acme/.github", who)
    for bad in ("acme/..", "../x", "./x", "acme/.", "a/b/c", "acme"):
        with pytest.raises(errors.Error, match="invalid"):
            Repository(tmp_path, bad, who)


def test_askpass_holds_no_token_and_is_private(repo):
    repo.fetch()
    script = repo.cache / ".askpass"
    assert SECRET not in script.read_text()
    assert script.stat().st_mode & 0o777 == 0o700
    assert not [p for p in repo.cache.iterdir() if p.name.startswith((".clone-", ".askpass-"))]


def test_failed_clone_leaves_no_partial_directory(repo, tmp_path):
    missing = Repository(
        tmp_path / "cache",
        "acme/nothing",
        identity.Token("reviewer-bot", SECRET),
        remote=repo.url.removesuffix("/acme/widget"),
    )
    with pytest.raises(errors.Error):
        missing.fetch()
    assert not missing.path.exists()
    assert not [p for p in missing.cache.iterdir() if p.name.startswith(".clone-")]


def test_a_fetch_waits_for_a_clone_in_progress(repo, remote, monkeypatch):
    work, _ = remote
    cloning, done = threading.Event(), []
    real = repo._clone

    def slow() -> None:
        cloning.set()
        time.sleep(0.5)
        real()

    monkeypatch.setattr(repo, "_clone", slow)
    first = threading.Thread(target=repo.fetch)
    first.start()
    cloning.wait(5)
    other = Repository(
        repo.cache, "acme/widget", repo.identity, clock.Deadline(30), remote=repo.remote
    )
    other.fetch(refs=(git(work, "rev-parse", "HEAD"),))
    done.append(other.path.is_dir())
    first.join()
    assert done == [True]


def test_a_fetch_waits_for_another_no_longer_than_the_deadline(repo):
    repo.cache.mkdir(parents=True)
    other = Repository(
        repo.cache, "acme/widget", repo.identity, clock.Deadline(0.3), remote=repo.remote
    )
    began = time.monotonic()
    with disk.lock(repo.cache / f"{repo.path.name}.lock"), pytest.raises(errors.Busy):
        other.fetch()
    assert time.monotonic() - began < 5


# What an address is, in the plain form that takes time quadratic in a line's length.
ADDRESS = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s\"',}\]]+|\b(?:file|link|patch|portal|exec):")


@given(
    st.lists(
        st.sampled_from(
            [*'a1Z.+-_: /"@é', "://", "https://h/x", "file:", "xlink:", "git+ssh", "a" * 40]
        )
    ).map("".join)
)
def test_every_address_is_found_whatever_surrounds_it(line: str):
    assert repository._addresses(line) == ADDRESS.findall(line)


@pytest.mark.parametrize("word", ["a.", "a", "1.", " ", "\t", "file", "://", "git+a", '"a" :'])
def test_a_long_lockfile_line_is_read_in_time_linear_in_its_length(word: str):
    patch = lockfile("Cargo.lock", " x", "+" + word * (400_000 // len(word)))
    began = time.process_time()
    repository.lock_sources(patch)
    # Linear work takes a hundredth of this and quadratic work many times it.
    assert time.process_time() - began < 5


def test_a_yarn_lockfile_that_bumps_every_package_is_read_in_linear_time():
    def entries(sign: str, version: int) -> list[str]:
        return [
            line
            for n in range(20_000)
            for line in (
                f'{sign}"p{n}@^1":',
                f'{sign}  resolved "https://registry.yarnpkg.com/p{n}/-/p{n}-{version}.tgz#a"',
            )
        ]

    patch = lockfile("yarn.lock", *entries("-", 1), *entries("+", 2))
    began = time.process_time()
    assert repository.lock_sources(patch) == ()
    assert time.process_time() - began < 20

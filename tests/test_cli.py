import argparse
import dataclasses
import json
import re
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

import oakagent
import stages
import world
from oakagent import cli, ledger
from oakagent.basis import audit, disk, errors, events, store
from oakagent.checks import replay
from oakagent.config import Ack, Config, Mode, load
from oakagent.feedback import acceptance
from oakagent.fix import trigger
from oakagent.research import drops, labeler, merged, outcomes
from oakagent.review import guard
from oakagent.review.pipeline import Outcome
from oakagent.runtimes import daemon, tick, upkeep
from oakagent.snapshot import Snapshot


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    where = tmp_path / "oakhome"
    where.mkdir()
    disk.write(where / "config.json", stages.MINIMAL)
    monkeypatch.delenv(cli.DRY_ENV, raising=False)
    return where


def serving(monkeypatch: pytest.MonkeyPatch, w: world.World, mode: Mode = Mode.LIVE) -> list[Any]:
    """Points the command line at a world's services instead of the home's real ones, and
    returns the list each built context's settings are appended to."""
    seen: list[Any] = []

    def build(home: Path, settings: Config, **_: Any) -> Any:
        seen.append(settings)
        return dataclasses.replace(w.ctx, mode=mode)

    monkeypatch.setattr(daemon, "build", build)
    monkeypatch.setattr(daemon, "preflight", lambda settings: None)
    monkeypatch.setattr(upkeep, "prepare", lambda home, settings, **options: None)
    return seen


def test_unknown_command_exit_code(home: Path) -> None:
    assert cli.main(["--home", str(home), "unheard-of"]) == 2


def test_help_exits_cleanly(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--help"]) == 0
    assert "run-one" in capsys.readouterr().out


def test_version_names_the_release(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out == f"oakagent {oakagent.__version__}\n"


def test_init_lays_out_the_home(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "fresh"
    monkeypatch.delenv("OAKAGENT_GITHUB_TOKEN", raising=False)
    monkeypatch.setattr("getpass.getpass", lambda text: "")
    typed = {"GitHub owner": "acme", "Bot login": "reviewer-bot", "Model id": "test/model-a"}
    monkeypatch.setattr(
        "builtins.input", lambda text: next((v for k, v in typed.items() if k in text), "")
    )
    assert cli.main(["--home", str(target), "init"]) == 0
    assert (target / "cache/repos").is_dir() and not (target / "rules").exists()
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert str(target / "config.json") in capsys.readouterr().out
    assert (target / "config.json").exists()


def test_init_yes_asks_nothing_and_mode_goes_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OAKAGENT_GITHUB_TOKEN", raising=False)
    monkeypatch.setattr("builtins.input", lambda text: pytest.fail(f"asked {text}"))
    monkeypatch.setattr("getpass.getpass", lambda text: pytest.fail(f"asked {text}"))
    argv = ["--home", str(tmp_path), "init", "--yes", "--owner", "acme", "--login", "bot"]
    assert cli.main(argv) == 0
    assert load(tmp_path / "config.json").mode is Mode.DRY
    assert cli.main(["--home", str(tmp_path), "mode", "live"]) == 1
    assert cli.main(["--home", str(tmp_path), "config", "set", "sandbox.capsem_image", "oak"]) == 0
    assert cli.main(["--home", str(tmp_path), "mode", "live"]) == 0
    assert load(tmp_path / "config.json").mode is Mode.LIVE


@pytest.mark.parametrize("command", [["mode", "live"], ["run-one", "acme/widget", "1"]])
def test_a_command_before_init_says_to_run_init(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    assert cli.main(["--home", str(tmp_path), *command]) == 1
    err = capsys.readouterr().err
    assert f"no config at {tmp_path / 'config.json'}; run oakagent init first" in err


def test_the_home_comes_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(upkeep.HOME_ENV, str(tmp_path / "elsewhere"))
    assert upkeep.default_home() == tmp_path / "elsewhere"
    monkeypatch.delenv(upkeep.HOME_ENV)
    assert upkeep.default_home() == Path("~/.local/share/oakagent").expanduser()


@pytest.mark.parametrize("how", ["flag", "env"])
def test_dry_forces_dry_mode(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    disk.write(home / "config.json", stages.LIVE)
    seen = serving(monkeypatch, world.build(tmp_path, monkeypatch))
    argv = ["--home", str(home), "run-one", "acme/widget", "1"]
    if how == "flag":
        argv.insert(2, "--dry")
    else:
        monkeypatch.setenv(cli.DRY_ENV, "1")
    assert cli.main(argv) == 0
    assert seen[0].mode is Mode.DRY


def test_run_one_reviews_and_publishes(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world.build(tmp_path, monkeypatch)
    serving(monkeypatch, w)
    assert cli.main(["--home", str(home), "run-one", "acme/widget", "1"]) == 0
    assert len(w.github.sent) == 1


@pytest.mark.parametrize("command", [["run-one", "acme/widget", "1"], ["tick"]])
def test_a_missing_opencode_or_key_stops_before_any_fetch(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    monkeypatch.setattr(daemon, "build", lambda *a, **k: pytest.fail("fetched"))
    monkeypatch.setattr(upkeep, "prepare", lambda *a, **k: pytest.fail("prepared"))
    monkeypatch.setattr("shutil.which", lambda name, *a, **k: None)
    assert cli.main(["--home", str(home), *command]) == 1
    assert "error: OpenCode not found as 'opencode'" in capsys.readouterr().err
    provider = {"id": "p", "npm": "x", "base_url": "https://m.test", "api_key_env": "OAK_TEST_KEY"}
    disk.write(home / "config.json", {**stages.MINIMAL, "agents": {"provider": provider}})
    monkeypatch.setattr("shutil.which", lambda name, *a, **k: "/bin/sh")
    monkeypatch.delenv("OAK_TEST_KEY", raising=False)
    assert cli.main(["--home", str(home), *command]) == 1
    assert "error: the provider key is missing: set OAK_TEST_KEY" in capsys.readouterr().err


def test_a_dry_run_one_names_the_run_and_how_to_post_it(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = world.build(tmp_path, monkeypatch, mode=Mode.DRY)
    serving(monkeypatch, w, Mode.DRY)
    assert cli.main(["--home", str(home), "--dry", "run-one", "acme/widget", "1"]) == 0
    run = w.latest()
    count = len(w.final()["post"])
    err = capsys.readouterr().err
    assert f"review: would post {count} comment{'' if count == 1 else 's'}; none posted" in err
    assert f"run: {run} (the comments are in final.json)" in err
    assert f"to post them: oakagent --home {home} approve {run}" in err
    assert "oakagent mode live" in err
    assert not w.github.sent


def test_run_one_names_why_it_skipped(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = world.build(tmp_path, monkeypatch)
    serving(monkeypatch, w)
    original = w.github.get

    def untrusted(path: str) -> Any:
        value = original(path)
        if isinstance(value, dict) and "author_association" in value:
            value = {**value, "author_association": "CONTRIBUTOR"}
        return value

    monkeypatch.setattr(w.github, "get", untrusted)
    assert cli.main(["--home", str(home), "run-one", "acme/widget", "1"]) == 0
    expected = "review: skipped (untrusted author; run-one --force reviews it anyway)"
    assert expected in capsys.readouterr().err
    assert not w.github.sent


def test_approve_posts_a_dry_result(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world.build(tmp_path, monkeypatch, mode=Mode.DRY)
    assert w.pipeline.review("acme/widget", 1) is Outcome.PENDING
    serving(monkeypatch, w)
    assert cli.main(["--home", str(home), "approve", str(w.latest())]) == 0
    assert len(w.github.sent) == 1


def test_approve_in_dry_mode_names_the_mode(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = world.build(tmp_path, monkeypatch, mode=Mode.DRY)
    assert w.pipeline.review("acme/widget", 1) is Outcome.PENDING
    serving(monkeypatch, w, Mode.DRY)
    assert cli.main(["--home", str(home), "approve", str(w.latest())]) == 0
    assert 'mode is dry: set "mode": "live" in config.json to post' in capsys.readouterr().err
    assert not w.github.sent


def test_approving_a_run_from_an_older_recipe_fails_loudly(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = world.build(tmp_path, monkeypatch, mode=Mode.DRY)
    w.pipeline.review("acme/widget", 1)
    run = w.latest()
    manifest = disk.read(run / "manifest.json")
    disk.write(run / "manifest.json", manifest | {"recipe": "older"})
    serving(monkeypatch, w)
    assert cli.main(["--home", str(home), "approve", str(run)]) == 1
    assert "older recipe" in capsys.readouterr().err
    assert not w.github.sent


def test_approve_accepts_only_a_run_of_this_home(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    serving(monkeypatch, world.build(tmp_path, monkeypatch, mode=Mode.DRY))
    assert cli.main(["--home", str(home), "approve", str(tmp_path)]) == 1
    assert "only a pipeline run directory" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command", [["run-one", "acme/widget", "1"], ["approve", "acme-widget-pr1/run"], ["tick"]]
)
def test_a_held_tick_lock_is_busy_before_any_upkeep(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    w = world.build(tmp_path, monkeypatch)
    serving(monkeypatch, w)
    monkeypatch.setattr(upkeep, "prepare", lambda *a, **k: pytest.fail("cleaned live runs"))
    with w.ctx.store.lock("tick"):
        assert cli.main(["--home", str(home), *command]) == 0
    assert "lock held" in capsys.readouterr().err
    assert not w.github.sent


def test_research_beside_a_tick_leaves_the_upkeep_to_it(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world.build(tmp_path, monkeypatch)
    serving(monkeypatch, w)
    monkeypatch.setattr(upkeep, "prepare", lambda *a, **k: pytest.fail("cleaned live runs"))
    monkeypatch.setattr(outcomes, "backfill", lambda pipeline, **k: {})
    with w.ctx.store.lock("tick"):
        assert cli.main(["--home", str(home), "research", "read-outcomes"]) == 0


def test_fixes_run_beside_a_tick_and_leave_the_upkeep_to_it(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world.build(tmp_path, monkeypatch)
    serving(monkeypatch, w)
    monkeypatch.setattr(upkeep, "prepare", lambda *a, **k: pytest.fail("cleaned live runs"))
    made: list[int] = []
    monkeypatch.setattr(trigger, "pending", lambda pipeline: made.append(0) or [])
    with w.ctx.store.lock("tick"):
        assert cli.main(["--home", str(home), "fix"]) == 0
    assert made == [0] and not w.github.sent


def test_a_replay_runs_dry_beside_a_tick_and_leaves_the_upkeep_to_it(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    disk.write(home / "config.json", stages.LIVE)
    w = world.build(tmp_path, monkeypatch)
    seen = serving(monkeypatch, w)
    monkeypatch.setattr(upkeep, "prepare", lambda *a, **k: pytest.fail("cleaned live runs"))
    asked: list[tuple[int, bool]] = []
    head = {"key": "acme/widget#1", "head": "a" * 40, "old": ["r"], "new": {}, "ack": True}

    def replayed(ctx: Any, limit: int, *, models: bool) -> list[dict[str, Any]]:
        asked.append((limit, models))
        return [head]

    monkeypatch.setattr(replay, "replay", replayed)
    with w.ctx.store.lock("tick"):
        argv = ["--home", str(home), "replay-holds", "--limit", "3", "--no-models", "--json"]
        assert cli.main(argv) == 0
    assert asked == [(3, False)] and seen[0].mode is Mode.DRY
    assert json.loads(capsys.readouterr().out)["heads"] == [head]


def test_a_fix_reads_new_mentions_itself_so_an_issue_request_waits_for_no_tick(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world.build(tmp_path, monkeypatch, {"mentions": {"run": "live"}})
    serving(monkeypatch, w)
    order: list[str] = []
    monkeypatch.setattr(tick.mentions, "collect", lambda pipeline: order.append("mentions") or {})
    monkeypatch.setattr(trigger, "pending", lambda pipeline: order.append("fix") or [])
    with w.ctx.store.lock("tick"):
        assert cli.main(["--home", str(home), "fix"]) == 0
    assert order == ["mentions", "fix"]


def test_the_offline_commands_read_recorded_state(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    held = store.Disk(home / "state")
    run = home / "runs/acme-widget-pr1" / ("e" * 32)
    disk.write(
        run / "manifest.json",
        {"run_id": run.name, "snapshot": {"repo": "acme/widget", "number": 1}, "recipe": "r"},
    )
    disk.write(run / "final.json", {"post": [], "suppressed": []})
    assert cli.main(["--home", str(home), "research", "eval-capture", str(run)]) == 0
    assert (held.root / f"eval/cases/{run.name}.json").exists()
    assert cli.main(["--home", str(home), "research", "eval"]) == 0
    capsys.readouterr()
    assert cli.main(["--home", str(home), "mentions-read"]) == 0
    assert capsys.readouterr().out == "marked read: 0\n"
    assert cli.main(["--home", str(home), "research", "annotate-template"]) == 0
    assert isinstance(json.loads(capsys.readouterr().out), dict)


def test_annotations_are_recorded_from_a_file(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    labels = tmp_path / "labels.json"
    disk.write(labels, {"entries": {}})
    assert cli.main(["--home", str(home), "research", "annotate", str(labels)]) == 0
    assert capsys.readouterr().out == "Annotations recorded: 0\n"


def test_the_acceptance_report_after_annotating_leaves_out_development_prs(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk.write(
        home / "config.json", {**stages.MINIMAL, "metrics": {"exclude_prs": ["acme/widget#2"]}}
    )
    excluded: list[Any] = []
    monkeypatch.setattr(
        acceptance, "acceptance_report", lambda held, exclude: excluded.append(exclude)
    )
    labels = tmp_path / "labels.json"
    disk.write(labels, {"entries": {}})
    assert cli.main(["--home", str(home), "research", "annotate", str(labels)]) == 0
    assert excluded == [("acme/widget#2",)]


def test_each_json_contract_names_its_shape(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for command, kept in (
        ("status", "healthy"),
        ("fixes", "fixes"),
        ("mentions", "mentions"),
        ("audit", "intact"),
        ("events", "next"),
        ("logs", "files"),
        ("reviews", "queue"),
        ("comments", "comments"),
        ("config", "config"),
        ("quality", "funnel"),
    ):
        cli.main(["--home", str(home), command, "--json"])
        printed = json.loads(capsys.readouterr().out)
        assert printed["schema_version"] == 1 and kept in printed, command


def test_audit_log_carries_the_text_a_reader_checks(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def shown() -> dict[str, Any]:
        cli.main(["--home", str(home), "audit", "--json", "--log"])
        return json.loads(capsys.readouterr().out)

    assert shown()["log"] == ""
    log = home / "state" / daemon.AUDIT
    log.parent.mkdir(parents=True, exist_ok=True)
    audit.append(log, audit.write("POST", "/comments/1", {"body": "é"}, "sent"))
    printed = shown()
    assert printed["log"] == log.read_text(encoding="utf-8") and printed["records"] == 1
    assert printed["state"] == "intact" and printed["pending"] == 0


def test_audit_of_a_log_rotated_without_its_predecessor_needs_a_pin(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = home / "state" / daemon.AUDIT
    log.parent.mkdir(parents=True, exist_ok=True)
    link = audit.sealed({"at": "2026-01-01T00:00:00+00:00", "rotated": 4}, "e" * 64)
    log.write_text(audit.canonical(link) + "\n")
    assert cli.main(["--home", str(home), "audit"]) == 1
    assert "not verified" in capsys.readouterr().out
    assert cli.main(["--home", str(home), "audit", "--pin", f"4:{'e' * 64}"]) == 0
    assert cli.main(["--home", str(home), "audit", "--pin", "4:nothex"]) != 0


def test_audit_of_a_log_cut_below_its_pin_fails(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = home / "state" / daemon.AUDIT
    log.parent.mkdir(parents=True, exist_ok=True)
    head = audit.append(log, audit.write("POST", "/c/0", {}, "sent"))["hash"]
    assert cli.main(["--home", str(home), "audit", "--pin", f"1:{head}"]) == 0
    assert cli.main(["--home", str(home), "audit", "--pin", f"2:{head}"]) == 1
    assert "broken at line 2" in capsys.readouterr().out


def test_events_page_from_a_cursor(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for outcome in ("ok", "failed", "ok"):
        events.emit(home / "state", "tick-ended", outcome=outcome, counts=None)
    assert cli.main(["--home", str(home), "events", "--json", "--since", "1", "--limit", "1"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert [e["outcome"] for e in printed["events"]] == ["failed"] and printed["next"] == 2
    assert cli.main(["--home", str(home), "events", "--limit", "1"]) == 0
    last, cursor = capsys.readouterr().out.splitlines()
    assert last.endswith("tick-ended outcome=ok counts=None") and cursor == "next: 3"
    assert cli.main(["--home", str(home), "events", "--limit", "0"]) == 2


def test_logs_print_the_end_of_each_log_in_the_home(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (home / "tick.log").write_text("".join(f"line {n}\n" for n in range(500)))
    (home / "fix.log").write_bytes(b"started\n\x1b[31mred\xff\nhalf")
    (home / "notes.txt").write_text("not a log\n")
    assert cli.main(["--home", str(home), "logs", "--json", "--tail", "2"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["files"] == [
        {"name": "fix.log", "lines": [" [31mred\ufffd", "half"]},
        {"name": "tick.log", "lines": ["line 498", "line 499"]},
    ]


def test_config_shows_the_defaults_and_the_forced_mode(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--home", str(home), "--dry", "config", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)["config"]
    assert shown["mode"] == "dry"
    assert shown["ack"]["quiet_hours"] == Ack().quiet_hours
    assert cli.main(["--home", str(home), "config"]) == 0
    assert f"ack.quiet_hours = {Ack().quiet_hours}" in capsys.readouterr().out.splitlines()


def test_config_set_writes_one_key_and_keeps_a_backup(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = home / "config.json"
    path.chmod(0o640)
    before = path.read_text()
    given = ["--home", str(home), "config", "set"]
    assert cli.main([*given, "tick.max_prs", "9", "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    backup = printed.pop("backup")
    assert printed == {
        "schema_version": 1,
        "key": "tick.max_prs",
        "old": 5,
        "new": 9,
        "recipe_changes": False,
    }
    assert backup.startswith("config.json.bak-") and (home / backup).read_text() == before
    assert load(path).tick.max_prs == 9
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert cli.main([*given, "signature.footer", "by the bot"]) == 0
    assert "signature.footer: 'oakagent · automated' -> 'by the bot'" in capsys.readouterr().out
    assert load(path).signature.footer == "by the bot"


@pytest.mark.parametrize(
    ("key", "value", "error"),
    [
        ("review.max_commits_per_pr", "9", "changes the review recipe"),
        ("tick.max_prs", "many", "expected an integer"),
        ("tick.nope", "1", "unknown key: tick.nope"),
        ("identity.login.deep", "1", "identity.login is not an object"),
        ("tick..max_prs", "1", "not a key"),
    ],
)
def test_config_set_refuses_what_would_not_load_or_reviews_again(
    home: Path, capsys: pytest.CaptureFixture[str], key: str, value: str, error: str
) -> None:
    once_reviewed(home)
    before = (home / "config.json").read_text()
    assert cli.main(["--home", str(home), "config", "set", key, value, "--json"]) == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["schema_version"] == 1 and error in printed["error"]
    assert printed.get("code") == ("recipe" if "recipe" in error else None)
    assert (home / "config.json").read_text() == before
    assert not list(home.glob("config.json.bak-*"))


def once_reviewed(home: Path) -> None:
    """Gives the home a ledger with one review, after which a recipe change reviews again."""
    (home / "state").mkdir(exist_ok=True)
    (home / "state" / "state.json").write_text('{"reviewed": {"acme/widget#1": {}}}')


def test_config_set_writes_a_recipe_change_only_when_told(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    once_reviewed(home)
    given = ["--home", str(home), "config", "set", "review.max_commits_per_pr", "9"]
    assert cli.main(given) == 1
    assert "--recipe-ok" in capsys.readouterr().err
    assert cli.main([*given, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "recipe"
    assert cli.main([*given, "--recipe-ok", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["recipe_changes"] is True
    assert load(home / "config.json").review.max_commits_per_pr == 9


def test_config_set_writes_a_recipe_change_before_the_first_review(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    given = ["--home", str(home), "config", "set", "review.max_commits_per_pr", "9", "--json"]
    assert cli.main(given) == 0
    assert json.loads(capsys.readouterr().out)["recipe_changes"] is True
    assert load(home / "config.json").review.max_commits_per_pr == 9


def test_identity_accept_takes_a_held_head_as_seen_and_reviews_it_again(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = ledger.Ledger(store.Disk(home / "state"))
    run = home / "runs/acme-widget-pr1" / ("e" * 32)
    disk.write(run / "commits.json", [{"sha": "c" * 40}])
    said = "commit ccccccc by carol is not signed, though every earlier one was"
    guard.record(run, guard.Guard(identity=(said,)))
    snapshot = Snapshot("acme/widget", 1, "c" * 40, "b" * 40, "main")
    record.finish(snapshot, "r", run, ledger.Status.CLEAN, mode=Mode.LIVE)
    given = ["--home", str(home), "identity", "accept", "acme/widget", "1"]
    assert cli.main([*given, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "pr": "acme/widget#1",
        "head": "c" * 40,
        "accepted": [said],
    }
    entry = record.entry(snapshot.key)
    assert set(entry["identities"]["commits"]) == {"c" * 40}
    assert not record.reviewed(snapshot, "r") and entry["status"] == "outdated"
    assert cli.main([*given, "--json"]) == 1
    assert "acme/widget#1 has no identity hold" in json.loads(capsys.readouterr().out)["error"]
    assert cli.main([*given[:-1], "2"]) == 1
    assert "acme/widget#2 has no identity hold" in capsys.readouterr().err


def test_entry_accept_releases_a_hold_on_what_runs_only_when_watched(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = ledger.Ledger(store.Disk(home / "state"))
    run = home / "runs/acme-widget-pr1" / ("e" * 32)
    watched = {guard.ENTRY: guard.ENTRY_POLICY}
    guard.record(run, guard.Guard(entry_points=("build.rs",), moved=watched))
    disk.write(run / "entry.json", {"decision": "watched"})
    snapshot = Snapshot("acme/widget", 1, "c" * 40, "b" * 40, "main")
    record.finish(snapshot, "r", run, ledger.Status.CLEAN, mode=Mode.LIVE)
    assert guard.load(run).holds() == [guard.ENTRY_POLICY]
    given = ["--home", str(home), "entry", "accept", "acme/widget", "1", "--json"]
    assert cli.main(given) == 0
    found = json.loads(capsys.readouterr().out)
    assert (found["pr"], found["accepted"]) == ("acme/widget#1", ["build.rs"])
    # The hold is gone, the review stands, and the proof keeps the acceptance.
    assert guard.load(run).holds() == []
    assert record.reviewed(snapshot, "r")
    assert disk.read(run / "entry.json")["decision"] == "watched"
    assert "at" in disk.read(run / "entry.json")["accepted"]
    assert cli.main(given) == 1
    refused = json.loads(capsys.readouterr().out)["error"]
    assert "acme/widget#1 has no entry point or source hold" in refused


def test_open_discussion_prints_what_a_dry_run_would_post(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = world.build(tmp_path, monkeypatch, {"opening": {"run": "live", "repo": "acme/widget"}})
    serving(monkeypatch, w, Mode.DRY)
    body = tmp_path / "welcome.md"
    body.write_text("Ask about the code here.\n")
    given = ["--home", str(home), "open-discussion", "welcome", "--title", "Welcome", "--body"]
    assert cli.main([*given, str(body)]) == 0
    printed = capsys.readouterr().out
    assert printed.startswith("recorded (dry)\n\nWelcome\n\nAsk about the code here.\n\n")
    assert "<!-- oakagent:opening " in printed
    assert not w.github.sent
    recorded = disk.read(w.ctx.store.root / "openings.json")["welcome"]
    assert recorded["verdict"] == "recorded"
    body.write_text("Thanks, @alice.\n")
    assert cli.main([*given, str(body)]) == 1
    assert "mentions someone" in capsys.readouterr().err
    assert cli.main([*given, str(body), "--mentions"]) == 0
    assert "Thanks, @alice." in capsys.readouterr().out
    assert cli.main([*given, str(tmp_path / "none.md")]) == 1
    assert "cannot read" in capsys.readouterr().err
    assert not w.github.sent


def commands(parser: argparse.ArgumentParser) -> argparse._SubParsersAction:
    return next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))


def test_every_command_says_what_it_does() -> None:
    top = commands(cli.parser())
    for group in (top, commands(top.choices["research"])):
        helped = {c.dest: c.help for c in group._choices_actions}
        assert set(helped) == set(group.choices)
        assert all(helped.values()), [name for name, text in helped.items() if not text]


def leaves(parser: argparse.ArgumentParser, before: tuple[str, ...] = ()) -> list[str]:
    """Returns every command a person types, as `research fix-detect` or `service install`."""
    found = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                found += leaves(sub, (*before, name)) or [" ".join((*before, name))]
    return found


def test_every_command_is_documented() -> None:
    root = Path(__file__).resolve().parent.parent
    text = " ".join(p.read_text() for p in (root / "README.md", *(root / "docs").rglob("*.md")))
    missing = [
        name
        for name in leaves(cli.parser())
        if not re.search(rf"(oakagent |`){re.escape(name)}(?![\w-])", text)
    ]
    assert not missing, missing


def test_research_commands_wait_under_their_group() -> None:
    top = commands(cli.parser()).choices
    assert set(top) == {
        *("init", "mode", "run-one", "approve", "daemon", "tick", "review-pr", "status"),
        *(
            "sweep",
            "feedback",
            "mentions",
            "mentions-read",
            "adopt-recipe",
            "team-export",
            "doc-comments",
            "open-discussion",
        ),
        *("research", "service", "fix", "fixes", "audit", "events", "logs", "reviews", "pr"),
        *("runs", "run", "attempt", "connect", "identity", "replay-holds"),
        "flows",
        "history",
        "operation",
        "rejudge",
        *("config", "comments", "quality", "secret", "check", "repos", "people", "models"),
        "compare",
        "entry",
        "vm",
    }
    assert set(commands(top["research"]).choices) == {
        *("eval", "eval-capture", "eval-replay", "annotate-template", "annotate"),
        *("judge-rates", "chat-eval", "bench-export", "as-of", "aa", "canary"),
        *("read-outcomes", "read-drops", "fix-dry", "fix-calibrate", "fix-detect"),
        *("merge-labels", "label-check"),
    }


def test_a_bug_is_not_reported_as_an_operational_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(args: Any) -> int:
        raise KeyError("head")

    monkeypatch.setattr(cli, "_dispatch", broken)
    with pytest.raises(KeyError):
        cli.main(["--home", str(tmp_path), "research", "eval"])


def test_a_missing_config_is_an_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--home", str(tmp_path / "none"), "research", "eval"]) == 1
    assert "run oakagent init first" in capsys.readouterr().err


@pytest.mark.parametrize(("next_tick", "execs"), [(tick.Next.NOW, 1), (tick.Next.SCHEDULE, 0)])
def test_the_next_tick_replaces_the_process_that_asked_for_it(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    next_tick: tick.Next,
    execs: int,
) -> None:
    serving(monkeypatch, world.build(tmp_path, monkeypatch))
    monkeypatch.setattr(tick, "tick", lambda ctx: tick.TickReport(3, 1, next_tick))
    replaced: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(cli.os, "execv", lambda path, argv: replaced.append((path, argv)))
    argv = ["--home", str(home), "tick"]
    assert cli.main(argv) == (cli.AGAIN if execs else 0)
    assert replaced == [(sys.executable, [sys.executable, "-m", "oakagent", *argv])][:execs]


def test_a_stop_asked_for_ends_a_tick_that_would_start_the_next(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    serving(monkeypatch, world.build(tmp_path, monkeypatch))
    monkeypatch.setattr(tick, "tick", lambda ctx: tick.TickReport(3, 1, tick.Next.NOW))
    replaced: list[Any] = []
    monkeypatch.setattr(cli.os, "execv", lambda path, argv: replaced.append(argv))
    (home / "state").mkdir(exist_ok=True)
    (home / "state" / cli.STOP_AFTER_TICK).touch()
    assert cli.main(["--home", str(home), "tick"]) == 0
    assert replaced == []


@pytest.mark.parametrize(
    ("command", "error", "code"),
    [
        ("tick", tick.OutOfTime("run deadline exceeded", again=True), None),
        ("tick", tick.OutOfTime("run deadline exceeded", again=False), 1),
        ("tick", errors.Expired("run deadline exceeded"), 1),
        ("research", tick.OutOfTime("run deadline exceeded", again=True), 1),
    ],
)
def test_a_tick_out_of_time_starts_the_next_one_only_after_progress(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    error: Exception,
    code: int | None,
) -> None:
    def expired(args: Any) -> int:
        raise error

    monkeypatch.setattr(cli, "_dispatch", expired)
    replaced: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(cli.os, "execv", lambda path, argv: replaced.append((path, argv)))
    argv = ["--home", str(home), command] + (["eval"] if command == "research" else [])
    assert cli.main(argv) == (cli.AGAIN if code is None else code)
    assert len(replaced) == (code is None)


def test_the_daemon_ticks_on_the_configured_interval(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[Path, float, Mode | None]] = []

    def loop(where: Path, interval: float, *, mode: Mode | None = None) -> None:
        seen.append((where, interval, mode))
        raise SystemExit(0)

    monkeypatch.setattr(daemon, "loop", loop)
    monkeypatch.setattr(daemon, "preflight", lambda settings: None)
    with pytest.raises(SystemExit):
        cli.main(["--home", str(home), "--dry", "daemon"])
    with pytest.raises(SystemExit):
        cli.main(["--home", str(home), "daemon", "--interval", "60"])
    with pytest.raises(SystemExit):
        cli.main(["--home", str(home), "daemon", "--interval", "0"])
    assert [interval for _, interval, _ in seen] == [900, 60, 0]
    assert seen[0] == (home.resolve(), 900, Mode.DRY) and seen[1][2] is None


def test_feedback_reads_the_queue_and_stops_before_any_review(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world.build(tmp_path, monkeypatch)
    serving(monkeypatch, w)
    read: list[int] = []
    monkeypatch.setattr(tick, "record_queue", lambda pipeline: [])
    monkeypatch.setattr(tick, "feedback", lambda pipeline, queue: read.append(len(queue)))
    assert cli.main(["--home", str(home), "feedback"]) == 0
    assert read == [0] and not w.github.sent


@pytest.mark.parametrize("dry", [False, True])
def test_read_outcomes_backfills_beside_a_tick(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry: bool
) -> None:
    disk.write(home / "config.json", stages.LIVE)
    w = world.build(tmp_path, monkeypatch)
    seen = serving(monkeypatch, w)
    read: list[tuple[str | None, int | None]] = []

    def backfill(pipeline: Any, since: str | None, limit: int | None) -> dict[str, str]:
        # A tick may run meanwhile; the harvest and the reader take the feedback lock themselves.
        with pipeline.ctx.store.lock("tick"):
            read.append((since, limit))
        return {"acme/widget#1:c1": "resolved"}

    monkeypatch.setattr(outcomes, "backfill", backfill)
    dried = ["--dry"] if dry else []
    argv = [
        "--home",
        str(home),
        *dried,
        "research",
        "read-outcomes",
        "--limit",
        "3",
        "--since",
        "2026-09-01",
    ]
    assert cli.main(argv) == 0
    assert cli.main(["--home", str(home), "research", "read-outcomes"]) == 0
    assert read == [("2026-09-01", 3), (None, None)]
    assert [s.mode for s in seen] == [Mode.DRY if dry else Mode.LIVE, Mode.LIVE]
    assert not w.github.sent


@pytest.mark.parametrize("dry", [False, True])
def test_read_drops_reads_a_bounded_sample_and_posts_nothing(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry: bool
) -> None:
    disk.write(home / "config.json", stages.LIVE)
    w = world.build(tmp_path, monkeypatch)
    serving(monkeypatch, w)
    asked: list[tuple[Path, int, int]] = []

    def read(ctx: Any, runs: Path, per_judge: int, seed: int) -> dict[str, Any]:
        asked.append((runs, per_judge, seed))
        return {"curator": {"read": 1}}

    monkeypatch.setattr(drops, "read", read)
    dried = ["--dry"] if dry else []
    argv = [
        "--home",
        str(home),
        *dried,
        "research",
        "read-drops",
        "--per-judge",
        "5",
        "--seed",
        "9",
    ]
    assert cli.main(argv) == 0
    assert cli.main(["--home", str(home), "research", "read-drops"]) == 0
    assert asked == [(home / "runs", 5, 9), (home / "runs", 30, 0)]
    assert not w.github.sent


def test_merge_labels_writes_the_labels_and_posts_nothing(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    disk.write(home / "config.json", stages.LIVE)
    w = world.build(tmp_path, monkeypatch)
    serving(monkeypatch, w)
    with w.ctx.store.document("eval/auto-labels").mutate({}) as kept:
        kept["acme/widget#1:c1"] = {"comment_id": 1}
    given: list[Any] = []

    def report(labels: Any, landed: Any) -> dict[str, Any]:
        given.append(labels)
        return {"counts": {"confirmed": 1, "rejected": 0, "undecided": 0}, "labels": {"k": {}}}

    monkeypatch.setattr(merged, "report", report)
    assert cli.main(["--home", str(home), "research", "merge-labels"]) == 0
    assert given == [{"acme/widget#1:c1": {"comment_id": 1}}]
    assert w.ctx.store.document("eval/merge-labels").read({})["labels"] == {"k": {}}
    assert '"confirmed": 1' in capsys.readouterr().out
    assert not w.github.sent


def test_label_check_reads_cases_in_dry_mode_and_writes_its_readings(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk.write(home / "config.json", stages.LIVE)
    w = world.build(tmp_path, monkeypatch)
    serving(monkeypatch, w)
    with w.ctx.store.document("eval/auto-labels").mutate({}) as kept:
        kept["acme/widget#1:c1"] = {"comment_id": 1}
    given: list[Any] = []

    def run(ctx: Any, labels: Any, count: int, seed: int, out: Path) -> dict[str, Any]:
        given.append((labels, count, seed, out))
        return {"report": {"passes": False}, "results": []}

    monkeypatch.setattr(labeler, "run", run)
    out = tmp_path / "check.json"
    argv = ["--home", str(home), "research", "label-check", "--count", "4", "--out", str(out)]
    assert cli.main(argv) == 0
    assert given == [({"acme/widget#1:c1": {"comment_id": 1}}, 4, 0, out)]
    assert not w.github.sent


def test_a_research_command_without_research_says_to_reinstall(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "oakagent.research.commands", None)
    assert cli.main(["--home", str(home), "research", "eval"]) == 1
    assert "research is missing from this oakagent-bot install" in capsys.readouterr().err


def test_read_outcomes_says_what_bounds_it(capsys: pytest.CaptureFixture[str]) -> None:
    cli.main(["research", "read-outcomes", "--help"])
    shown = " ".join(capsys.readouterr().out.split())
    assert "1000" in shown and "readings, not the harvest" in shown


def test_review_pr_reviews_only_its_pull_request(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = world.build(tmp_path, monkeypatch)
    upkeep.layout(w.ctx.home)
    serving(monkeypatch, w)

    def whole_queue(pipeline: Any) -> Any:
        raise AssertionError("a scoped tick must not list the organization")

    monkeypatch.setattr(tick, "record_queue", whole_queue)
    assert cli.main(["--home", str(home), "review-pr", "acme/widget", "1"]) == 0
    assert len(w.github.sent) == 1
    assert "result=reviewed" in capsys.readouterr().out


def test_review_pr_reviews_at_once_whatever_the_settle_wait(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # One job per push: a head it held back would never be looked at again.
    w = world.build(tmp_path, monkeypatch, {"tick": {"settle_minutes": 30}})
    upkeep.layout(w.ctx.home)
    serving(monkeypatch, w)
    assert cli.main(["--home", str(home), "review-pr", "acme/widget", "1"]) == 0
    assert "result=reviewed" in capsys.readouterr().out


def test_review_pr_of_an_untrusted_author_is_idle(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = world.build(tmp_path, monkeypatch)
    serving(monkeypatch, w)
    original = w.github.get

    def untrusted(path: str) -> Any:
        value = original(path)
        if isinstance(value, dict) and "author_association" in value:
            value = {**value, "author_association": "CONTRIBUTOR"}
        return value

    monkeypatch.setattr(w.github, "get", untrusted)
    assert cli.main(["--home", str(home), "review-pr", "acme/widget", "1"]) == 0
    assert "result=idle" in capsys.readouterr().out
    assert not w.github.sent


@pytest.mark.parametrize(
    ("entry", "mode", "waiting", "word"),
    [
        ({"status": "published"}, Mode.LIVE, False, "reviewed"),
        ({"status": "clean"}, Mode.LIVE, False, "reviewed"),
        ({"status": "pending", "dry_run": True}, Mode.DRY, False, "reviewed"),
        ({"status": "pending"}, Mode.LIVE, False, "failed"),
        ({"status": "failed"}, Mode.LIVE, False, "failed"),
        ({"status": "clean"}, Mode.LIVE, True, "failed"),
        ({}, Mode.LIVE, False, "idle"),
        ({"status": "clean", "head": "old"}, Mode.LIVE, False, "idle"),
    ],
)
def test_the_result_word_reads_the_ledger_at_the_head(
    entry: dict[str, Any], mode: Mode, waiting: bool, word: str
) -> None:
    recorded = {"head_sha": entry.pop("head", "h1"), "recipe": "r", **entry} if entry else {}
    assert cli.result_word(recorded, "h1", "r", mode=mode, waiting=waiting) == word


def test_review_pr_skips_a_draft_when_drafts_are_skipped(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = world.build(tmp_path, monkeypatch, {"github": {"owner": "acme", "skip_drafts": True}})
    serving(monkeypatch, w)
    original = w.github.get

    def draft(path: str) -> Any:
        value = original(path)
        return {**value, "draft": True} if isinstance(value, dict) and "head" in value else value

    monkeypatch.setattr(w.github, "get", draft)
    assert cli.main(["--home", str(home), "review-pr", "acme/widget", "1"]) == 0
    assert "result=idle" in capsys.readouterr().out
    assert not w.github.sent


def test_a_scoped_tick_leaves_organization_work_to_a_full_tick(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world.build(tmp_path, monkeypatch, {"mentions": {"run": "live"}})
    upkeep.layout(w.ctx.home)
    serving(monkeypatch, w)

    def full_tick_only(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a scoped tick must leave this to a full tick")

    for module, name in (
        (tick.mentions, "collect"),
        (tick.replies, "read_replies"),
    ):
        monkeypatch.setattr(module, name, full_tick_only)
    assert cli.main(["--home", str(home), "review-pr", "acme/widget", "1"]) == 0
    assert len(w.github.sent) == 1


def test_home_and_dry_may_follow_the_command(tmp_path: Path) -> None:
    args = cli.parser().parse_args(["status", "--home", str(tmp_path), "--json"])
    assert args.home == tmp_path
    args = cli.parser().parse_args(["--home", "/elsewhere", "run-one", "a/b", "1", "--dry"])
    assert args.dry and args.home == Path("/elsewhere")
    assert cli.parser().parse_args(["status"]).home is None


def test_a_python_with_an_unsafe_tarfile_filter_is_refused(monkeypatch) -> None:
    assert cli.unsafe_host() is None
    monkeypatch.delattr(cli.tarfile, "LinkFallbackError")
    assert "3.12.11" in (cli.unsafe_host() or "")
    assert cli.main(["--help"]) == 1


def test_another_system_is_refused(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    assert cli.main(["--help"]) == 1
    assert "runs on Linux" in capsys.readouterr().err

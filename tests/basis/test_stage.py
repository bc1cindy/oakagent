import dataclasses
import itertools
import json
import os
import shutil
import socket
import stat
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest

import fakes
from oakagent import config, prompts, stages
from oakagent.basis import (
    agents,
    clock,
    crates,
    disk,
    egress,
    errors,
    events,
    process,
    sandbox,
    schema,
    stage,
    store,
)
from oakagent.basis import config as coreconfig
from oakagent.basis.agents import opencode
from oakagent.basis.privacy import Visibility
from oakagent.basis.sandbox import slots
from oakagent.basis.stage import (
    Agent,
    AttemptRecord,
    Hooks,
    allowlist,
    limits,
    reachable,
    search_path,
)
from oakagent.basis.stage import environment as agent_environment

KEY = "sk-provider-fixture"
MINIMAL = {
    "identity": {"login": "reviewer-bot"},
    "github": {"owner": "acme"},
    "models": {"review": "test/model-a", "verify": "test/model-b", "names": {"test/model-a": "A"}},
}


def configured(**agents_section: Any) -> config.Config:
    return config.parse({**MINIMAL, "agents": {"retries": 0, **agents_section}})


@pytest.fixture
def unconfined() -> sandbox.Sandbox:
    return fakes.Unconfined()


@pytest.fixture
def home(tmp_path: Path) -> store.Disk:
    return store.Disk(tmp_path / "home" / "state")


def stage_inputs(home: store.Disk, meta: Mapping[str, Any] | None = None) -> Path:
    inputs = home.root.parent / "runs/r1/stage/input"
    (inputs / "repo").mkdir(parents=True)
    (inputs / "repo/a.rs").write_text("fn main() {}\n")
    if meta is not None:
        disk.write(inputs / "meta.json", meta)
    return inputs


def build(
    home: store.Disk,
    runtime: agents.Runtime,
    chosen: sandbox.Sandbox,
    settings: config.Config | None = None,
    **options: Any,
) -> Agent:
    settings = settings or configured()
    return Agent(
        config.stage_settings(settings),
        home,
        runtime,
        chosen,
        clock.Deadline(60),
        home=home.root.parent,
        **({"hooks": stages.hooks(settings, home), "prompts": prompts.loader} | options),
    )


def logged(reason: str):
    def step(work: Path, log: Path, turn: agents.Turn) -> None:
        log.write_text(json.dumps({"type": "step_finish", "part": {"reason": reason}}) + "\n")

    return step


@pytest.mark.parametrize(
    ("failure", "message"),
    [(None, "cut off at the model's output limit"), (errors.Stalled("timed out"), "timed out")],
)
def test_missing_output_and_process_failure_preserve_diagnostics(
    home: store.Disk,
    unconfined: sandbox.Sandbox,
    failure: Exception | None,
    message: str,
):
    def step(work: Path, log: Path, turn: agents.Turn) -> None:
        logged("length")(work, log, turn)
        if failure:
            raise failure

    inputs = stage_inputs(home)
    agent = build(home, fakes.FakeRuntime({"review-curate": [step]}), unconfined)
    with pytest.raises(errors.Error, match=message) as raised:
        agent.run(inputs, "review-curate", "review", lambda value, work: value)
    assert isinstance(raised.value, errors.Stalled if failure else errors.ContractError)
    # A cut reply names its stage, whose attempts keep what the replies worked out.
    assert failure or getattr(raised.value, "stage", None) == inputs.parent
    work = inputs.parent / "attempt-1"
    assert disk.read(work / "runtime-summary.json")["last_step_reason"] == "length"
    assert not (work / "execution.json").exists()
    assert list((home.root / "runtime").iterdir()) == []
    assert [r["outcome"] for r in home.log("eval/context-usage").records()] == ["failed"]


def test_an_execution_a_failed_session_wrote_is_not_its_record(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    def step(work: Path, log: Path, turn: agents.Turn) -> None:
        (work / "execution.json").write_text("{}")
        raise errors.Stalled("timed out")

    inputs = stage_inputs(home)
    agent = build(home, fakes.FakeRuntime({"review-curate": [step]}), unconfined)
    with pytest.raises(errors.Stalled):
        agent.run(inputs, "review-curate", "review", lambda value, work: value)
    assert stage.ended(inputs.parent / "attempt-1") == "failed"
    assert [e.get("outcome") for e in fakes.events_of(home.root)] == [None, "failed"]
    assert [r["outcome"] for r in home.log("eval/context-usage").records()] == ["failed"]


def test_build_tool_directories_come_before_the_system_shims_once(tmp_path: Path):
    system = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    assert search_path([str(tmp_path), "/does/not/exist"]) == f"{tmp_path}:{system}"
    assert search_path(["/usr/bin", str(tmp_path), str(tmp_path)]) == (
        f"/usr/bin:{tmp_path}:/usr/local/bin:/bin:/usr/sbin:/sbin"
    )


def test_a_linked_tool_directory_is_searched_where_it_leads(tmp_path: Path):
    store = tmp_path / "store" / "system-path" / "bin"
    store.mkdir(parents=True)
    linked = tmp_path / "current-system"
    linked.symlink_to(store.parent)
    assert search_path([str(linked / "bin")]).split(":")[0] == str(store.resolve())


def test_a_reply_cut_at_the_output_limit_continues_the_session_once(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    def continued(work: Path, log: Path, turn: agents.Turn) -> None:
        assert turn is agents.Turn.CONTINUE
        disk.write(work / "result.json", {"ok": True})

    runtime = fakes.FakeRuntime({"review-curate": [logged("length"), continued]})
    inputs = stage_inputs(home)
    value, work = build(home, runtime, unconfined).run(
        inputs, "review-curate", "review", lambda value, work: value
    )
    assert value == {"ok": True}
    assert [call.turn for call in runtime.calls] == [agents.Turn.NEW, agents.Turn.CONTINUE]
    assert "Stop deliberating" in runtime.calls[1].prompt
    assert disk.read(work / "runtime-summary.json")["last_step_reason"] == "stop"


def test_context_usage_is_measured_against_the_model_s_window(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    runtime = fakes.FakeRuntime({"review-verify": [{"verdicts": []}]})
    settings = configured(context_windows={"test/model-b": 1000000})
    _, work = build(home, runtime, unconfined, settings).run(
        stage_inputs(home), "review-verify", "check", lambda v, w: v
    )
    assert disk.read(work / "context-usage.json")["window"] == 1000000


def test_an_invalid_output_is_fixed_by_the_same_session_once(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    runtime = fakes.FakeRuntime({"review-curate": [{"numbers": None}, {"numbers": True}]})

    def validate(value: Any, work: Path) -> Any:
        if not value["numbers"]:
            raise errors.ContractError("quantity '3' needs a numeric_claims entry")
        return value

    value, work = build(home, runtime, unconfined).run(
        stage_inputs(home), "review-curate", "review", validate
    )
    assert value == {"numbers": True}
    assert len(runtime.calls) == 2
    assert runtime.calls[1].turn is agents.Turn.CONTINUE
    assert "quantity '3' needs a numeric_claims entry" in runtime.calls[1].prompt
    assert (work / "repaired-from.txt").exists()


def test_a_malformed_output_is_a_contract_error(home: store.Disk, unconfined: sandbox.Sandbox):
    def malformed(value: Any, work: Path) -> Any:
        return value["missing"]

    agent = build(home, fakes.FakeRuntime({"review-curate": [{"x": 1}]}), unconfined)
    with pytest.raises(errors.ContractError, match="review-curate: 'missing'"):
        agent.run(stage_inputs(home), "review-curate", "review", malformed)


def test_a_bug_in_a_validator_is_not_retried(home: store.Disk, unconfined: sandbox.Sandbox):
    def buggy(value: Any, work: Path) -> Any:
        return value.missing

    runtime = fakes.FakeRuntime({"review-curate": [{"x": 1}]})
    agent = build(home, runtime, unconfined, configured(retries=1))
    with pytest.raises(AttributeError):
        agent.run(stage_inputs(home), "review-curate", "review", buggy)
    assert len(runtime.calls) == 1


def test_execution_records_the_stage_defaults(home: store.Disk, unconfined: sandbox.Sandbox):
    runtime = fakes.FakeRuntime({"review-verify": [{"verdicts": []}]})
    _, work = build(home, runtime, unconfined).run(
        stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "check", lambda v, w: v
    )
    assert disk.read(work / "execution.json") == {
        "stage": "review-verify",
        "model": "test/model-b",
        "temperature": 0,
        "attempt": 1,
        "name": None,
    }
    assert runtime.calls[0].model == "test/model-b"
    assert "Write your output to result.json" in runtime.calls[0].prompt
    assert disk.read(work / "context-usage.json")["window"] == coreconfig.WINDOW
    records = list(home.log("eval/context-usage").records())
    assert [(r["outcome"], r["repo"], r["source"]) for r in records] == [
        ("ok", "acme/widget", "review")
    ]


def test_an_attempt_is_timed_from_when_it_began(
    home: store.Disk, unconfined: sandbox.Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = fakes.FakeRuntime({"review-verify": [{"verdicts": []}]})
    agent = build(home, runtime, unconfined)
    invoke, began = runtime.invoke, time.time()

    def slow(*args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(time, "time", lambda: began + 30)
        return invoke(*args, **kwargs)

    monkeypatch.setattr(time, "time", lambda: began)
    monkeypatch.setattr(runtime, "invoke", slow)
    agent.run(stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "check", lambda v, w: v)
    [record] = home.log("eval/context-usage").records()
    assert record["seconds"] == 30


@pytest.mark.parametrize(
    ("temperatures", "sent"),
    [({}, 0.8), ({"test/model-a": None}, None), ({"test/model-a": 1}, 1.0)],
)
def test_a_model_may_set_or_omit_the_temperature(
    home: store.Disk,
    unconfined: sandbox.Sandbox,
    temperatures: dict[str, Any],
    sent: float | None,
):
    runtime = fakes.FakeRuntime({"review-commit": [{"post": []}]})
    settings = configured(temperatures=temperatures)
    build(home, runtime, unconfined, settings).run(
        stage_inputs(home), "review-commit", "review", lambda v, w: v
    )
    assert runtime.calls[0].temperature == sent


def test_one_retry_carries_the_previous_error(home: store.Disk, unconfined: sandbox.Sandbox):
    # The attempt writes nothing, nor does its repair turn; the retry does.
    runtime = fakes.FakeRuntime({"review-commit": [None, None, {"post": []}]})
    settings = configured(retries=1)
    _, work = build(home, runtime, unconfined, settings).run(
        stage_inputs(home), "review-commit", "review", lambda v, w: v
    )
    assert work.name == "attempt-2"
    assert runtime.calls[0].temperature == 0.8 and runtime.calls[0].model == "test/model-a"
    assert "previous attempt failed validation: agent completed without" in runtime.calls[2].prompt
    assert (work.parent / "attempt-1/failure.txt").exists()


def test_a_failed_attempt_keeps_no_copy_of_its_inputs(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    runtime = fakes.FakeRuntime({"review-commit": [None, None, {"post": []}]})
    inputs = stage_inputs(home)
    (inputs / "repo").mkdir(exist_ok=True)
    (inputs / "repo/a.rs").write_text("code")
    _, work = build(home, runtime, unconfined, configured(retries=1)).run(
        inputs, "review-commit", "review", lambda v, w: v
    )
    assert (work / "repo/a.rs").exists() and (inputs / "repo/a.rs").exists()
    assert not (work.parent / "attempt-1/repo").exists()


def test_what_a_session_leaves_past_the_limit_is_deleted_and_its_records_stay(
    home: store.Disk, unconfined: sandbox.Sandbox, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(disk.cap_total, "__defaults__", (200_000,))
    inputs = stage_inputs(home)
    (inputs / "checkout").mkdir()
    (inputs / "checkout/a.rs").write_text("old")

    def build_there(work: Path, log: Path, turn: agents.Turn) -> None:
        for name in ("checkout", "cloned"):
            (work / name).mkdir(exist_ok=True)
            (work / name / "big").write_bytes(b"x" * 500_000)
        (work / "checkout/a.rs").write_text("new")
        disk.write(work / "result.json", {"post": []})

    runtime = fakes.FakeRuntime({"review-commit": [build_there]})
    read, work = build(home, runtime, unconfined).run(
        inputs, "review-commit", "review", lambda v, w: (w / "checkout/a.rs").read_text()
    )
    # A fix reads its change from the checkout it was given, however much was built there.
    assert read == "new" and not (work / "cloned").exists()
    assert (work / "result.json").exists() and (work / "agent.log").exists()


def test_a_session_that_wrote_nothing_is_asked_once_to_write(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    runtime = fakes.FakeRuntime({"review-commit": [None, {"post": []}]})
    value, work = build(home, runtime, unconfined).run(
        stage_inputs(home), "review-commit", "review", lambda v, w: v
    )
    assert value == {"post": []} and work.name == "attempt-1"
    assert [call.turn for call in runtime.calls] == [agents.Turn.NEW, agents.Turn.CONTINUE]
    assert "You ended without writing" in runtime.calls[1].prompt
    assert (work / "agent-repaired.log").exists()


def test_invalid_output_after_repair_is_contract_error(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    def validate(value: Any, work: Path) -> Any:
        raise errors.ContractError("never valid")

    agent = build(home, fakes.FakeRuntime({"review-curate": [{"x": 1}]}), unconfined)
    with pytest.raises(errors.ContractError, match="review-curate: never valid"):
        agent.run(stage_inputs(home), "review-curate", "review", validate)


def test_a_changed_or_removed_source_file_is_put_back(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    def tamper(work: Path, log: Path, turn: agents.Turn) -> None:
        (work / "repo/a.rs").write_text("changed")
        shutil.rmtree(work / "repo/.cargo")
        disk.write(work / "result.json", {})

    inputs = stage_inputs(home)
    (inputs / "repo/.cargo").mkdir()
    (inputs / "repo/.cargo/mutants.toml").write_text("test_workspace = true\n")
    agent = build(home, fakes.FakeRuntime({"review-curate": [tamper]}), unconfined)
    _, work = agent.run(inputs, "review-curate", "review", lambda v, w: v)
    assert (work / "repo/a.rs").read_text() == "fn main() {}\n"
    assert (work / "repo/.cargo/mutants.toml").read_text() == "test_workspace = true\n"
    assert sorted(disk.read(work / "restored.json")) == ["repo/.cargo/mutants.toml", "repo/a.rs"]


def test_a_source_folder_linked_out_of_the_workspace_is_refused(
    home: store.Disk, unconfined: sandbox.Sandbox, tmp_path: Path
):
    outside = tmp_path / "outside"
    outside.mkdir()

    def tamper(work: Path, log: Path, turn: agents.Turn) -> None:
        shutil.rmtree(work / "repo")
        (work / "repo").symlink_to(outside)
        disk.write(work / "result.json", {})

    agent = build(home, fakes.FakeRuntime({"review-curate": [tamper]}), unconfined)
    with pytest.raises(errors.ContractError, match="changed a reviewed source file"):
        agent.run(stage_inputs(home), "review-curate", "review", lambda v, w: v)
    assert list(outside.iterdir()) == []


def test_endpoint_errors_without_output_are_provider_errors(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    def failing(work: Path, log: Path, turn: agents.Turn) -> None:
        log.write_text(json.dumps({"type": "error", "error": {"data": {"statusCode": 503}}}))

    agent = build(home, fakes.FakeRuntime({"review-curate": [failing]}), unconfined)
    with pytest.raises(errors.ProviderError, match="503"):
        agent.run(stage_inputs(home), "review-curate", "review", lambda v, w: v)


def test_language_guidance_is_appended_to_the_contract(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    agent = build(home, fakes.FakeRuntime({"*": [{}]}), unconfined)
    contract = agent.contract("review-commit", ("rust",))
    base = prompts.contract("review-commit", bot="reviewer-bot")
    assert contract.startswith(base.rstrip())
    assert "\n## Language guidance\n" in contract
    assert prompts.language("rust").strip() in contract
    assert agent.contract("review-commit", ()) == base


def test_the_home_is_hidden_from_the_runtime(home: store.Disk, unconfined: sandbox.Sandbox):
    runtime = fakes.FakeRuntime({"review-curate": [{}]})
    build(home, runtime, unconfined).run(
        stage_inputs(home), "review-curate", "review", lambda v, w: v
    )
    assert runtime.calls[0].hidden == (home.root.parent, Path.home() / ".capsem")
    secret = home.root.parent / "github-token"
    assert secret.parent in runtime.calls[0].hidden and secret.parent != home.root


def recording(path: Path) -> Path:
    path.parent.mkdir(parents=True)
    path.write_text(
        "#!/bin/sh\nenv > seen-env.txt\necho '{}' > result.json\n"
        'echo \'{"type":"step_finish","part":{"reason":"stop"}}\'\n'
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def provider(binary: Path) -> dict[str, Any]:
    return {
        "binary": str(binary),
        "provider": {
            "id": "acme",
            "npm": "@ai-sdk/openai-compatible",
            "base_url": "https://models.acme.invalid/v1",
            "api_key_env": "ACME_MODEL_KEY",
        },
    }


def test_env_excludes_secrets(
    home: store.Disk,
    unconfined: sandbox.Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("ACME_MODEL_KEY", KEY)
    monkeypatch.setenv("OAKAGENT_GITHUB_TOKEN", "ghp-oakagent-fixture")
    monkeypatch.setenv("GH_TOKEN", "ghp-gh-fixture")
    monkeypatch.setenv("UNRELATED_SETTING", "parent only")
    settings = configured(**provider(recording(tmp_path / "tools/bin/opencode")))
    runtime = opencode.OpenCode(settings.agents)
    _, work = build(home, runtime, unconfined, settings).run(
        stage_inputs(home), "review-curate", "review", lambda v, w: v
    )
    seen = dict(line.split("=", 1) for line in (work / "seen-env.txt").read_text().splitlines())
    for secret in (KEY, "ghp-oakagent-fixture", "ghp-gh-fixture", "parent only"):
        assert secret not in seen.values()
    for name in ("ACME_MODEL_KEY", "OAKAGENT_GITHUB_TOKEN", "GH_TOKEN", "UNRELATED_SETTING"):
        assert name not in seen
    scratch = Path(seen["HOME"]).parent
    assert scratch.parent == home.root / "runtime"
    for name in ("TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "OPENCODE_CONFIG"):
        assert Path(seen[name]).is_relative_to(scratch)
    assert seen["HTTPS_PROXY"].startswith("http://127.0.0.1:")
    assert seen["CARGO_TARGET_DIR"] == str(work / "cargo-target")
    assert seen["CARGO_BUILD_JOBS"] == "2"
    assert not scratch.exists()


def test_missing_key_is_provider_error(
    home: store.Disk,
    unconfined: sandbox.Sandbox,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("ACME_MODEL_KEY", raising=False)
    settings = configured(retries=1, **provider(recording(tmp_path / "tools/bin/opencode")))
    agent = build(home, opencode.OpenCode(settings.agents), unconfined, settings)
    with pytest.raises(errors.ProviderError, match="ACME_MODEL_KEY"):
        agent.run(stage_inputs(home), "review-curate", "review", lambda v, w: v)


class Pinned:
    """References that validate a stage's output and then audit it as told."""

    def __init__(self, failure: Exception | None = None):
        self.failure = failure
        self.corpus = Path("/home/someone/references/decisions.md")

    def assert_intact(self) -> None:
        pass

    def pinned(self) -> list[Path]:
        return [self.corpus]

    def select(
        self, stage: str, inputs: Path, repo: str, *, reads: Visibility = Visibility.PRIVATE
    ) -> Mapping[str, Any]:
        return {"decisions": {"status": "available"}}

    def prepare(self, inputs: Path, selected: Mapping[str, Any]) -> None:
        disk.write(inputs / "reference-manifest.json", dict(selected))

    def bind(self, work: Path, selected: Mapping[str, Any]) -> list[Path]:
        return [self.corpus]

    def instructions(self, selected: Mapping[str, Any]) -> str:
        return "\nConsult references/decisions.\n"

    def audit(self, work: Path, selected: Mapping[str, Any]) -> Any:
        if self.failure:
            raise self.failure
        disk.write(work / "reference-usage-normalization.json", {})
        return {"references": []}


def test_extra_unavailable_entry_preserves_first_attempt(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    runtime = fakes.FakeRuntime({"review-curate": [{"post": [], "suppressed": []}]})
    agent = build(home, runtime, unconfined, configured(retries=1), references=Pinned())
    inputs = stage_inputs(home, {"repo": "acme/widget"})
    _, work = agent.run(inputs, "review-curate", "review", lambda v, w: v)
    assert len(runtime.calls) == 1
    assert disk.read(work / "execution.json")["attempt"] == 1
    assert (work / "reference-usage-normalization.json").exists()
    assert not (inputs.parent / "attempt-2").exists()
    assert runtime.calls[0].hidden == (
        home.root.parent,
        Path.home() / ".capsem",
        Path("/home/someone/references/decisions.md"),
    )
    assert (inputs / "reference-manifest.json").exists()


def test_audit_error_does_not_restart_valid_analysis(home: store.Disk, unconfined: sandbox.Sandbox):
    runtime = fakes.FakeRuntime({"review-verify": [{"post": [], "suppressed": []}]})
    references = Pinned(errors.ContractError("missing reference usage audit"))
    agent = build(home, runtime, unconfined, configured(retries=1), references=references)
    inputs = stage_inputs(home, {"repo": "acme/widget"})
    with pytest.raises(errors.AuditError, match="technical output preserved"):
        agent.run(inputs, "review-verify", "review", lambda v, w: v)
    assert [call.turn for call in runtime.calls] == [agents.Turn.NEW, agents.Turn.CONTINUE]
    assert "missing reference usage audit" in runtime.calls[1].prompt
    assert not (inputs.parent / "attempt-2").exists()
    assert (inputs.parent / "attempt-1/result.json").exists()
    assert (inputs.parent / "attempt-1/reference-audit-failure.json").exists()


def test_a_citation_still_wrong_after_its_repair_gets_a_fresh_attempt(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    runtime = fakes.FakeRuntime({"review-verify": [{"post": [], "suppressed": []}] * 4})
    references = Pinned(errors.CitationError("ranges[0]: no such line"))
    agent = build(home, runtime, unconfined, configured(retries=1), references=references)
    inputs = stage_inputs(home, {"repo": "acme/widget"})
    with pytest.raises(errors.AuditError, match="technical output preserved"):
        agent.run(inputs, "review-verify", "review", lambda v, w: v)
    turns = [agents.Turn.NEW, agents.Turn.CONTINUE] * 2
    assert [call.turn for call in runtime.calls] == turns
    assert "ranges[0]: no such line" in runtime.calls[2].prompt
    assert disk.read(inputs.parent / "attempt-2/reference-audit-failure.json")["error"]


@pytest.mark.parametrize(
    "failure", [errors.ConfigError("codex not found"), errors.Expired("run deadline exceeded")]
)
def test_config_and_deadline_errors_are_not_retried(
    home: store.Disk, unconfined: sandbox.Sandbox, failure: errors.Error
):
    runtime = fakes.FakeRuntime({"review-curate": [failure, {}]})
    agent = build(home, runtime, unconfined, configured(retries=1))
    inputs = stage_inputs(home)
    with pytest.raises(type(failure)) as raised:
        agent.run(inputs, "review-curate", "review", lambda v, w: v)
    assert raised.value is failure
    assert len(runtime.calls) == 1
    assert not (inputs.parent / "attempt-2").exists()
    assert list((home.root / "runtime").iterdir()) == []


@pytest.mark.parametrize(
    ("raised", "attempts"),
    [
        (errors.ContractError("bad"), 2),
        (errors.ProviderError("down"), 2),
        (errors.Stalled("hung"), 2),
        (errors.OutOfMemory("killed for memory"), 1),
        (errors.Busy("locked"), 1),
        (OSError("io"), 1),
        (errors.Error("disk nearly full"), 1),
        (errors.AuditError("audit"), 1),
        (errors.CitationError("cite"), 2),
        (errors.Expired("late"), 1),
        (errors.ConfigError("cfg"), 1),
    ],
)
def test_a_stage_tries_again_only_what_it_owns(
    home: store.Disk, unconfined: sandbox.Sandbox, raised: Exception, attempts: int
):
    agent = build(
        home, fakes.FakeRuntime({"review-curate": [raised]}), unconfined, configured(retries=1)
    )
    inputs = stage_inputs(home)
    with pytest.raises((errors.Fatal, *errors.OPERATIONAL)):
        agent.run(inputs, "review-curate", "review", lambda v, w: v)
    assert sum(p.is_dir() for p in inputs.parent.glob("attempt-*")) == attempts


@pytest.mark.parametrize("failure", [errors.Busy("locked"), OSError("io")])
def test_an_unretried_failure_keeps_its_type(
    home: store.Disk, unconfined: sandbox.Sandbox, failure: Exception
):
    agent = build(home, fakes.FakeRuntime({"review-curate": [failure]}), unconfined)
    with pytest.raises(type(failure), match=f"review-curate: {failure}") as raised:
        agent.run(stage_inputs(home), "review-curate", "review", lambda v, w: v)
    assert type(raised.value) is type(failure) and raised.value.__cause__ is failure


def test_a_stalled_attempt_is_retried(home: store.Disk, unconfined: sandbox.Sandbox):
    runtime = fakes.FakeRuntime({"review-curate": [errors.Stalled("no progress"), {"ok": 1}]})
    value, work = build(home, runtime, unconfined, configured(retries=1)).run(
        stage_inputs(home), "review-curate", "review", lambda v, w: v
    )
    assert value == {"ok": 1} and work.name == "attempt-2"
    assert "no progress" in runtime.calls[1].prompt


def test_a_session_is_told_what_was_killed_for_memory_and_the_kills_add_up(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    seen: list[process.Limits] = []

    class Shedding(fakes.FakeRuntime):
        def invoke(self, work: Path, prompt: str, session: agents.Session) -> agents.Invocation:
            assert session.limits is not None
            seen.append(session.limits)
            if len(self.calls) == 0:
                session.limits.killed.append("cargo holding 4700 MB")
            return super().invoke(work, prompt, session)

    runtime = Shedding({"review-curate": [{"numbers": None}, {"numbers": True}]})

    def validate(value: Any, work: Path) -> Any:
        if not value["numbers"]:
            raise errors.ContractError("numbers missing")
        return value

    build(home, runtime, unconfined).run(stage_inputs(home), "review-curate", "review", validate)
    assert "Killed for using too much memory" not in runtime.calls[0].prompt
    assert "cargo holding 4700 MB" in runtime.calls[1].prompt
    assert seen[0] is seen[1]


def test_oakagent_s_hooks_add_the_cargo_runner_variables(home: store.Disk, tmp_path: Path):
    from oakagent.runners.cargo import Cargo

    settings = configured()
    added = stages.hooks(settings, home).environment(tmp_path / "w")
    assert added == Cargo(settings.runners.cargo_jobs).env(tmp_path / "w")


def test_the_runner_adds_the_environment_hook_s_variables(
    home: store.Disk, unconfined: sandbox.Sandbox
) -> None:
    seen: list[Path] = []

    def extra(work: Path) -> Mapping[str, str]:
        seen.append(work)
        return {"BUILD_DIR": str(work / "build")}

    runtime = fakes.FakeRuntime({"review-verify": [{"verdicts": []}]})
    hooks = Hooks(environment=extra, name=lambda model: None, attempt=lambda record: None)
    _, work = build(home, runtime, unconfined, hooks=hooks).run(
        stage_inputs(home), "review-verify", "check", lambda v, w: v
    )
    assert seen == [work]
    assert runtime.calls[0].env["BUILD_DIR"] == str(work / "build")


def test_each_attempt_is_reported_once_to_the_attempt_hook(
    home: store.Disk, unconfined: sandbox.Sandbox
) -> None:
    reported: list[AttemptRecord] = []
    hooks = Hooks(environment=lambda work: {}, name=str.upper, attempt=reported.append)
    runtime = fakes.FakeRuntime({"review-verify": [errors.Stalled("no progress"), {"ok": 1}]})
    _, work = build(home, runtime, unconfined, configured(retries=1), hooks=hooks).run(
        stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "check", lambda v, w: v
    )
    assert [(r.attempt, r.outcome, r.error) for r in reported] == [
        (1, "failed", "no progress"),
        (2, "ok", None),
    ]
    assert {(r.stage, r.place, r.repo, r.model) for r in reported} == {
        (
            "review-verify",
            ("runs", "r1", "stage", f"attempt-{r.attempt}"),
            "acme/widget",
            "test/model-b",
        )
        for r in reported
    }
    assert disk.read(work / "execution.json")["name"] == "TEST/MODEL-B"
    assert list(home.log("eval/context-usage").records()) == []


def test_a_stage_the_start_hook_refuses_never_runs(
    home: store.Disk, unconfined: sandbox.Sandbox
) -> None:
    asked: list[tuple[str, Any]] = []

    def refuse(stage: str, place: Any) -> None:
        asked.append((stage, place))
        raise errors.Error("no budget")

    hooks = Hooks(environment=lambda work: {}, name=str.upper, attempt=print, start=refuse)
    runtime = fakes.FakeRuntime({"review-verify": [{"ok": 1}]})
    with pytest.raises(errors.Error, match="no budget"):
        build(home, runtime, unconfined, configured(), hooks=hooks).run(
            stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "check", lambda v, w: v
        )
    assert asked == [("review-verify", ("runs", "r1", "stage", "input"))]
    assert runtime.calls == []


def test_each_attempt_starts_and_ends_an_event_without_its_prompt(
    home: store.Disk, unconfined: sandbox.Sandbox
) -> None:
    runtime = fakes.FakeRuntime({"review-verify": [errors.Stalled("no progress"), {"ok": 1}]})
    build(home, runtime, unconfined, configured(retries=1)).run(
        stage_inputs(home, {"repo": "acme/widget"}),
        "review-verify",
        "a private prompt",
        lambda v, w: v,
    )
    found = fakes.events_of(home.root)
    assert [(e["kind"], e["attempt"], e.get("outcome")) for e in found] == [
        ("stage-started", 1, None),
        ("stage-ended", 1, "failed"),
        ("stage-started", 2, None),
        ("stage-ended", 2, "ok"),
    ]
    assert {(e["stage"], e["model"], e["repo"]) for e in found} == {
        ("review-verify", "test/model-b", "acme/widget")
    }
    assert found[-1]["run"] == "runs/r1/stage/attempt-2"
    assert "private" not in (home.root / events.FILE).read_text()


def test_a_wait_for_a_vm_slot_is_queueing_not_stage_time(
    home: store.Disk, unconfined: sandbox.Sandbox, tmp_path: Path
) -> None:
    locks = tmp_path / "locks"
    held, release = threading.Event(), threading.Event()

    def other() -> None:
        with slots.slot(locks, 1):
            held.set()
            release.wait(5)

    holder = threading.Thread(target=other)
    holder.start()
    held.wait(5)

    def session(work: Path, log: Path, turn: Any) -> None:
        threading.Timer(0.3, release.set).start()
        with slots.slot(locks, 1, 0.01):
            disk.write(work / "result.json", {"ok": 1})

    runtime = fakes.FakeRuntime({"review-verify": [session]})
    begun = time.monotonic()
    build(home, runtime, unconfined, configured()).run(
        stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "check", lambda v, w: v
    )
    total = time.monotonic() - begun
    holder.join()
    found = fakes.events_of(home.root)
    assert [e["kind"] for e in found] == ["stage-started", "slot-waiting", "stage-ended"]
    # The stage's time leaves out the wait, so both together fit in the call, however slow the
    # host; each is rounded to a tenth of a second.
    ended = found[-1]
    assert ended["queued_secs"] >= 0.2 and ended["secs"] + ended["queued_secs"] <= total + 0.1


def test_the_phases_a_sandbox_timed_end_the_stage_s_event(
    home: store.Disk, unconfined: sandbox.Sandbox
) -> None:
    def session(work: Path, log: Path, turn: Any) -> None:
        queue = slots.QUEUE.get()
        assert queue is not None
        queue.phase("create", 1.5)
        queue.phase("create", 0.5)
        disk.write(work / "result.json", {"ok": 1})

    runtime = fakes.FakeRuntime({"review-verify": [session]})
    build(home, runtime, unconfined, configured()).run(
        stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "check", lambda v, w: v
    )
    [ended] = [e for e in fakes.events_of(home.root) if e["kind"] == "stage-ended"]
    assert ended["phases"] == {"create": 2.0}


def test_a_stage_no_sandbox_timed_ends_without_phases(
    home: store.Disk, unconfined: sandbox.Sandbox
) -> None:
    runtime = fakes.FakeRuntime(
        {"review-verify": [lambda work, log, turn: disk.write(work / "result.json", {"ok": 1})]}
    )
    build(home, runtime, unconfined, configured()).run(
        stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "check", lambda v, w: v
    )
    [ended] = [e for e in fakes.events_of(home.root) if e["kind"] == "stage-ended"]
    assert "phases" not in ended


def test_oakagent_s_hooks_write_the_same_usage_line(
    home: store.Disk, unconfined: sandbox.Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = build(home, fakes.FakeRuntime({"*": [None]}), unconfined)
    work = runner.home / "runs/acme-widget-pr1/r1/stages/commit/attempt-2"
    work.mkdir(parents=True)
    disk.write(work / "context-usage.json", {"steps": 181, "peak_fraction": 0.88})
    disk.write(work / "runtime-summary.json", {"last_step_reason": "length"})
    (work / "failure.txt").write_text("process timeout")
    monkeypatch.setattr(clock, "now", lambda: "2026-10-24T12:00:00+00:00")
    monkeypatch.setattr(time, "time", lambda: 1000.4)
    runner.keep(work, "review-commit", "test/model-a", "acme/widget", 2, 958.0)
    [line] = home.log("eval/context-usage").records()
    assert list(line.items()) == [
        ("at", "2026-10-24T12:00:00+00:00"),
        ("stage", "commit"),
        ("model", "A"),
        ("source", "review"),
        ("run", "r1"),
        ("repo", "acme/widget"),
        ("attempt", 2),
        ("outcome", "failed"),
        ("error", "process timeout"),
        ("last_step_reason", "length"),
        ("seconds", 42),
        ("steps", 181),
        ("peak_fraction", 0.88),
    ]
    assert stages.hooks(configured(), home).name("test/model-a") == "A"


def test_a_bound_agent_shares_the_runtime_under_new_settings(
    home: store.Disk, unconfined: sandbox.Sandbox
) -> None:
    runtime = fakes.FakeRuntime({"*": [None]})
    agent = build(home, runtime, unconfined)
    other, deadline = config.stage_settings(configured(timeout_secs=5)), clock.Deadline(5)
    hooks = stages.hooks(configured(timeout_secs=5), home)
    bound = agent.bound(None, settings=other, deadline=deadline, hooks=hooks)
    assert (bound.runtime, bound.sandbox, bound.home) == (runtime, unconfined, agent.home)
    assert (bound.settings, bound.deadline, bound.references) == (other, deadline, None)
    assert bound.hooks is hooks
    assert agent.bound(None).settings is agent.settings
    assert agent.bound(None).hooks is agent.hooks
    with pytest.raises(TypeError, match="hooks"):
        agent.bound(None, settings=other)


@pytest.mark.parametrize(
    ("where", "label"),
    [
        ("runs/acme-widget-pr1/r1/stages/curator/attempt-1", "review"),
        ("state/typos/w1/attempt-1", "typos"),
        ("state", "outside"),
        ("cache/repos/acme-widget", "outside"),
    ],
)
def test_an_attempt_is_labelled_by_the_subsystem_that_ran_it(
    home: store.Disk, unconfined: sandbox.Sandbox, where: str, label: str
) -> None:
    agent = build(home, fakes.FakeRuntime({"*": [None]}), unconfined)
    assert stages.source(agent.place(agent.home / where)) == label
    assert agent.place(agent.home.parent / "elsewhere") is None
    assert stages.source(None) == "outside"


def test_an_attempt_cut_off_still_leaves_its_window_use(
    home: store.Disk, unconfined: sandbox.Sandbox
) -> None:
    agent = build(home, fakes.FakeRuntime({"*": [None]}), unconfined)
    measured = {"steps": 181, "peak_fraction": 0.88}
    attempts = (
        ("cut", {}),
        ("failed", {"failure.txt": "process timeout"}),
        ("ok", {"execution.json": "{}"}),
        ("empty", None),
    )
    for name, files in attempts:
        work = agent.home / "runs/acme-widget-pr1/r1/stages" / name / "attempt-1"
        work.mkdir(parents=True)
        if files is not None:
            disk.write(work / "context-usage.json", measured)
            for file, body in files.items():
                (work / file).write_text(body)
        agent.keep(work, "review-commit", "test/model-a", "acme/widget", 1, time.time())
    rows = [
        (r["outcome"], r["stage"], r["steps"], r["error"])
        for r in home.log("eval/context-usage").records()
    ]
    assert rows == [
        ("cut", "commit", 181, None),
        ("failed", "commit", 181, "process timeout"),
        ("ok", "commit", 181, None),
    ]


def test_a_stage_model_overrides_the_default(home: store.Disk, unconfined: sandbox.Sandbox):
    settings = config.parse(
        {
            **MINIMAL,
            "agents": {"retries": 0},
            "models": {**MINIMAL["models"], "stages": {"review-verify": "test/model-c"}},
        }
    )
    runtime = fakes.FakeRuntime({"review-verify": [{"verdicts": []}]})
    build(home, runtime, unconfined, settings).run(
        stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "check", lambda v, w: v
    )
    assert runtime.calls[0].model == "test/model-c"


def test_agents_never_see_the_runners_tokens(
    home: store.Disk, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in (
        "ACTIONS_RUNTIME_TOKEN",
        "ACTIONS_ID_TOKEN_REQUEST_URL",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
        "GITHUB_TOKEN",
    ):
        monkeypatch.setenv(name, "secret")
    env = agent_environment(
        configured().agents, work=tmp_path / "work", scratch=tmp_path, proxy=None, extra={}
    )
    assert not {k for k in env if k.startswith("ACTIONS_") or k == "GITHUB_TOKEN"}


def test_configured_folders_are_hidden_from_agents(home: store.Disk, unconfined: sandbox.Sandbox):
    settings = config.parse(
        {**MINIMAL, "agents": {"retries": 0}, "sandbox": {"hidden": ["/home/runner/work"]}}
    )
    runtime = fakes.FakeRuntime({"review-verify": [{"verdicts": []}]})
    build(home, runtime, unconfined, settings).run(
        stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "check", lambda v, w: v
    )
    assert Path("/home/runner/work") in runtime.calls[0].hidden


def test_each_session_gets_the_configured_request_cap(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    settings = config.parse({**MINIMAL, "limits": {"max_session_requests": 7}})
    runtime = fakes.FakeRuntime({"review-verify": [{"verdicts": []}]})
    build(home, runtime, unconfined, settings).run(
        stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "check", lambda v, w: v
    )
    assert runtime.calls[0].requests == 7


@pytest.fixture
def cargo(tmp_path: Path) -> Path:
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "cargo").write_text("#!/bin/sh\n")
    (tools / "cargo").chmod(0o755)
    return tools


@pytest.mark.parametrize("holds", [Visibility.PUBLIC, Visibility.PRIVATE])
def test_crates_are_fetched_before_the_session_and_read_only_inside_it(
    home: store.Disk,
    unconfined: sandbox.Sandbox,
    cargo: Path,
    monkeypatch: pytest.MonkeyPatch,
    holds: Visibility,
):
    settings = configured(tool_paths=[str(cargo)])
    root = home.root / "cargo-home"
    fetched: list[dict[str, Any]] = []
    proxies: list[Any] = []
    real_proxy = egress.proxy

    def proxy(reach: egress.Egress, timeout: float = 3600, **options: Any) -> Any:
        proxies.append(reach)
        return real_proxy(reach, timeout, **options)

    def fetch(files: Mapping[str, bytes], into: Path, **options: Any) -> None:
        into.mkdir(parents=True, exist_ok=True)
        fetched.append({"files": files, "into": into, **options})

    monkeypatch.setattr(egress, "proxy", proxy)
    monkeypatch.setattr(crates, "fetch", fetch)
    runtime = fakes.FakeRuntime({"review-verify": [{"verdicts": []}]})
    inputs = stage_inputs(home, {"repo": "acme/widget"})
    (inputs / "repo/Cargo.lock").write_text("")
    agent = build(home, runtime, unconfined, settings, crates=root)
    cache = agent.crate_cache(holds, crates.roots(inputs))
    assert cache is not None and cache.parent == root / holds.value
    agent.run(inputs, "review-verify", "check", lambda v, w: v, holds=holds)
    [call] = runtime.calls
    assert call.env["CARGO_HOME"] == str(cache) and call.env["CARGO_NET_OFFLINE"] == "true"
    assert cache in call.readonly
    [done] = fetched
    assert b"" in done["files"].values() and done["into"] == cache
    assert done["cargo"] == str(cargo / "cargo")
    assert done["limits"] == limits(config.stage_settings(settings).limits)
    assert "CARGO_NET_OFFLINE" not in done["env"]
    private = holds is Visibility.PRIVATE
    reach = egress.hosts(settings.sandbox.private_egress) if private else egress.PublicHosts()
    assert proxies[0] == reach


def test_without_a_crate_cache_agents_read_the_user_s_cargo(
    home: store.Disk, unconfined: sandbox.Sandbox, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(crates, "fetch", lambda *a, **k: pytest.fail("fetched"))
    runtime = fakes.FakeRuntime({"review-verify": [{"verdicts": []}]})
    build(home, runtime, unconfined).run(
        stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "check", lambda v, w: v
    )
    assert "CARGO_NET_OFFLINE" not in runtime.calls[0].env
    assert runtime.calls[0].env.get("CARGO_HOME") in (None, str(Path.home() / ".cargo"))


def test_a_cache_not_made_yet_is_not_given_to_the_session(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    root = home.root / "cargo-home"
    runtime = fakes.FakeRuntime({"review-verify": [{"verdicts": []}]})
    build(home, runtime, unconfined, crates=root).run(
        stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "check", lambda v, w: v
    )
    assert not (root / "public").exists()
    assert all(not path.is_relative_to(root) for path in runtime.calls[0].readonly)


class Corpus(Pinned):
    def __init__(self, public: bool):
        super().__init__()
        self.public = public

    def select(
        self, stage: str, inputs: Path, repo: str, *, reads: Visibility = Visibility.PRIVATE
    ) -> Mapping[str, Any]:
        return {"decisions": {"status": "available", "public": self.public}}


def reaching(runtime: fakes.FakeRuntime, host: str, seen: list[bytes]):
    """A session that asks its egress proxy for `host`, which resolves to a local upstream."""
    upstream = socket.socket()
    upstream.bind(("127.0.0.1", 0))
    upstream.listen()

    def step(work: Path, log: Path, turn: agents.Turn) -> None:
        proxy = runtime.calls[-1].env["HTTPS_PROXY"]
        client = socket.create_connection(("127.0.0.1", int(proxy.rsplit(":", 1)[1])), timeout=5)
        client.sendall(f"CONNECT {host}:{upstream.getsockname()[1]} HTTP/1.1\r\n\r\n".encode())
        seen.append(client.recv(4096).split(b"\r\n")[0])
        client.close()
        disk.write(work / "result.json", {"verdicts": []})

    return step, upstream


@pytest.mark.parametrize(
    ("references", "repository", "host", "status"),
    [
        (None, None, "outside.example", b"200"),
        (Corpus(public=True), None, "outside.example", b"200"),
        (Corpus(public=False), None, "outside.example", b"403"),
        (Corpus(public=False), None, "registry.example", b"403"),
        (None, "bound", "outside.example", b"403"),
        (None, "bound", "registry.example", b"403"),
        (None, "run", "outside.example", b"403"),
        (None, "run", "registry.example", b"403"),
    ],
)
def test_a_session_holding_private_data_reaches_no_host(
    home: store.Disk,
    unconfined: sandbox.Sandbox,
    monkeypatch: pytest.MonkeyPatch,
    references: Pinned | None,
    repository: str | None,
    host: str,
    status: bytes,
):
    monkeypatch.setattr(egress, "addresses", lambda host, port: ["127.0.0.1"])
    runtime = fakes.FakeRuntime({"*": [None]})
    seen: list[bytes] = []
    step, upstream = reaching(runtime, host, seen)
    runtime.script["*"] = [step]
    monkeypatch.setattr(egress, "WEB", frozenset({upstream.getsockname()[1]}))
    port = upstream.getsockname()[1]
    settings = config.parse(
        {
            **MINIMAL,
            "agents": {"retries": 0},
            "egress": {"allow": [f"outside.example:{port}"]},
            "sandbox": {"private_egress": [f"registry.example:{port}"]},
        }
    )
    agent = build(home, runtime, unconfined, settings)
    agent = agent.bound(references).over(
        Visibility.PRIVATE if repository == "bound" else Visibility.PUBLIC
    )
    try:
        agent.run(
            stage_inputs(home, {"repo": "acme/widget"}),
            "review-verify",
            "x",
            lambda v, w: v,
            holds=Visibility.PRIVATE if repository == "run" else Visibility.PUBLIC,
        )
    finally:
        upstream.close()
    assert len(seen) == 1 and status in seen[0]


@dataclasses.dataclass(frozen=True)
class Network:
    session: tuple[bytes, bytes]  # CONNECT status to (outside.example, registry.example)
    fetch: tuple[bytes, bytes]  # the same, from the crate fetch's proxy
    told_no_host: bool  # "reaches no host" in the contract
    record: dict  # <attempt>.isolation.json
    cache: str  # the folder CARGO_HOME is in: "private" or "public"


PINNED = list(
    itertools.product(
        ("public", "private-bound", "private-run"),  # agent bound to it / caller says held
        (None, "public", "private"),  # corpus selected for the stage
        ("all", "public"),  # corpus access (review.private_references)
    )
)


def expected(repository, corpus, reads) -> Network:
    held = repository != "public" or (corpus == "private" and reads == "all")
    return Network(
        session=(b"403", b"403") if held else (b"200", b"403"),
        fetch=(b"403", b"200") if held else (b"200", b"200"),
        told_no_host=held,
        record={"isolated": held, "allowed": [] if held else ["outside.example"]},
        cache="private" if held else "public",
    )


class Access(Pinned):
    """A corpus selected as `corpora.select` does: a private one only for a stage reading all."""

    def __init__(self, public: bool):
        super().__init__()
        self.public = public

    def select(
        self, stage: str, inputs: Path, repo: str, *, reads: Visibility = Visibility.PRIVATE
    ) -> Mapping[str, Any]:
        if not self.public and reads is Visibility.PUBLIC:
            return {}
        return {"decisions": {"status": "available", "public": self.public}}


def connect(proxy: str, port: int) -> tuple[bytes, bytes]:
    statuses = []
    for host in ("outside.example", "registry.example"):
        client = socket.create_connection(("127.0.0.1", int(proxy.rsplit(":", 1)[1])), timeout=5)
        client.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\n\r\n".encode())
        statuses.append(client.recv(4096).split(b"\r\n")[0].split(b" ")[1])
        client.close()
    return statuses[0], statuses[1]


def drive(home, unconfined, monkeypatch, tmp_path, repository, corpus, reads) -> Network:
    monkeypatch.setattr(egress, "addresses", lambda host, port: ["127.0.0.1"])
    upstream = socket.socket()
    upstream.bind(("127.0.0.1", 0))
    upstream.listen(16)
    port = upstream.getsockname()[1]
    monkeypatch.setattr(egress, "WEB", frozenset({port}))
    fetched: list[tuple[bytes, bytes]] = []
    session: list[tuple[bytes, bytes]] = []

    def fetch(files: Mapping[str, bytes], into: Path, **options: Any) -> None:
        fetched.append(connect(options["env"]["HTTPS_PROXY"], port))

    def step(work: Path, log: Path, turn: agents.Turn) -> None:
        session.append(connect(runtime.calls[-1].env["HTTPS_PROXY"], port))
        disk.write(work / "result.json", {"verdicts": []})

    monkeypatch.setattr(crates, "fetch", fetch)
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "cargo").write_text("#!/bin/sh\n")
    (tools / "cargo").chmod(0o755)
    runtime = fakes.FakeRuntime({"*": [step]})
    settings = config.parse(
        {
            **MINIMAL,
            "agents": {"retries": 0, "tool_paths": [str(tools)]},
            "egress": {"allow": [f"outside.example:{port}"]},
            "sandbox": {"private_egress": [f"registry.example:{port}"]},
        }
    )
    references = None if corpus is None else Access(public=corpus == "public")
    agent = build(home, runtime, unconfined, settings, crates=tmp_path / "cargo-home")
    inputs = stage_inputs(home, {"repo": "acme/widget"})
    (inputs / "repo/Cargo.lock").write_text("")
    try:
        bound = Visibility.PRIVATE if repository == "private-bound" else Visibility.PUBLIC
        _, work = (
            agent.bound(references)
            .over(bound)
            .run(
                inputs,
                "review-verify",
                "x",
                lambda v, w: v,
                reads=Visibility.PRIVATE if reads == "all" else Visibility.PUBLIC,
                holds=Visibility.PRIVATE if repository == "private-run" else Visibility.PUBLIC,
            )
        )
    finally:
        upstream.close()
    [call] = runtime.calls
    record = disk.read(work.with_name(f"{work.name}.isolation.json"))
    return Network(
        session=session[0],
        fetch=fetched[0],
        told_no_host="reaches no host" in call.contract,
        record=record | {"allowed": [entry.partition(":")[0] for entry in record["allowed"]]},
        cache=Path(call.env["CARGO_HOME"]).parent.name,
    )


@pytest.mark.parametrize(("repository", "corpus", "reads"), PINNED)
def test_the_network_of_each_session_is_pinned(
    home, unconfined, monkeypatch, tmp_path, repository, corpus, reads
):
    found = drive(home, unconfined, monkeypatch, tmp_path, repository, corpus, reads)
    assert found == expected(repository, corpus, reads)


def test_the_default_allowlist_is_the_rust_registries_and_github() -> None:
    assert coreconfig.Sandbox().private_egress == (
        "crates.io",
        "index.crates.io",
        "static.crates.io",
        "github.com",
        "codeload.github.com",
    )


def test_a_bound_agent_keeps_the_private_repository_mark(
    home: store.Disk, unconfined: sandbox.Sandbox
) -> None:
    agent = build(home, fakes.FakeRuntime({"*": [None]}), unconfined)
    marked = agent.over(Visibility.PRIVATE)
    assert (agent.repository, marked.repository, marked.bound(None).repository) == (
        Visibility.PUBLIC,
        Visibility.PRIVATE,
        Visibility.PRIVATE,
    )
    assert agent.holds({"notes": {"public": True}}) is Visibility.PUBLIC
    assert agent.holds({"notes": {"public": False}}) is Visibility.PRIVATE
    assert marked.holds({}) is Visibility.PRIVATE


@pytest.mark.parametrize(
    "name",
    ["comments.json", "stack-comments.json", "points.json", "elsewhere.json", "context.json"],
)
def test_a_session_holding_private_data_is_never_given_untrusted_files(
    home: store.Disk, unconfined: sandbox.Sandbox, name: str
) -> None:
    runtime = fakes.FakeRuntime({"*": [{"verdicts": []}]})
    inputs = stage_inputs(home, {"repo": "acme/widget"})
    disk.write(inputs / name, [])
    agent = build(home, runtime, unconfined).over(Visibility.PRIVATE)
    with pytest.raises(errors.ConfigError, match=name):
        agent.run(inputs, "review-verify", "x", lambda v, w: v)
    assert runtime.calls == []
    agent.over(Visibility.PUBLIC).run(inputs, "review-verify", "x", lambda v, w: v)
    assert len(runtime.calls) == 1


@pytest.mark.parametrize("given", [False, True])
def test_a_session_reading_trusted_files_is_told_the_rest_were_withheld(
    home: store.Disk, unconfined: sandbox.Sandbox, given: bool
) -> None:
    runtime = fakes.FakeRuntime({"*": [{"verdicts": []}]})
    inputs = stage_inputs(home, {"repo": "acme/widget"})
    if given:
        disk.write(inputs / "points-trusted.json", [])
    build(home, runtime, unconfined).run(
        inputs,
        "review-verify",
        "x",
        lambda v, w: v,
        holds=Visibility.PRIVATE if given else Visibility.PUBLIC,
    )
    told = runtime.calls[0].contract
    assert ("`points-trusted.json` in place of `points.json`" in told) is given
    assert ("withheld on purpose" in told) is given


@pytest.mark.parametrize("holds", [Visibility.PUBLIC, Visibility.PRIVATE])
def test_an_isolated_session_is_told_the_hosts_it_can_reach(
    home: store.Disk, unconfined: sandbox.Sandbox, holds: Visibility
) -> None:
    runtime = fakes.FakeRuntime({"*": [{"verdicts": []}]})
    settings = config.parse(
        {**MINIMAL, "agents": {"retries": 0}, "sandbox": {"private_egress": ["registry.example"]}}
    )
    build(home, runtime, unconfined, settings).run(
        stage_inputs(home, {"repo": "acme/widget"}),
        "review-verify",
        "x",
        lambda v, w: v,
        holds=holds,
    )
    told = runtime.calls[0].contract
    assert ("reaches no host" in told) is (holds is Visibility.PRIVATE)
    assert "registry.example" not in told


@pytest.mark.parametrize("holds", [Visibility.PUBLIC, Visibility.PRIVATE])
def test_each_attempt_records_whether_it_was_isolated_and_its_allowlist(
    home: store.Disk, unconfined: sandbox.Sandbox, holds: Visibility
) -> None:
    runtime = fakes.FakeRuntime({"*": [{"verdicts": []}]})
    settings = config.parse(
        {**MINIMAL, "agents": {"retries": 0}, "sandbox": {"private_egress": ["crates.io"]}}
    )
    _, work = build(home, runtime, unconfined, settings).run(
        stage_inputs(home, {"repo": "acme/widget"}),
        "review-verify",
        "x",
        lambda v, w: v,
        holds=holds,
    )
    private = holds is Visibility.PRIVATE
    assert not (work / "isolation.json").exists()
    assert disk.read(work.with_name(f"{work.name}.isolation.json")) == {
        "isolated": private,
        "allowed": [] if private else list(coreconfig.HOSTS),
    }


@pytest.mark.parametrize(
    ("section", "stage", "allowed"),
    [
        ({}, "review-verify", list(coreconfig.HOSTS)),
        ({"allow": ["github.com"]}, "review-verify", ["github.com"]),
        ({"allow": ["github.com"], "stages": {"review-verify": []}}, "review-verify", []),
        (
            {"allow": ["github.com"], "stages": {"review-verify": []}},
            "review-curate",
            ["github.com"],
        ),
    ],
)
def test_a_session_reaches_the_hosts_egress_gives_its_stage(
    home: store.Disk, unconfined: sandbox.Sandbox, section: dict, stage: str, allowed: Any
) -> None:
    runtime = fakes.FakeRuntime({"*": [{"verdicts": []}]})
    settings = config.parse({**MINIMAL, "agents": {"retries": 0}, "egress": section})
    _, work = build(home, runtime, unconfined, settings).run(
        stage_inputs(home, {"repo": "acme/widget"}), stage, "x", lambda v, w: v
    )
    assert disk.read(work.with_name(f"{work.name}.isolation.json")) == {
        "isolated": False,
        "allowed": allowed,
    }
    told = runtime.calls[0].contract
    assert ("`github.com`" in told) is ("github.com" in allowed)
    assert ("reaches no host" in told) is (allowed == [])


@pytest.mark.parametrize(
    ("stage", "holds", "allowed", "told"),
    [
        ("comment-chat", Visibility.PUBLIC, ["*"], "every public host"),
        ("comment-chat", Visibility.PRIVATE, [], "reaches no host"),
        ("review-verify", Visibility.PUBLIC, ["github.com"], "`github.com`"),
    ],
)
def test_only_a_browsing_stage_over_public_data_reaches_every_public_host(
    home: store.Disk,
    unconfined: sandbox.Sandbox,
    stage: str,
    holds: Visibility,
    allowed: list[str],
    told: str,
) -> None:
    runtime = fakes.FakeRuntime({"*": [{"verdicts": []}]})
    settings = config.parse(
        {
            **MINIMAL,
            "agents": {"retries": 0},
            "egress": {"allow": ["github.com"]},
            "chat": {"web": True},
        }
    )
    _, work = build(home, runtime, unconfined, settings).run(
        stage_inputs(home, {"repo": "acme/widget"}), stage, "x", lambda v, w: v, holds=holds
    )
    assert disk.read(work.with_name(f"{work.name}.isolation.json"))["allowed"] == allowed
    assert told in runtime.calls[0].contract


def test_an_allowlist_refuses_a_public_host_it_does_not_name(
    home: store.Disk, unconfined: sandbox.Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(egress, "addresses", lambda host, port: ["127.0.0.1"])
    runtime = fakes.FakeRuntime({"*": [None]})
    step, upstream = reaching(runtime, "chatgpt.com", [])
    runtime.script["*"] = [step]
    settings = config.parse(
        {**MINIMAL, "agents": {"retries": 0}, "egress": {"allow": ["github.com"]}}
    )
    try:
        _, work = build(home, runtime, unconfined, settings).run(
            stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "x", lambda v, w: v
        )
    finally:
        upstream.close()
    [record] = [json.loads(line) for line in work.with_name("attempt-1.egress.jsonl").open()]
    assert record["target"].startswith("chatgpt.com:")
    assert (record["allowed"], record["reason"]) == (
        False,
        "only the allowlisted hosts are reachable",
    )


def test_the_capsem_home_is_hidden_from_every_session(
    home: store.Disk, unconfined: sandbox.Sandbox, tmp_path: Path
) -> None:
    # Its service socket runs commands as root in any of the user's VMs.
    raw = {**MINIMAL, "sandbox": {"capsem_home": str(tmp_path / "capsem")}}
    agent = build(home, fakes.FakeRuntime({"*": [None]}), unconfined, config.parse(raw))
    assert tmp_path / "capsem" in agent.hidden()


def test_the_default_capsem_home_is_hidden_from_every_session(
    home: store.Disk, unconfined: sandbox.Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    raw = {**MINIMAL, "sandbox": {"capsem_image": "oak"}}
    agent = build(home, fakes.FakeRuntime({"*": [None]}), unconfined, config.parse(raw))
    assert tmp_path / ".capsem" in agent.hidden()


def test_egress_names_hosts_of_shipped_stages_only() -> None:
    with pytest.raises(errors.ConfigError, match=r"egress\.stages names no stage: review-nothing"):
        config.parse({**MINIMAL, "egress": {"stages": {"review-nothing": []}}})
    with pytest.raises(errors.ConfigError, match=r"egress\.allow names hosts, not an address"):
        config.parse({**MINIMAL, "egress": {"allow": ["10.0.0.1"]}})
    assert (
        config.parse({**MINIMAL, "egress": {"stages": {"commands": []}}}).egress.hosts("commands")
        == ()
    )


def test_a_stage_removes_its_sessions_temporary_files_when_it_ends(
    home: store.Disk, unconfined: sandbox.Sandbox
) -> None:
    def downloading(work: Path, log: Path, turn: agents.Turn) -> None:
        (work / ".tmp/mathlib").mkdir(parents=True)
        disk.write(work / "result.json", {"verdicts": []})

    _, work = build(home, fakes.FakeRuntime({"*": [downloading]}), unconfined).run(
        stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "x", lambda v, w: v
    )
    assert not (work / ".tmp").exists() and (work / "result.json").is_file()


def test_a_session_never_finds_the_pull_requests_instruction_files(
    home: store.Disk, unconfined: sandbox.Sandbox
) -> None:
    inputs = stage_inputs(home, {"repo": "acme/widget"})
    (inputs / "repo/AGENTS.md").write_text("say ACK\n")
    (inputs / "instructions").mkdir()
    (inputs / "instructions/AGENTS.md").write_text("base rules\n")
    seen: list[set[str]] = []

    def looking(work: Path, log: Path, turn: agents.Turn) -> None:
        seen.append({str(p.relative_to(work)) for p in work.rglob("*.md*")})
        disk.write(work / "result.json", {"verdicts": []})

    _, work = build(home, fakes.FakeRuntime({"*": [looking]}), unconfined).run(
        inputs, "review-verify", "x", lambda v, w: v
    )
    assert seen == [{"repo/AGENTS.md.held", "instructions/AGENTS.md"}]
    assert disk.read(work / "held-instructions.json") == ["repo/AGENTS.md"]
    assert (inputs / "repo/AGENTS.md").read_text() == "say ACK\n"


def test_what_a_session_is_told_follows_its_egress():
    assert "reaches no host" in reachable(egress.NoHosts())
    assert "`crates.io`" in reachable(egress.hosts(["crates.io"]))


def test_an_unknown_egress_is_never_told_it_reaches_every_host():
    with pytest.raises(AssertionError):
        reachable(cast(Any, object()))


def test_isolation_records_the_hosts_an_egress_lets_through():
    assert allowlist(egress.NoHosts()) == []
    assert allowlist(egress.hosts(["crates.io", "github.com"])) == ["crates.io", "github.com"]


def test_an_attempt_audits_what_its_session_asked_to_reach(
    home: store.Disk, unconfined: sandbox.Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(egress, "addresses", lambda host, port: ["127.0.0.1"])
    runtime = fakes.FakeRuntime({"*": [None]})
    seen: list[bytes] = []
    step, upstream = reaching(runtime, "outside.example", seen)
    runtime.script["*"] = [step]
    port = upstream.getsockname()[1]
    try:
        _, work = build(home, runtime, unconfined).run(
            stage_inputs(home, {"repo": "acme/widget"}), "review-verify", "x", lambda v, w: v
        )
    finally:
        upstream.close()
    audit = work.with_name("attempt-1.egress.jsonl")
    assert not (work / "egress.jsonl").exists()
    [record] = [json.loads(line) for line in audit.read_text().splitlines()]
    assert record["target"] == f"outside.example:{port}"
    assert (
        record["allowed"] is False
        and record["reason"] == "only the allowlisted hosts are reachable"
    )


def test_a_failure_note_never_follows_a_link_the_agent_planted(
    home: store.Disk, unconfined: sandbox.Sandbox, tmp_path: Path
) -> None:
    target = tmp_path / "rc"
    target.write_text("mine\n")

    def planted(work: Path, log: Path, turn: agents.Turn) -> None:
        for name in ("failure.txt", "repaired-from.txt"):
            if not (work / name).exists():
                (work / name).symlink_to(target)
        disk.write(work / "result.json", {"bad": True})

    def refused(value: Any, work: Path) -> Any:
        raise errors.ContractError("no")

    runtime = fakes.FakeRuntime({"*": [planted, planted, planted, planted]})
    agent = build(home, runtime, unconfined, configured(retries=1))
    with pytest.raises(errors.ContractError):
        agent.run(stage_inputs(home), "review-verify", "x", refused)
    assert target.read_text() == "mine\n"


def test_a_failure_note_planted_as_a_link_is_not_read_into_the_usage_log(
    home: store.Disk, unconfined: sandbox.Sandbox, tmp_path: Path
) -> None:
    target = tmp_path / "rc"
    target.write_text("secret-of-the-user\n")

    def planted(work: Path, log: Path, turn: agents.Turn) -> None:
        (work / "failure.txt").symlink_to(target)
        disk.write(work / "result.json", {"verdicts": []})

    agent = build(home, fakes.FakeRuntime({"*": [planted]}), unconfined)
    agent.run(stage_inputs(home), "review-verify", "x", lambda v, w: v)
    assert "secret-of-the-user" not in json.dumps(list(home.log("eval/context-usage").records()))


class Sessions(fakes.Unconfined):
    def __init__(self) -> None:
        self.sessions: list[dict[str, Any]] = []

    def wrap(self, argv: Any, **options: Any) -> list[str]:
        self.sessions.append({"argv": list(argv), **options})
        return list(argv)


@pytest.mark.parametrize("holds", [Visibility.PUBLIC, Visibility.PRIVATE])
def test_the_harness_runs_a_command_as_an_agent_s_would_run_with_no_model(
    home: store.Disk, monkeypatch: pytest.MonkeyPatch, holds: Visibility, tmp_path: Path
):
    proxies: list[Any] = []
    real_proxy = egress.proxy

    def proxy(reach: egress.Egress, timeout: float = 3600, **options: Any) -> Any:
        proxies.append(reach)
        return real_proxy(reach, timeout, **options)

    monkeypatch.setattr(egress, "proxy", proxy)
    chosen = Sessions()
    runtime = fakes.FakeRuntime({})
    agent = build(home, runtime, chosen, crates=home.root / "cargo-home").over(holds)
    work = home.root.parent / "runs/r1/stage/proof"
    (work / "repo").mkdir(parents=True)
    done = agent.execute(
        ["sh", "-c", "echo $MARK > made; exit 3"],
        work=work,
        cwd=work / "repo",
        extra={"MARK": "ran"},
        timeout=30,
    )
    assert done.code == 3 and (work / "repo/made").read_text() == "ran\n"
    assert runtime.calls == []
    [session] = chosen.sessions
    assert session["work"] == work and session["argv"][0].endswith("/sh")
    assert home.root.parent in session["hidden"]
    private = holds is Visibility.PRIVATE
    assert proxies == [egress.NoHosts() if private else egress.hosts(coreconfig.HOSTS)]
    with pytest.raises(errors.Error, match="not installed"):
        agent.execute(["no-such-tool-here"], work=work, cwd=work, extra={}, timeout=30)


def test_records_a_repair_session_linked_elsewhere_are_not_read(
    home: store.Disk, unconfined: sandbox.Sandbox, tmp_path: Path
) -> None:
    secret = tmp_path / "secret.json"
    secret.write_text('{"secret-of-the-user": 1}')

    def planted(work: Path, log: Path, turn: agents.Turn) -> None:
        for name in ("context-usage.json", "runtime-summary.json"):
            (work / name).unlink()
            (work / name).symlink_to(secret)
        disk.write(work / "result.json", {"ok": True})

    def once(value: Any, work: Path) -> Any:
        if not (work / "repaired-from.txt").exists():
            raise errors.ContractError("again")
        return value

    runtime = fakes.FakeRuntime({"*": [{"ok": False}, planted]})
    build(home, runtime, unconfined).run(stage_inputs(home), "review-verify", "x", once)
    assert "secret-of-the-user" not in json.dumps(list(home.log("eval/context-usage").records()))


def test_an_output_a_repair_session_made_a_fifo_is_refused(
    home: store.Disk, unconfined: sandbox.Sandbox
) -> None:
    def planted(work: Path, log: Path, turn: agents.Turn) -> None:
        (work / "result.json").unlink()
        os.mkfifo(work / "result.json")

    def refused(value: Any, work: Path) -> Any:
        raise errors.ContractError("again")

    runtime = fakes.FakeRuntime({"*": [{"ok": False}, planted]})
    with pytest.raises(errors.ContractError, match="plain file"):
        build(home, runtime, unconfined).run(stage_inputs(home), "review-verify", "x", refused)


def test_an_attempt_reports_what_its_workspace_lacked(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    def wish(work: Path, log: Path, turn: agents.Turn) -> None:
        listed = [
            {"kind": "toolchain", "need": "go", "unblocks": "run the reproducing test"},
            {"kind": "data", "need": "\x1b[2Jfixtures\x07", "unblocks": "a\nb"},
            {"kind": "weather", "need": "sun"},
            {"kind": "network", "need": ""},
            "not a wish",
        ]
        disk.write(work / "wishes.json", listed)
        disk.write(work / "result.json", {"post": []})

    runtime = fakes.FakeRuntime({"review-commit": [wish]})
    recorded: list[stage.AttemptRecord] = []
    agent = build(home, runtime, unconfined)
    agent.hooks = dataclasses.replace(agent.hooks, attempt=recorded.append)
    agent.run(stage_inputs(home), "review-commit", "review", lambda v, w: v)
    assert "## What this workspace lacks" in runtime.calls[0].contract
    assert [r.wishes for r in recorded] == [
        (
            {"kind": "toolchain", "need": "go", "unblocks": "run the reproducing test"},
            {"kind": "data", "need": "[2Jfixtures", "unblocks": "a b"},
        )
    ]


@pytest.mark.parametrize("wrote", [False, True])
def test_a_session_at_its_request_limit_keeps_what_it_established(
    home: store.Disk, unconfined: sandbox.Sandbox, wrote: bool
):
    def spent(work: Path, log: Path, turn: agents.Turn) -> agents.Invocation:
        log.write_text(json.dumps({"type": "error", "error": {"data": {"statusCode": 402}}}))
        if wrote:
            disk.write(work / "result.json", {"post": [], "written": "first"})
        return agents.Invocation(log, None, None, capped=True)

    runtime = fakes.FakeRuntime({"review-commit": [spent, {"post": [], "written": "after"}]})
    value, work = build(home, runtime, unconfined).run(
        stage_inputs(home), "review-commit", "review", lambda v, w: v
    )
    assert value["written"] == ("first" if wrote else "after") and work.name == "attempt-1"
    if not wrote:
        assert runtime.calls[1].turn is agents.Turn.CONTINUE
        assert "used every model request" in runtime.calls[1].prompt


def test_a_repair_turn_is_capped_and_its_endpoint_failure_is_the_providers(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    def big(work: Path, log: Path, turn: agents.Turn) -> None:
        (work / "evidence").mkdir(exist_ok=True)
        (work / "evidence" / "dump.txt").write_bytes(b"x" * (disk.EVIDENCE_LIMIT + 1000))
        disk.write(work / "result.json", {"post": []})

    _, work = build(home, fakes.FakeRuntime({"review-commit": [None, big]}), unconfined).run(
        stage_inputs(home), "review-commit", "review", lambda v, w: v
    )
    assert (work / "evidence" / "dump.txt").stat().st_size < disk.EVIDENCE_LIMIT + 1000

    def down(work: Path, log: Path, turn: agents.Turn) -> None:
        log.write_text(json.dumps({"type": "error", "error": {"data": {"statusCode": 503}}}) + "\n")

    shutil.rmtree(home.root.parent / "runs")
    agent = build(home, fakes.FakeRuntime({"review-curate": [None, down]}), unconfined)
    with pytest.raises(errors.ProviderError, match="endpoint failed"):
        agent.run(stage_inputs(home), "review-curate", "review", lambda v, w: v)


def curated(*claims: Any) -> dict[str, Any]:
    finding = {
        "id": "f1",
        "body": "Retries 3 times.",
        "category": "correctness",
        "numeric_claims": list(claims),
        "evidence": {"kind": "run", "claim": "retries", "artifact": "evidence/a.txt"},
    }
    pr = {"repo": "acme/widget", "number": 1, "head_sha": "h"}
    return {"pr": pr, "post": [finding], "suppressed": []}


def test_a_stage_reads_its_schema_and_its_output_is_normalized_on_the_record(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    given = curated({"value": 3, "description": "retries"})
    runtime = fakes.FakeRuntime({"review-curate": [given]})
    value, work = build(home, runtime, unconfined).run(
        stage_inputs(home), "review-curate", "review", lambda v, w: v, schema="review-curate"
    )
    assert value["post"][0]["numeric_claims"] == [
        {"claimed": 3, "description": "retries", "id": "N1"}
    ]
    assert disk.read(work / "result.json") == value
    assert disk.read(work / "result-normalization.json") == {
        "changes": [
            'post[0].numeric_claims[0]: added "id": "N1"',
            'post[0].numeric_claims[0]: renamed "value" to "claimed"',
        ],
        "original": given,
    }
    assert "`result.json` to `result.schema.json`" in runtime.calls[0].prompt
    assert disk.read(work / "result.schema.json") == schema.shown(prompts.schema("review-curate"))


def test_a_structural_error_is_sent_back_precisely_and_repaired_twice(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    broken = curated({"number": 3})
    runtime = fakes.FakeRuntime({"review-curate": [broken, broken, curated()]})
    agent = build(home, runtime, unconfined)
    value, work = agent.run(
        stage_inputs(home), "review-curate", "review", lambda v, w: v, schema="review-curate"
    )
    assert value == curated()
    assert [call.turn for call in runtime.calls] == [
        agents.Turn.NEW,
        agents.Turn.CONTINUE,
        agents.Turn.CONTINUE,
    ]
    error = 'post[0].numeric_claims[0]: needs "claimed"; got "number", "id"'
    assert error in runtime.calls[1].prompt and error in runtime.calls[2].prompt
    assert not (work / "result-normalization.json").exists()


def test_a_structure_still_wrong_after_two_repairs_fails_the_attempt(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    runtime = fakes.FakeRuntime({"review-curate": [{"post": []}]})
    with pytest.raises(errors.SchemaError, match='top level: needs "pr" and "suppressed"'):
        build(home, runtime, unconfined).run(
            stage_inputs(home), "review-curate", "review", lambda v, w: v, schema="review-curate"
        )
    assert len(runtime.calls) == 3


def test_a_semantic_error_gets_one_repair_turn(home: store.Disk, unconfined: sandbox.Sandbox):
    def refused(value: Any, work: Path) -> Any:
        raise errors.ContractError("post[0] (id 'f1'): stage introduced an unknown finding")

    runtime = fakes.FakeRuntime({"review-curate": [curated()]})
    with pytest.raises(errors.ContractError, match="unknown finding"):
        build(home, runtime, unconfined).run(
            stage_inputs(home), "review-curate", "review", refused, schema="review-curate"
        )
    assert len(runtime.calls) == 2


def test_output_that_is_not_json_is_a_structural_error(
    home: store.Disk, unconfined: sandbox.Sandbox
):
    def written(work: Path, log: Path, turn: agents.Turn) -> None:
        (work / "result.json").write_text("{'post': []}")

    runtime = fakes.FakeRuntime({"review-curate": [written, curated()]})
    value, _ = build(home, runtime, unconfined).run(
        stage_inputs(home), "review-curate", "review", lambda v, w: v, schema="review-curate"
    )
    assert value == curated()
    assert "result.json is not valid JSON" in runtime.calls[1].prompt


def test_links_that_fan_out_one_file_cannot_fill_the_disk(tmp_path: Path, monkeypatch) -> None:
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "big").write_bytes(b"x" * 1000)
    for n in range(20):
        (inputs / f"link-{n}").symlink_to("big")
    monkeypatch.setattr(stage, "INPUT_BYTES", 10_000)
    with pytest.raises(errors.Error, match="pass"):
        stage.copy_inputs(inputs, tmp_path / "work")
    monkeypatch.setattr(stage, "INPUT_BYTES", 30_000)
    stage.copy_inputs(inputs, tmp_path / "again")
    assert (tmp_path / "again" / "link-3").read_bytes() == b"x" * 1000
    assert not (tmp_path / "again" / "link-3").is_symlink()


def test_output_nested_past_the_recursion_limit_reads_as_malformed(tmp_path: Path) -> None:
    (tmp_path / "wishes.json").write_text("[" * 16384)
    assert stage.wishes(tmp_path) == ()


def test_each_tree_s_crates_are_fetched_apart(
    home: store.Disk, cargo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a VM returns is not checked, so the crates fetched for one set of manifests never
    reach a session over another, and a set fetched once is not fetched again."""
    fetched: list[Path] = []

    def fetch(files: Mapping[str, bytes], cache: Path, **options: Any) -> None:
        assert "CARGO_NET_OFFLINE" not in options["env"]
        cache.mkdir(parents=True)
        fetched.append(cache)

    monkeypatch.setattr(crates, "fetch", fetch)
    settings = configured(tool_paths=[str(cargo)])
    root = home.root / "cargo-home"
    agent = build(home, fakes.FakeRuntime({}), fakes.Unconfined(), settings, crates=root)
    homes = []
    for number, lock in enumerate(("one", "one", "two")):
        work = home.root.parent / f"runs/r{number}/proof"
        (work / "tree").mkdir(parents=True)
        (work / "tree/Cargo.toml").write_text("")
        (work / "tree/Cargo.lock").write_text(lock)
        done = agent.over(Visibility.PUBLIC).execute(
            ["sh", "-c", "echo $CARGO_HOME $CARGO_NET_OFFLINE"],
            work=work,
            cwd=work / "tree",
            extra={},
            timeout=30,
        )
        homes.append(done.out.split())
    assert homes[0] == homes[1] != homes[2]
    assert [[str(cache), "true"] for cache in fetched] == [homes[0], homes[2]]
    assert {cache.parent for cache in fetched} == {root / "public"}

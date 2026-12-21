import dataclasses
import shutil
import socket
from pathlib import Path
from typing import Any

import pytest

import fakes
from oakagent import config, prompts, stages
from oakagent.basis import agents, corpora, disk, egress, errors
from oakagent.basis.privacy import Visibility
from oakagent.basis.stage import Agent
from oakagent.research import replay
from oakagent.review import corpus, crosscheck, verify
from oakagent.review.gate import Actionable, Confirmed, Grounds, NotActionable, Team
from oakagent.review.verify import Gate
from stages import MINIMAL, Checking, World, confirm, finding


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "evidence").mkdir()
    (tmp_path / "evidence/proof.txt").write_text("observed result")
    return tmp_path


def verdict(c: dict[str, Any], reportable: bool = True) -> dict[str, Any]:
    v = confirm(c, reportable=reportable)
    v["reason"] = "source text confirmed"
    v["relevance"]["reason"] = (
        "breaks the documented command" if reportable else "grammar only; no functional consequence"
    )
    return {"verdicts": [v]}


def test_not_reportable_requires_grounds(root: Path) -> None:
    c = finding()
    v = verdict(c, reportable=False)
    del v["verdicts"][0]["relevance"]["grounds"]
    with pytest.raises(errors.ContractError, match="grounds"):
        verify.validate(v, {c["id"]}, root)


@pytest.mark.parametrize("consequence", [None, "", "  ", 3])
def test_reportable_requires_consequence(root: Path, consequence: Any) -> None:
    c = finding()
    v = verdict(c)
    v["verdicts"][0]["relevance"]["consequence"] = consequence
    with pytest.raises(errors.ContractError, match="consequence"):
        verify.validate(v, {c["id"]}, root)


@pytest.mark.parametrize("grounds", ["other", "out of scope", 1])
def test_unknown_grounds_is_a_contract_error(root: Path, grounds: Any) -> None:
    c = finding()
    v = verdict(c, reportable=False)
    v["verdicts"][0]["relevance"]["grounds"] = grounds
    with pytest.raises(errors.ContractError, match="grounds"):
        verify.validate(v, {c["id"]}, root)


@pytest.mark.parametrize("notes", ["notes", [1], [""]])
def test_team_notes_name_notes(root: Path, notes: Any) -> None:
    c = finding()
    v = verdict(c, reportable=False)
    v["verdicts"][0]["relevance"]["team_notes"] = notes
    with pytest.raises(errors.ContractError, match="team_notes"):
        verify.validate(v, {c["id"]}, root)


def test_fresh_relevance_is_typed(root: Path) -> None:
    c = finding()
    reportable, dropped = verdict(c), verdict(c, reportable=False)
    dropped["verdicts"][0]["relevance"]["team_notes"] = ["notes"]
    [kept] = verify.validate(reportable, {c["id"]}, root)
    [not_kept] = verify.validate(dropped, {c["id"]}, root)
    assert isinstance(kept, Confirmed) and isinstance(not_kept, Confirmed)
    assert kept.relevance == Actionable("callers receive the wrong value")
    assert not_kept.relevance == NotActionable(
        Grounds.COSMETIC, "grammar only; no functional consequence", ("notes",)
    )


def test_verify_requires_all_ids_and_real_proof(root: Path) -> None:
    c = finding()
    v = {"verdicts": [confirm(c)]}
    verify.validate(v, {c["id"]}, root)
    with pytest.raises(errors.ContractError):
        verify.validate(v, {"other"}, root)
    v["verdicts"][0]["checked_against_code"] = False
    with pytest.raises(errors.ContractError):
        verify.validate(v, {c["id"]}, root)


def test_wrong_numbers_and_unmeasured_claims_do_not_pass(root: Path) -> None:
    c = finding()
    c["numeric_claims"] = [{"id": "weight", "claimed": "420"}]
    check = {
        "id": "weight",
        "claimed": "420",
        "observed": "419",
        "artifact": "evidence/proof.txt",
        "relation": "eq",
    }
    v = {"verdicts": [dict(confirm(c), numeric_checks=[check])]}
    verify.validate(v, {c["id"]}, root)
    kept, dropped = verify.split([c], v["verdicts"])
    assert kept == []
    assert "does not support numerical claim" in dropped[0]["reason"]
    other = finding("independent defect")
    v["verdicts"].append(dict(v["verdicts"][0], id=other["id"], numeric_checks=[]))
    kept, _ = verify.split([c, other], v["verdicts"])
    assert [x["id"] for x in kept] == [other["id"]]
    v["verdicts"][0]["numeric_checks"] = [dict(check, observed="421", relation="gt")]
    assert verify.split([c], v["verdicts"])[0] == [c]
    v["verdicts"][0]["numeric_checks"] = []
    assert verify.split([c], v["verdicts"])[0] == []


def test_codex_failure_is_open_but_primary_is_closed() -> None:
    c = finding()
    v = [{"id": c["id"], "verdict": "inconclusive", "reason": "cannot decide"}]
    assert verify.split([c], v, gate=Gate.CROSSCHECK)[0] == [c]
    assert verify.split([c], v)[0] == []


def test_factual_grammar_confirmation_cannot_pass_relevance_gate(root: Path) -> None:
    c = finding("The stray article leaves the rendered specification sentence ungrammatical.")
    v = verdict(c, False)
    verify.validate(v, {c["id"]}, root)
    kept, dropped = verify.split([c], v["verdicts"])
    assert kept == []
    assert "grammar only" in dropped[0]["reason"]


@pytest.mark.parametrize(
    "relevance",
    [None, {}, {"reportable": "true", "reason": "impact"}, {"reportable": True, "reason": " "}],
)
def test_missing_or_malformed_relevance_cannot_confirm(root: Path, relevance: Any) -> None:
    c = finding()
    v = verdict(c)
    v["verdicts"][0]["relevance"] = relevance
    with pytest.raises(errors.ContractError):
        verify.validate(v, {c["id"]}, root)
    v = verdict(c)
    del v["verdicts"][0]["relevance"]
    assert not verify.split([c], v["verdicts"])[0]


def test_actionable_doc_typo_survives_and_numeric_formats_match(root: Path) -> None:
    c = finding("A typo changes the protocol tag to 252, breaking decoding.")
    c["numeric_claims"] = [{"id": "tag", "claimed": 252}]
    v = verdict(c)
    check = {
        "id": "tag",
        "claimed": "0xFC",
        "observed": "252.0",
        "relation": "eq",
        "artifact": "evidence/proof.txt",
    }
    v["verdicts"][0]["numeric_checks"] = [check]
    verify.validate(v, {c["id"]}, root)
    assert verify.split([c], v["verdicts"])[0] == [c]
    check["claimed"] = 253
    assert not verify.split([c], v["verdicts"])[0]


def test_matching_measurement_cannot_prove_a_claims_domain_or_minimum(root: Path) -> None:
    c = finding("The minimum valid signed spend weighs 267 WU.")
    c["numeric_claims"] = [{"id": "minimum", "claimed": 267}]
    v = verdict(c)
    v["verdicts"][0]["numeric_checks"] = [
        {
            "id": "minimum",
            "claimed": 267,
            "observed": 267,
            "relation": "eq",
            "artifact": "evidence/proof.txt",
        }
    ]
    v["verdicts"][0]["as_written"] = {
        "supported": False,
        "reason": "Serialization measured the size; validity and minimality were not established.",
    }
    verify.validate(v, {c["id"]}, root)
    for gate in Gate:
        kept, dropped = verify.split([c], v["verdicts"], gate=gate)
        assert kept == []
        assert "minimality" in dropped[0]["reason"]


@pytest.mark.parametrize(
    "written",
    [None, {}, {"supported": "true", "reason": "checked"}, {"supported": True, "reason": " "}],
)
def test_missing_or_malformed_whole_comment_assessment_cannot_confirm(
    root: Path, written: Any
) -> None:
    c = finding()
    v = verdict(c)
    v["verdicts"][0]["as_written"] = written
    with pytest.raises(errors.ContractError):
        verify.validate(v, {c["id"]}, root)
    for gate in Gate:
        assert not verify.split([c], v["verdicts"], gate=gate)[0]


def test_apply_moves_drops_after_earlier_suppressions() -> None:
    kept, dropped = finding("kept"), finding("dropped")
    final = {"post": [kept, dropped], "suppressed": [{"id": "x", "reason": "earlier"}]}
    verdicts = [confirm(kept), {"id": dropped["id"], "verdict": "dismiss", "reason": "disproved"}]
    result = verify.apply(final, verdicts)
    assert result["post"] == [kept]
    assert result["suppressed"] == [
        {"id": "x", "reason": "earlier"},
        {
            "id": dropped["id"],
            "finding": "dropped",
            "reason": "disproved",
            "cause": "refuted",
            "code": "refuted",
        },
    ]
    assert final["post"] == [kept, dropped]


def test_the_verifier_sees_the_code_and_records_its_verdicts(tmp_path: Path) -> None:
    world = World(tmp_path)
    c = finding()
    verdicts = verify.run(world.context(), world.run, [c])
    assert [v["verdict"] for v in verdicts] == ["confirm"]
    stage, inputs, kwargs = world.agent.calls[0]
    assert (stage, kwargs["reads"]) == ("review-verify", Visibility.PRIVATE)
    assert (inputs / "repo/a.rs").read_text() == "new\n"
    assert (inputs / "diff.patch").is_file()
    assert disk.read(inputs / "candidates.json") == [c]
    assert disk.read(inputs / "meta.json") == {"repo": "acme/widget"}
    assert kwargs["languages"] == ()
    recorded = disk.read(world.run.root / "verify.json")
    assert recorded["verdicts"] == verdicts
    assert recorded["work_dir"].endswith("verify/attempt-1")


def test_the_verifier_of_a_rust_tree_gets_the_rust_note(tmp_path: Path) -> None:
    world = World(tmp_path)
    (world.run.root / "head/Cargo.toml").write_text("[package]\n")
    verify.run(world.context(), world.run, [finding()])
    assert world.agent.calls[0][2]["languages"] == ("rust",)


def test_a_reused_proof_is_not_an_independent_check(tmp_path: Path) -> None:
    world = World(tmp_path)

    def reused(work: Path, prompt: str) -> Any:
        (work.parent / "input/evidence").mkdir(exist_ok=True)
        shutil.copyfile(work / "evidence/proof.txt", work.parent / "input/evidence/proof.txt")
        return {"verdicts": [confirm(c) for c in disk.read(work / "candidates.json")]}

    world.agent.script["review-verify"] = reused
    with pytest.raises(errors.ContractError, match=r"leave PR pending.*independent check"):
        verify.run(world.context(), world.run, [finding()])


@pytest.mark.parametrize("kind", [errors.ProviderError, errors.Stalled])
def test_the_primary_verifier_failing_leaves_the_review_pending(
    tmp_path: Path, kind: type[errors.Error]
) -> None:
    world = World(tmp_path)

    def fail(work: Path, prompt: str) -> Any:
        raise kind("down")

    world.agent.script["review-verify"] = fail
    with pytest.raises(kind, match="primary verification unavailable; leave PR pending: down"):
        verify.run(world.context(), world.run, [finding()])


@pytest.mark.parametrize("kind", [errors.Expired, errors.ConfigError])
def test_deadline_and_configuration_errors_reach_the_caller_unchanged(
    tmp_path: Path, kind: type[errors.Error]
) -> None:
    world = World(tmp_path)
    error = kind("stop")

    def fail(work: Path, prompt: str) -> Any:
        raise error

    world.agent.script["review-verify"] = fail
    with pytest.raises(kind) as caught:
        verify.run(world.context(), world.run, [finding()])
    assert caught.value is error


def checked(verdict: str, supported: bool) -> Any:
    def answer(candidates: list[dict[str, Any]]) -> Any:
        return {
            "verdicts": [
                {
                    "id": c["id"],
                    "verdict": verdict,
                    "reason": "controlled verifier fixture",
                    "as_written": {
                        "supported": supported,
                        "reason": "all assertions verified"
                        if supported
                        else "example requires correction",
                    },
                }
                for c in candidates
            ]
        }

    return answer


@pytest.fixture
def present(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: f"/fixture/{name}")


@pytest.mark.parametrize(
    ("kind", "supported", "expected"),
    [
        ("confirm", True, 1),
        ("confirm", False, 0),
        ("dismiss", False, 0),
        ("inconclusive", False, 1),
    ],
)
def test_the_crosscheck_controls_the_final_result(
    tmp_path: Path, present: None, kind: str, supported: bool, expected: int
) -> None:
    world = World(tmp_path)
    codex = Checking("codex", checked(kind, supported))
    final = crosscheck.confirm(
        world.context(),
        world.run,
        world.candidates(),
        checkers=[crosscheck.Checker(codex, "codex", "test/model-b")],
    )
    assert len(final["post"]) == expected
    record = disk.read(world.run.root / "crosscheck.json")
    assert record["verdicts"][0]["verdict"] == kind
    assert record["checker"] == {
        "tool": "codex",
        "requested": "test/model-b",
        "model": "test/model-b",
    }


def test_codex_sees_the_diff_and_evidence_and_the_domain_check(
    tmp_path: Path, present: None
) -> None:
    world = World(tmp_path)
    codex = Checking("codex", checked("confirm", True))
    crosscheck.confirm(
        world.context(),
        world.run,
        world.candidates(),
        checkers=[crosscheck.Checker(codex, "codex", None)],
    )
    seen = codex.seen[0]
    work = seen["work"]
    assert work == world.run.root / "stages/crosscheck/input"
    assert (work / "diff.patch").is_file() and (work / "evidence").is_dir()
    assert (work / "repo/a.rs").read_text() == "new\n"
    assert "already resolve, contradict" in seen["prompt"]
    assert seen["log"] == work.parent / "codex.log"
    assert world.home in seen["hidden"]
    assert seen["timeout"] == 900


def test_the_crosscheck_hides_what_every_session_hides(tmp_path: Path, present: None) -> None:
    world = World(tmp_path)
    world.agent.hiding.append(tmp_path / "capsem")
    codex = Checking("codex", checked("confirm", True))
    crosscheck.confirm(
        world.context(),
        world.run,
        world.candidates(),
        checkers=[crosscheck.Checker(codex, "codex", None)],
    )
    assert tmp_path / "capsem" in codex.seen[0]["hidden"]


def test_the_crosscheck_builds_from_the_crate_cache_as_the_review_does(
    tmp_path: Path, present: None
) -> None:
    world = World(tmp_path)
    world.agent.cache = tmp_path / "cargo-home/public"
    codex = Checking("codex", checked("confirm", True))
    crosscheck.confirm(
        world.context(),
        world.run,
        world.candidates(),
        checkers=[crosscheck.Checker(codex, "codex", None)],
    )
    seen = codex.seen[0]
    assert world.agent.fetched == [(seen["work"], Visibility.PUBLIC)]
    assert seen["env"]["CARGO_HOME"] == str(world.agent.cache)
    assert seen["env"]["CARGO_NET_OFFLINE"] == "true"
    assert world.agent.cache in seen["readonly"]


def test_the_crosscheck_gets_the_configured_request_cap(tmp_path: Path, present: None) -> None:
    world = World(tmp_path, {"limits": {"max_session_requests": 7}})
    codex = Checking("codex", checked("confirm", True))
    crosscheck.confirm(
        world.context(),
        world.run,
        world.candidates(),
        checkers=[crosscheck.Checker(codex, "codex", None)],
    )
    assert codex.seen[0]["requests"] == 7


@pytest.mark.parametrize(
    "failure",
    [errors.ProviderError("codex down"), errors.Stalled("codex hung"), errors.Error("exited 1")],
)
def test_the_fallback_checks_only_when_codex_cannot(
    tmp_path: Path, present: None, failure: errors.Error
) -> None:
    world = World(tmp_path)
    codex = Checking("codex", lambda candidates: failure)
    fallback = Checking("claude", checked("dismiss", False))
    final = crosscheck.confirm(
        world.context(),
        world.run,
        world.candidates(),
        checkers=[
            crosscheck.Checker(codex, "codex", None),
            crosscheck.Checker(fallback, "claude", "test/model-a"),
        ],
    )
    assert final["post"] == []
    assert disk.read(world.run.root / "crosscheck.json")["checker"]["tool"] == "claude"
    assert len(fallback.seen) == 1


def test_a_crosscheck_that_fails_leaves_the_review_pending(tmp_path: Path, present: None) -> None:
    world = World(tmp_path)
    codex = Checking("codex", lambda candidates: errors.Error("codex exited 1"))
    fallback = Checking("claude", lambda candidates: "not json")
    with pytest.raises(errors.ProviderError, match="crosscheck unavailable; leave PR pending"):
        crosscheck.confirm(
            world.context(),
            world.run,
            world.candidates(),
            checkers=[
                crosscheck.Checker(codex, "codex", None),
                crosscheck.Checker(fallback, "claude", "test/model-a"),
            ],
        )
    record = disk.read(world.run.root / "crosscheck.json")
    assert record["status"] == "unavailable"
    assert "codex: codex exited 1" in record["reason"]
    assert "claude: " in record["reason"]


def test_a_reply_that_omits_a_candidate_is_no_check(tmp_path: Path, present: None) -> None:
    world = World(tmp_path)
    codex = Checking("codex", lambda candidates: {"verdicts": []})
    with pytest.raises(errors.ProviderError):
        crosscheck.confirm(
            world.context(),
            world.run,
            world.candidates(),
            checkers=[crosscheck.Checker(codex, "codex", None)],
        )
    assert disk.read(world.run.root / "crosscheck.json")["status"] == "unavailable"


def test_a_confirmation_without_its_assessment_asks_the_next_checker(
    tmp_path: Path, present: None
) -> None:
    world = World(tmp_path)

    def sloppy(candidates: list[dict[str, Any]]) -> Any:
        return {
            "verdicts": [{"id": c["id"], "verdict": "confirm", "reason": "ok"} for c in candidates]
        }

    codex = Checking("codex", sloppy)
    claude = Checking("claude", checked("confirm", True))
    final = crosscheck.confirm(
        world.context(),
        world.run,
        world.candidates(),
        checkers=[
            crosscheck.Checker(codex, "codex", None),
            crosscheck.Checker(claude, "claude", "m"),
        ],
    )
    assert len(final["post"]) == 1
    assert disk.read(world.run.root / "crosscheck.json")["checker"]["tool"] == "claude"


def test_a_review_forced_for_an_untrusted_author_skips_the_crosscheck(
    tmp_path: Path, present: None
) -> None:
    world = World(tmp_path)
    disk.write(world.run.root / "manifest.json", {crosscheck.UNTRUSTED: True})
    codex = Checking("codex", checked("dismiss", False))
    final = crosscheck.confirm(
        world.context(),
        world.run,
        world.candidates(),
        checkers=[crosscheck.Checker(codex, "codex", None)],
    )
    assert len(final["post"]) == 1
    assert codex.seen == []
    assert disk.read(world.run.root / "crosscheck.json") == {
        "status": "skipped",
        "reason": "untrusted author",
    }


def test_no_installed_checker_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: None)
    world = World(tmp_path)
    codex = Checking("codex", checked("dismiss", False))
    final = crosscheck.confirm(
        world.context(),
        world.run,
        world.candidates(),
        checkers=[crosscheck.Checker(codex, "codex", None)],
    )
    assert len(final["post"]) == 1
    assert codex.seen == []
    assert disk.read(world.run.root / "crosscheck.json") == {
        "status": "unavailable",
        "reason": "codex: codex missing",
    }


def test_a_checker_on_the_tool_paths_is_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "codex").write_text("#!/bin/sh\n")
    (tools / "codex").chmod(0o755)
    world = World(tmp_path, {"agents": {"tool_paths": [str(tools)]}})
    codex = Checking("codex", checked("dismiss", False))
    crosscheck.confirm(
        world.context(),
        world.run,
        world.candidates(),
        checkers=[crosscheck.Checker(codex, "codex", None)],
    )
    assert codex.seen


@pytest.mark.parametrize("kind", [errors.Expired, errors.ConfigError])
def test_deadline_and_configuration_errors_end_the_crosscheck(
    tmp_path: Path, present: None, kind: type[errors.Error]
) -> None:
    world = World(tmp_path)
    codex = Checking("codex", lambda candidates: kind("stop"))
    fallback = Checking("claude", checked("dismiss", False))
    with pytest.raises(kind):
        crosscheck.confirm(
            world.context(),
            world.run,
            world.candidates(),
            checkers=[
                crosscheck.Checker(codex, "codex", None),
                crosscheck.Checker(fallback, "claude", "test/model-a"),
            ],
        )
    assert fallback.seen == []


def test_checkers_follow_the_configuration(tmp_path: Path) -> None:
    world = World(tmp_path, {"models": {**World.models(), "crosscheck": "test/model-b"}})
    found = crosscheck.external(world.context().config)
    assert [(c.runtime.name, c.binary, c.model) for c in found] == [
        ("codex", "codex", "test/model-b"),
        ("claude", "claude", None),
    ]
    assert crosscheck.configured(world.context().config)[2] == crosscheck.Routed(
        config.ChatMode("test/model-a")
    )
    world = World(tmp_path / "none", {"models": {**World.models(), "crosscheck_fallback": "none"}})
    assert [
        c.tool if isinstance(c, crosscheck.Routed) else c.runtime.name
        for c in crosscheck.configured(world.context().config)
    ] == ["codex", "primary"]


def test_a_fallback_without_a_model_or_token_is_unavailable(tmp_path: Path, present: None) -> None:
    token = tmp_path / "token"
    token.write_text("synthetic-token\n")
    for models, crosscheck_settings, reason in (
        ({}, {"claude_token_file": str(token)}, "models.crosscheck_fallback_model"),
        ({"crosscheck_fallback_model": "test/model-a"}, {}, "claude setup-token"),
    ):
        world = World(
            tmp_path / reason,
            {"models": {**World.models(), **models}, "crosscheck": crosscheck_settings},
        )
        settings = world.context().config
        fallback = crosscheck.configured(settings)[1]
        codex = Checking("codex", lambda candidates: errors.Error("codex exited 1"))
        with pytest.raises(errors.ProviderError):
            crosscheck.confirm(
                world.context(),
                world.run,
                world.candidates(),
                checkers=[crosscheck.Checker(codex, "codex", None), fallback],
            )
        assert reason in disk.read(world.run.root / "crosscheck.json")["reason"]


class Reaching(Checking):
    """A checker that asks its egress proxy for `host` before it answers."""

    def __init__(self, host: str) -> None:
        super().__init__("codex", checked("confirm", True))
        self.host, self.heard = host, b""

    def invoke(self, work: Path, prompt: str, session: agents.Session) -> Any:
        proxy = session.env["HTTPS_PROXY"]
        client = socket.create_connection(("127.0.0.1", int(proxy.rsplit(":", 1)[1])), timeout=5)
        client.sendall(f"CONNECT {self.host} HTTP/1.1\r\n\r\n".encode())
        self.heard = client.recv(4096).split(b"\r\n")[0]
        client.close()
        return super().invoke(work, prompt, session)


@pytest.mark.parametrize(
    ("private", "host", "status"),
    [
        (False, "outside.example", b"403"),
        (False, "provider.example", b"200"),
        (True, "outside.example", b"403"),
        (True, "registry.example", b"403"),
        (True, "provider.example", b"200"),
    ],
)
def test_a_crosscheck_reaches_only_its_provider(
    tmp_path: Path,
    present: None,
    monkeypatch: pytest.MonkeyPatch,
    private: bool,
    host: str,
    status: bytes,
) -> None:
    monkeypatch.setattr(egress, "addresses", lambda host, port: ["127.0.0.1"])
    upstream = socket.socket()
    upstream.bind(("127.0.0.1", 0))
    upstream.listen()
    port = upstream.getsockname()[1]
    world = World(tmp_path, {"sandbox": {"private_egress": [f"registry.example:{port}"]}})
    world.agent = world.agent.over(Visibility.PRIVATE if private else Visibility.PUBLIC)
    codex = Reaching(f"{host}:{port}")
    try:
        crosscheck.confirm(
            world.context(),
            world.run,
            world.candidates(),
            checkers=[
                crosscheck.Checker(codex, "codex", None, hosts=(f"provider.example:{port}",))
            ],
        )
    finally:
        upstream.close()
    assert status in codex.heard


class Probing(Checking):
    """A checker that asks its egress proxy for its provider and for an outside host."""

    def __init__(self, port: int) -> None:
        super().__init__("codex", checked("confirm", True))
        self.port, self.heard = port, ()

    def invoke(self, work: Path, prompt: str, session: agents.Session) -> Any:
        proxy = session.env["HTTPS_PROXY"]
        heard = []
        for host in ("provider.example", "outside.example"):
            address = ("127.0.0.1", int(proxy.rsplit(":", 1)[1]))
            client = socket.create_connection(address, timeout=5)
            client.sendall(f"CONNECT {host}:{self.port} HTTP/1.1\r\n\r\n".encode())
            heard.append(client.recv(4096).split(b"\r\n")[0].split(b" ")[1])
            client.close()
        self.heard = tuple(heard)
        return super().invoke(work, prompt, session)


@pytest.mark.parametrize("visibility", ["public", "private"])
def test_a_checker_reaches_only_its_provider_whatever_the_repository(
    tmp_path: Path, present: None, monkeypatch: pytest.MonkeyPatch, visibility: str
) -> None:
    monkeypatch.setattr(egress, "addresses", lambda host, port: ["127.0.0.1"])
    upstream = socket.socket()
    upstream.bind(("127.0.0.1", 0))
    upstream.listen()
    port = upstream.getsockname()[1]
    world = World(tmp_path, {"sandbox": {"private_egress": [f"registry.example:{port}"]}})
    ctx = world.context()
    ctx = dataclasses.replace(
        ctx,
        agent=Agent(
            config.stage_settings(ctx.config),
            world.store,
            fakes.FakeRuntime({}),
            fakes.Unconfined(),
            ctx.deadline,
            home=world.home,
            hooks=stages.hooks(ctx.config, world.store),
            prompts=prompts.loader,
            crates=tmp_path / "cargo-home",
        ),
    )
    inputs = verify.stage(world.run, "codex")
    disk.write(inputs / "candidates.json", [finding()])
    codex = Probing(port)
    try:
        crosscheck.check(
            ctx,
            inputs,
            "check",
            lambda v: v,
            [crosscheck.Checker(codex, "codex", None, hosts=(f"provider.example:{port}",))],
            repo="acme/widget",
            holds=Visibility.PRIVATE if visibility == "private" else Visibility.PUBLIC,
        )
    finally:
        upstream.close()
    assert codex.heard == (b"200", b"403")
    assert Path(codex.seen[0]["env"]["CARGO_HOME"]).parent.name == visibility


@pytest.mark.parametrize("private", [False, True])
def test_a_crosscheck_is_told_the_hosts_it_reaches(
    tmp_path: Path, present: None, private: bool
) -> None:
    world = World(tmp_path, {"sandbox": {"private_egress": ["registry.example"]}})
    world.agent = world.agent.over(Visibility.PRIVATE if private else Visibility.PUBLIC)
    codex = Checking("codex", checked("confirm", True))
    crosscheck.confirm(
        world.context(),
        world.run,
        world.candidates(),
        checkers=[crosscheck.Checker(codex, "codex", None, hosts=("provider.example",))],
    )
    prompt = codex.seen[0]["prompt"]
    assert "## Network" in prompt and "`provider.example`" in prompt
    assert "registry.example" not in prompt


def test_a_crosscheck_is_told_which_words_were_withheld(tmp_path: Path, present: None) -> None:
    world = World(tmp_path)
    inputs = verify.stage(world.run, "codex")
    disk.write(inputs / "candidates.json", [finding()])
    disk.write(inputs / "context-trusted.json", {"messages": []})
    codex = Checking("codex", lambda candidates: {"verdicts": []})
    crosscheck.check(
        world.context(),
        inputs,
        "check",
        lambda v: v,
        [crosscheck.Checker(codex, "codex", None)],
        repo="acme/widget",
        holds=Visibility.PUBLIC,
    )
    prompt = codex.seen[0]["prompt"]
    assert "## Withheld comments" in prompt
    assert "`context-trusted.json` in place of `context.json`" in prompt


def test_each_checker_reaches_the_provider_hosts_its_configuration_names() -> None:
    settings = config.parse(
        {
            **MINIMAL,
            "models": {**MINIMAL["models"], "crosscheck_fallback": "claude"},
            "crosscheck": {"codex_hosts": ["codex.example"], "claude_hosts": ["claude.example"]},
        }
    )
    assert [c.hosts for c in crosscheck.external(settings)] == [
        ("codex.example",),
        ("claude.example",),
    ]
    defaults = crosscheck.configured(config.parse(MINIMAL))
    assert defaults[0].hosts == ("chatgpt.com", "auth.openai.com", "api.openai.com")
    with pytest.raises(errors.ConfigError, match=r"crosscheck\.codex_hosts"):
        config.parse({**MINIMAL, "crosscheck": {"codex_hosts": ["https://chatgpt.com"]}})


def _dropped(cause: str, c: dict[str, Any]) -> dict[str, Any]:
    match cause:
        case "refuted":
            return {"id": c["id"], "verdict": "dismiss", "reason": "r"}
        case "unverified":
            return {"id": c["id"], "verdict": "inconclusive", "reason": "r"}
        case "overclaimed":
            return confirm(c, supported=False)
        case "not_actionable":
            v = confirm(c, reportable=False)
            v["relevance"]["grounds"] = "cosmetic"
            return v
        case _:
            return confirm(c)


@pytest.mark.parametrize(
    "cause", ["refuted", "unverified", "overclaimed", "not_actionable", "unmeasured"]
)
def test_each_drop_records_its_cause(cause: str) -> None:
    c = finding(numeric_claims=[{"id": "n", "claimed": "3"}] if cause == "unmeasured" else [])
    suppressed = verify.split([c], [_dropped(cause, c)])[1][0]
    assert suppressed["cause"] == cause
    assert suppressed.get("grounds") == ("cosmetic" if cause == "not_actionable" else None)


def test_a_drop_without_grounds_records_none() -> None:
    c = finding()
    v = confirm(c, reportable=False)
    del v["relevance"]["grounds"]
    suppressed = verify.split([c], [v])[1][0]
    assert suppressed["cause"] == "not_actionable"
    assert "grounds" not in suppressed


def _team_world(tmp_path: Path, reactors: list[str], **settings: Any) -> World:
    declared = {
        "source": str(tmp_path / "live"),
        "description": "how the team answered",
        "stages": ["review-verify"],
        "repos": ["*"],
        "public": True,
    }
    given = {"review": {"team_corpus": "team"}, "corpora": {"team": declared}, **settings}
    world = World(tmp_path, given)
    index = {f"n{i}": {"reactor": r} for i, r in enumerate(reactors)}
    live, pinned = tmp_path / "live", tmp_path / "pinned"
    for tree, notes in ((live, {}), (pinned, index)):
        disk.write(tree / "index.json", {"format": corpus.FORMAT, "notes": notes})
    world.agent.references = corpora.Pinned(
        {
            "team": {
                "status": "available",
                "stages": ["review-verify"],
                "repos": ["*"],
                "when_files": [],
                "public": True,
                "source": {
                    "path": str(pinned),
                    "origin": str(live),
                    "files": corpora.files(pinned),
                },
            }
        }
    )
    disk.write(world.run.root / "pr.json", {"user": {"login": "opener"}})

    def silenced(work: Path, prompt: str) -> Any:
        verdicts = [confirm(c, reportable=False) for c in disk.read(work / "candidates.json")]
        for v in verdicts:
            v["reference_refs"] = ["team"]
            v["relevance"]["team_notes"] = list(index)
        return {"verdicts": verdicts}

    world.agent.script["review-verify"] = silenced
    return world


def _verified(world: World) -> dict[str, Any]:
    c = finding()
    c["evidence"] = {**c["evidence"], "kind": "grep"}
    return crosscheck.verified(world.context(), world.run, {"post": [c], "suppressed": []})


@pytest.mark.parametrize(
    ("reactors", "posted"),
    [(["a", "a", "b"], False), (["a", "a", "a", "a"], True), (["a", "b", "opener"], True)],
)
def test_the_team_silences_a_finding_only_through_several_people(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reactors: list[str], posted: bool
) -> None:
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: None)
    final = _verified(_team_world(tmp_path, reactors))
    assert bool(final["post"]) is posted
    assert [s["cause"] for s in final["suppressed"]] == ([] if posted else ["not_actionable"])


def test_the_team_index_is_the_pinned_copy(tmp_path: Path) -> None:
    world = _team_world(tmp_path, ["a", "b"])
    found = verify.team(world.context(), world.run)
    assert found == Team("team", {"n0": {"reactor": "a"}, "n1": {"reactor": "b"}}, "opener")
    (world.run.root / "pr.json").unlink()
    assert verify.team(world.context(), world.run).author is None  # type: ignore[union-attr]


def test_without_a_team_corpus_the_gate_decides_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: None)
    unset = _team_world(tmp_path, ["a"], review={})
    assert verify.team(unset.context(), unset.run) is None
    assert not _verified(unset)["post"]
    assert not (unset.run.root / "team.json").exists()


@pytest.mark.parametrize("index", [None, {"n0": {"reactor": "a"}}, "not json"])
def test_a_configured_team_without_an_export_silences_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, index: Any
) -> None:
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: None)
    world = _team_world(tmp_path, ["a", "b", "c"])
    pinned = tmp_path / "pinned/index.json"
    if index is None:
        pinned.unlink()
        world.agent.references.entries["team"]["source"]["files"] = {}  # type: ignore[union-attr]
    elif isinstance(index, str):
        pinned.write_text(index)
    else:
        disk.write(pinned, index)
    assert verify.team(world.context(), world.run) == Team("team", {}, "opener")
    assert _verified(world)["post"]


def test_the_decision_records_the_cited_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: None)
    world = _team_world(tmp_path, ["a", "a"])
    final = _verified(world)
    assert disk.read(world.run.root / "team.json") == {
        "corpus": "team",
        "author": "opener",
        "notes": {"n0": {"reactor": "a"}, "n1": {"reactor": "a"}},
    }
    kept, dropped = replay.replayed(world.run.root)
    assert [c["id"] for c in kept] == [c["id"] for c in final["post"]] != []
    assert dropped == final["suppressed"] == []


def test_without_a_command_line_checker_the_main_provider_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: None)
    world = World(tmp_path)
    world.agent.script["review-crosscheck"] = lambda work, prompt: {
        "verdicts": [
            {"id": c["id"], "verdict": "dismiss", "reason": "the guard exists"}
            for c in disk.read(work / "candidates.json")
        ]
    }
    final = crosscheck.confirm(world.context(), world.run, world.candidates())
    assert final["post"] == []
    [(stage, inputs, kwargs)] = world.agent.calls
    assert (stage, inputs.name, kwargs["model"]) == ("review-crosscheck", "input", "test/model-a")
    assert disk.read(world.run.root / "crosscheck.json")["checker"] == {
        "tool": "primary",
        "requested": "test/model-a",
        "model": "test/model-a",
    }


def test_a_review_model_shared_with_the_verifier_is_no_second_opinion() -> None:
    same = {**MINIMAL, "models": {"review": "test/model-b", "verify": "test/model-b"}}
    assert [r.runtime for r in crosscheck.routes(config.parse(same))] == ["codex", "claude"]


OTHER = {"id": "other", "api_key_env": "OTHER_KEY"}


@pytest.fixture
def other_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTHER_KEY", "synthetic")


def test_an_alternate_without_its_key_is_not_installed(tmp_path: Path) -> None:
    models = {**World.models(), "checkers": [{"runtime": "other", "model": "o/m"}]}
    world = World(tmp_path, {"models": models, "agents": {"alternates": {"other": OTHER}}})
    final = crosscheck.confirm(world.context(), world.run, world.candidates())
    assert len(final["post"]) == 1 and world.agent.calls == []
    assert "provider key is not set" in disk.read(world.run.root / "crosscheck.json")["reason"]


def test_configured_checkers_replace_the_default_order(tmp_path: Path, other_key: None) -> None:
    models = {**World.models(), "checkers": [{"runtime": "other", "model": "o/m"}]}
    agents = {"provider": {"id": "main"}, "alternates": {"other": OTHER}}
    world = World(tmp_path, {"models": models, "agents": agents})
    found = crosscheck.configured(world.context().config)
    assert found == [crosscheck.Routed(config.ChatMode("o/m", "other"))]
    crosscheck.confirm(world.context(), world.run, world.candidates(), checkers=found)
    [(stage, _, kwargs)] = world.agent.calls
    assert (stage, kwargs["model"]) == ("review-crosscheck", "o/m")
    assert (
        world.agent.calls
        and disk.read(world.run.root / "crosscheck.json")["checker"]["tool"] == "other"
    )


def test_a_failed_routed_checker_hands_over_to_the_next_in_a_fresh_workspace(
    tmp_path: Path, other_key: None
) -> None:
    models = {
        **World.models(),
        "checkers": [{"runtime": "other", "model": "o/m"}, {"model": "test/c"}],
    }
    agents = {"provider": {"id": "main"}, "alternates": {"other": OTHER}}
    world = World(tmp_path, {"models": models, "agents": agents})
    seen: list[Path] = []

    def answer(work: Path, prompt: str) -> Any:
        seen.append(work)
        if len(seen) == 1:
            (work.parent / "input/evidence/planted.txt").write_text("planted")
            raise errors.ProviderError("429 too many requests")
        assert not (work / "evidence/planted.txt").exists()
        return {
            "verdicts": [
                {"id": c["id"], "verdict": "dismiss", "reason": "the guard exists"}
                for c in disk.read(work / "candidates.json")
            ]
        }

    world.agent.script["review-crosscheck"] = answer
    final = crosscheck.confirm(world.context(), world.run, world.candidates())
    assert final["post"] == []
    assert [k["model"] for s, _, k in world.agent.calls] == ["o/m", "test/c"]
    assert seen[0].parent != seen[1].parent
    assert disk.read(world.run.root / "crosscheck.json")["checker"]["tool"] == "primary"


def test_a_model_named_for_the_crosscheck_stage_replaces_the_review_model() -> None:
    models = {**MINIMAL["models"], "stages": {"review-crosscheck": "test/third"}}
    found = crosscheck.routes(config.parse({**MINIMAL, "models": models}))
    assert found[-1] == config.Checker(None, "test/third")


def test_what_a_failed_command_line_checker_plants_never_reaches_the_next(
    tmp_path: Path, present: None
) -> None:
    world = World(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()

    def plant(candidates: list[dict[str, Any]]) -> Any:
        writable = codex.seen[-1]["work"].parent
        (writable / "planted.txt").write_text("planted")
        (writable / "pristine").mkdir()
        disk.write(writable / "pristine/candidates.json", [])
        (writable / "checker-1").symlink_to(outside)
        (writable / "input-link").symlink_to(outside)
        return errors.Error("codex exited 1")

    codex = Checking("codex", plant)
    given: list[Path] = []

    def answer(work: Path, prompt: str) -> Any:
        given.append(work)
        return {
            "verdicts": [
                {"id": c["id"], "verdict": "dismiss", "reason": "the guard exists"}
                for c in disk.read(work / "candidates.json")
            ]
        }

    world.agent.script["review-crosscheck"] = answer
    checkers = [crosscheck.Checker(codex, "codex", None), crosscheck.Routed(config.ChatMode("m"))]
    final = crosscheck.confirm(world.context(), world.run, world.candidates(), checkers=checkers)
    assert final["post"] == []
    [work] = given
    assert not work.is_relative_to(codex.seen[0]["work"].parent)
    assert disk.read(work / "candidates.json") == world.candidates()["post"]
    assert not list(work.rglob("planted.txt")) and not list(work.rglob("*-link"))
    assert list(outside.iterdir()) == []
    assert not (world.run.root / "stages/crosscheck.pristine").exists()


class Counting(Checking):
    """A checker whose log reports the tokens its turn spent, as Codex prints them."""

    def invoke(self, work: Path, prompt: str, session: agents.Session) -> Any:
        done = super().invoke(work, prompt, session)
        session.log.write_text("model: test/model-b\ntokens used\n1,234\n")
        return done


def test_a_checkers_turn_is_counted_in_the_context_usage_log(tmp_path: Path, present: None) -> None:
    world = World(tmp_path)
    inputs = verify.stage(world.run, "codex")
    disk.write(inputs / "candidates.json", [finding()])
    crosscheck.check(
        world.context(),
        inputs,
        "check",
        lambda v: v,
        [crosscheck.Checker(Counting("codex", lambda c: {"verdicts": []}), "codex", None)],
        repo="acme/widget",
        holds=Visibility.PUBLIC,
    )
    [record] = world.store.log("eval/context-usage").records()
    assert record["model"] == "test/model-b" and record["total_tokens"] == 1234
    assert record["outcome"] == "ok" and record["repo"] == "acme/widget"


def test_a_side_checks_turn_does_not_start_past_the_daily_token_cap(
    tmp_path: Path, present: None
) -> None:
    world = World(tmp_path)
    world.settings["limits"] = {"max_tokens_per_day": 1000}
    ctx = world.context()
    codex = Counting("codex", lambda c: {"verdicts": []})
    for name in ("01a2", "01a3"):
        inputs = tmp_path / "state" / "descriptions" / name / "input"
        disk.write(inputs / "candidates.json", [finding()])
        _, failures = crosscheck.check(
            ctx,
            inputs,
            "check",
            lambda v: v,
            [crosscheck.Checker(codex, "codex", None)],
            repo="acme/widget",
            holds=Visibility.PUBLIC,
            stage_name="comment-description-crosscheck",
        )
        assert len(codex.seen) == 1
    assert "max_tokens_per_day" in failures[0]


def test_a_side_checks_turn_is_counted_under_its_stage_not_its_folder(
    tmp_path: Path, present: None
) -> None:
    world = World(tmp_path)
    inputs = tmp_path / "state" / "descriptions" / "01a2" / "input"
    disk.write(inputs / "candidates.json", [finding()])
    _, failures = crosscheck.check(
        world.context(),
        inputs,
        "check",
        lambda v: v,
        [crosscheck.Checker(Counting("codex", lambda c: {"verdicts": []}), "codex", None)],
        repo="acme/widget",
        holds=Visibility.PUBLIC,
        stage_name="comment-description-crosscheck",
    )
    assert failures == []
    [record] = world.store.log("eval/context-usage").records()
    assert record["stage"] == "comment-description-crosscheck"

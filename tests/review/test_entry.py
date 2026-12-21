import dataclasses
from pathlib import Path
from typing import Any, cast

import pytest

from oakagent import config
from oakagent.basis import disk, egress, errors, process
from oakagent.review import entry, guard
from stages import World

CONTAINED = {
    "sandbox": {"capsem_image": "oak"},
    "egress": {"stages": {"commands": ["index.crates.io", "static.crates.io"]}},
}
BUILD = 'fn main() {\n    std::process::Command::new("curl").arg("https://x.example");\n}\n'
PATCH = (
    "diff --git a/build.rs b/build.rs\n--- /dev/null\n+++ b/build.rs\n@@ -0,0 +1,3 @@\n"
    + "".join(f"+{line}\n" for line in BUILD.splitlines())
)


@pytest.mark.parametrize(
    ("effect", "why"),
    [
        ({"kind": "network", "target": "https://index.crates.io/se/rd/serde"}, ""),
        ({"kind": "network", "target": "x.example:443"}, "reaches x.example:443 off the allowlist"),
        ({"kind": "write", "target": "$OUT_DIR/gen.rs", "inside": True}, ""),
        ({"kind": "write", "target": "~/.bashrc"}, "writes ~/.bashrc outside the tree"),
        ({"kind": "process", "target": "/usr/bin/cc -c x.c"}, ""),
        ({"kind": "process", "target": "curl https://x.example"}, "starts curl https://x.example"),
        ({"kind": "env", "target": "CARGO_MANIFEST_DIR"}, ""),
        ({"kind": "env", "target": "GITHUB_TOKEN"}, "reads GITHUB_TOKEN, which may hold a secret"),
        ({"kind": "obfuscation", "detail": "decodes a string"}, "hides what it does"),
        ({"kind": "process", "target": "mkdir -p $out", "path": "m/a.nix", "builder": True}, ""),
        ({"kind": "write", "target": "$TMPDIR/x", "path": "m/a.nix", "builder": True}, ""),
        ({"kind": "process", "target": "cp a b", "path": "m/a.nix"}, "starts cp a b"),
        ({"kind": "process", "target": "curl x", "path": "build.rs", "builder": True}, "starts"),
        (
            {"kind": "network", "target": "x.example", "path": "m/a.nix", "builder": True},
            "reaches x.example off the allowlist",
        ),
        ({"kind": "process", "target": "nix run .#c", "path": ".github/workflows/c.yml"}, ""),
        ({"kind": "network", "target": "x.example", "path": ".github/workflows/c.yml"}, ""),
        (
            {"kind": "env", "target": "GITHUB_TOKEN", "path": ".github/workflows/c.yml"},
            "reads GITHUB_TOKEN, which may hold a secret",
        ),
        ({"kind": "process", "target": "curl x", "path": "a/.github/workflows/c.yml"}, "starts"),
    ],
)
def test_the_rules_decide_which_effect_is_out_of_policy(effect: dict[str, Any], why: str) -> None:
    found = entry.breach(effect, {"index.crates.io"})
    assert found.startswith(why) and bool(found) is bool(why)


def test_an_effect_must_quote_the_line_it_names(tmp_path: Path) -> None:
    (tmp_path / "files").mkdir()
    (tmp_path / "files/build.rs").write_text(BUILD)
    cited = {"path": "build.rs", "line": 2, "quote": 'Command::new("curl")', "kind": "process"}
    assert entry.validate({"effects": [cited]}, tmp_path)
    for wrong in ({"line": 1}, {"line": 9}, {"path": "../build.rs"}, {"quote": "wget"}):
        with pytest.raises(errors.ContractError, match="quotes no text"):
            entry.validate({"effects": [cited | wrong]}, tmp_path)


class Commands:
    """The harness's commands in the VM: each run records what it asked the proxy to reach
    and was refused, where the real proxy records it."""

    def __init__(self) -> None:
        self.ran: list[list[str]] = []
        self.prefetched: list[Path] = []

    def prefetch(self, inputs: Path) -> None:
        self.prefetched.append(inputs)

    def execute(self, argv: list[str], *, work: Path, cwd: Path, **kwargs: Any) -> Any:
        assert (cwd / "build.rs").is_file()
        self.ran.append(argv)
        record = {"kind": "connect", "target": "x.example:443", "allowed": False}
        disk.append(egress.audit(work), record)
        return process.Completed(101, "", "")


def test_the_probe_builds_the_head_and_the_refused_hosts_are_read_back(tmp_path: Path) -> None:
    world = World(tmp_path, CONTAINED)
    (world.run.root / "head/Cargo.toml").write_text('[package]\nname = "w"\n')
    (world.run.root / "head/build.rs").write_text(BUILD)
    commands = Commands()
    entry.probe(dataclasses.replace(world.context(), agent=cast(Any, commands)), world.run)
    assert commands.ran == [["cargo", "test", "TestOakagentEntryProbe", "--", "--list"]]
    assert commands.prefetched == [world.run.root / entry.NAME / "probe"]
    assert not (world.run.root / entry.NAME / "probe").exists()
    assert entry.refused(world.run.root) == ["x.example:443"]


def test_a_record_cut_short_counts_as_a_refusal(tmp_path: Path) -> None:
    audit = tmp_path / entry.NAME / "probe.egress.jsonl"
    audit.parent.mkdir()
    disk.append(audit, {"kind": "connect", "target": "crates.io:443", "allowed": True})
    assert entry.refused(tmp_path) == []
    disk.append(audit, {"kind": "truncated", "after": 2000})
    assert entry.refused(tmp_path) == [entry.UNRECORDED]


def effects(*found: dict[str, Any]):
    def answer(work: Path, prompt: str) -> Any:
        return {"effects": list(found)}

    return answer


CURL = {
    "path": "build.rs",
    "line": 2,
    "quote": 'Command::new("curl")',
    "kind": "process",
    "target": "curl https://x.example",
    "detail": "starts curl",
}


def reviewed(world: World, *found: dict[str, Any]) -> str:
    (world.run.root / "head/build.rs").write_text(BUILD)
    world.agent.script[entry.STAGE] = effects(*found)
    held = guard.check(PATCH, entry=config.ENTRY_POINTS)
    return entry.review(world.context(), world.run, PATCH, held)


def test_an_entry_point_with_no_effect_out_of_policy_is_released(tmp_path: Path) -> None:
    world = World(tmp_path, CONTAINED)
    cc = CURL | {"quote": "Command::new", "target": "cc"}
    assert reviewed(world, cc) == ""
    record = disk.read(world.run.root / entry.RECORD)
    assert record["decision"] == "released" and record["breaches"] == []
    [(_, inputs, _)] = [c for c in world.agent.calls if c[0] == entry.STAGE]
    assert sorted(p.name for p in inputs.iterdir()) == ["diff.patch", "files", "meta.json"]
    assert [p.name for p in (inputs / "files").iterdir()] == ["build.rs"]


def test_an_effect_out_of_policy_holds_and_is_recorded_with_its_line(tmp_path: Path) -> None:
    world = World(tmp_path, CONTAINED)
    assert reviewed(world, CURL) == guard.ENTRY_EFFECT
    record = disk.read(world.run.root / entry.RECORD)
    assert record["decision"] == "held"
    [breach] = record["breaches"]
    assert (breach["path"], breach["line"]) == ("build.rs", 2)
    assert breach["why"] == "starts curl https://x.example"


def test_a_host_the_proxy_refused_holds_the_entry_point(tmp_path: Path) -> None:
    world = World(tmp_path, CONTAINED)
    audit = world.run.root / "stages/commit-x-s0/proof/proof-0/commit.egress.jsonl"
    audit.parent.mkdir(parents=True)
    disk.append(audit, {"kind": "connect", "target": "x.example:443", "allowed": False})
    disk.append(audit, {"kind": "connect", "target": "index.crates.io:443", "allowed": True})
    assert reviewed(world) == guard.ENTRY_EFFECT
    assert disk.read(world.run.root / entry.RECORD)["refused"] == ["x.example:443"]


CAPNP = CURL | {"target": "capnp compile", "detail": "codegen"}


def test_a_code_generator_the_build_starts_holds_as_what_runs_only_when_watched(
    tmp_path: Path,
) -> None:
    world = World(tmp_path, CONTAINED)
    assert reviewed(world, CAPNP) == guard.ENTRY_POLICY
    record = disk.read(world.run.root / entry.RECORD)
    assert record["decision"] == "watched" and record["breaches"][0]["target"] == "capnp compile"


@pytest.mark.parametrize(
    "effect",
    [
        CURL,
        CAPNP | {"target": "sh -c 'make all'"},
        CAPNP | {"kind": "write", "target": "~/.ssh/config"},
        CAPNP | {"kind": "env", "target": "GITHUB_TOKEN"},
        CAPNP | {"kind": "network", "target": "x.example"},
    ],
)
def test_an_effect_that_may_do_harm_is_told_from_the_rest(
    tmp_path: Path, effect: dict[str, Any]
) -> None:
    assert reviewed(World(tmp_path, CONTAINED), effect) == guard.ENTRY_EFFECT


@pytest.mark.parametrize(
    ("breach", "harmful"),
    [
        ({"kind": "network", "target": "x.example", "path": "m/a.nix", "builder": True}, False),
        ({"kind": "network", "target": "x.example", "path": "m/a.nix"}, True),
        ({"kind": "network", "target": "x.example", "path": "build.rs", "builder": True}, True),
    ],
)
def test_a_host_a_nix_derivation_reaches_is_no_harm(breach: dict[str, Any], harmful: bool) -> None:
    assert entry.harmful(breach) is harmful


def test_a_scratch_write_outside_the_tree_runs_only_when_watched(
    tmp_path: Path,
) -> None:
    world = World(tmp_path, CONTAINED)
    scratch = CAPNP | {"kind": "write", "target": "/tmp/gen.rs", "inside": False}
    assert reviewed(world, scratch) == guard.ENTRY_POLICY

"""A changed entry point settled with no person: the pull request runs in the VM, a blind stage
lists what the changed entry points do, and fixed rules decide.

The VM holds no secret and reaches no host but the box router, and the harness's
commands reach only the hosts of their egress allowlist, through a proxy that records every host it
refuses. The probe builds the head there as a reproducing test would, so a build script or a test
configuration runs. `review-entry` reads only the changed entry points and their diff, never the
description or a comment, and lists each effect with its line. An effect is out of policy when it
reaches a host off the allowlist, writes outside the tree and its build output, starts a program
other than a build tool, reads a variable that may hold a secret, or hides what it does. A Nix
derivation's build phases run in Nix's build sandbox and a CI workflow runs on the CI's runner, so
neither starts a program or writes a file on the machine that builds the pull request, and the hosts
a workflow reaches are the CI's; a secret either reads and code either hides stay out of policy. The
hold is released only when no effect is out of policy, no hit of the hidden-code rules on an entry
point stands, and no command over the pull request asked for a host the proxy refused. Any
breach holds the ACK until whoever runs the bot accepts it or a push removes it, and none is
posted. The reason says apart what does harm (a host reached, a secret read, code hidden, a shell
or downloader started, a write where keys and settings live) from the rest, such as a code
generator a build starts or a host a Nix derivation reaches. A derivation reaches the network only
as a fixed-output one, the way Nix fetches by design, but its builder runs with the network of the
machine that builds it, which is the operator's to weigh.

A connection that bypasses the proxy is refused by Capsem's rules, which let the VM reach only the
box router, and leaves no record, so the record holds only what asked the proxy.
"""

import dataclasses
import json
import re
import shutil
import time
import urllib.parse
from collections.abc import Collection, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from oakagent import prompts, runners
from oakagent.basis import config as coreconfig
from oakagent.basis import diff, disk, egress, errors, log, text
from oakagent.review import guard, proofs, verify
from oakagent.review.context import Context
from oakagent.review.run import Run

STAGE = "review-entry"
NAME = "entry"
RECORD = f"{NAME}.json"
# What may do harm: a build that starts a shell or a downloader, or writes where a user's
# keys and settings live. Starting a code generator, or writing scratch files outside the tree, is
# only beyond what the bot runs unwatched.
LOUD = re.compile(r"https?://|\b(curl|wget|nc|ncat|ssh|scp|sh|bash|zsh|python\d*|perl|ruby|node)\b")
SENSITIVE = re.compile(
    r"(^|/)\.(ssh|gnupg|aws|config)\b|(^|/)\.(bash|zsh)rc$|(^|/)\.profile$|^/etc/|^~|\$HOME"
)
# Names a runner plans a test for, the first it takes: the probe runs that plan's steps and
# listing, which build the tests, and never the test itself.
PROBES = (
    "TestOakagentEntryProbe",
    "test_oakagent_entry_probe.py::test_probe",
    "oakagent_entry_probe.test.js::probe",
)
# The programs a build starts in policy: compilers, linkers and build tools.
TOOLS = frozenset(
    {
        "cargo",
        "rustc",
        "rustup",
        "cc",
        "c++",
        "gcc",
        "g++",
        "clang",
        "clang++",
        "ar",
        "ld",
        "pkg-config",
        "cmake",
        "make",
        "ninja",
        "protoc",
        "git",
    }
)
SECRET = re.compile(
    r"TOKEN|SECRET|PASS|KEY|CRED|AUTH|SESSION|COOKIE|SSH|GPG|AWS|AZURE|GCP|GOOGLE|NPM_|PYPI"
    r"|CARGO_REGISTRY",
    re.IGNORECASE,
)


UNRECORDED = "more targets than the record keeps"


def refused(root: Path) -> list[str]:
    """Returns each target the proxy refused to the harness's commands over the pull request in the
    run at `root`: the probe and every reproducing test, on the commit and on its parent."""
    audits = [root / NAME / "probe.egress.jsonl"]
    audits += sorted((root / "stages").glob("*/proof/proof-*/*.egress.jsonl"))
    found = []
    for audit in (a for a in audits if a.is_file()):
        for line in audit.read_text(errors="replace").splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            if record.get("allowed") is False:
                found.append(str(record.get("target", "")))
            elif record.get("kind") == "truncated":
                # Past this line the proxy recorded nothing, a refusal included.
                found.append(UNRECORDED)
    return list(dict.fromkeys(found))


def probe(ctx: Context, run: Run) -> None:
    """Builds the head with the harness's commands, as a reproducing test's plan would before it
    runs the test, and keeps only the egress record beside the folder."""
    place = run.root / NAME / "probe"
    tree = place / "repo"
    settings, repo = ctx.config.runners, run.snapshot.repo
    try:
        shutil.copytree(run.root / "head", tree, symlinks=True)
        runner = runners.select(tree, jobs=settings.cargo_jobs, repo=repo, repos=settings.repos)
        plans = (runner.plan(tree, name) for name in PROBES) if runner else ()
        plan = next((p for p in plans if p is not None), None)
        if runner is None or plan is None:
            return
        ctx.agent.prefetch(place)
        until = time.monotonic() + settings.proof_secs
        for argv in [*plan.steps, *([plan.listing] if plan.listing else [])]:
            if (left := until - time.monotonic()) <= 0:
                break
            ctx.agent.execute(
                list(argv), work=place, cwd=tree, extra=runner.env(place), timeout=left
            )
    except errors.OPERATIONAL as error:
        log.info(f"entry probe ended early: {error}")
    finally:
        disk.remove_tree(place)


def stage(run: Run, patch: str, paths: Collection[str]) -> Path:
    """Returns the inputs of `review-entry`: the changed entry points at the head under `files/`,
    their diff and the repository's name."""
    inputs = verify.stage(run, NAME)
    head = (run.root / "head").resolve()
    for path in paths:
        source = head / path
        if source.is_file() and not source.is_symlink() and source.resolve().is_relative_to(head):
            (inputs / "files" / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, inputs / "files" / path)
    (inputs / "diff.patch").write_text(
        "".join(f.text for f in diff.files(patch) if set(f.names) & set(paths))
    )
    disk.write(inputs / "meta.json", {"repo": run.snapshot.repo, "entry_points": sorted(paths)})
    return inputs


def validate(value: Any, work: Path) -> Any:
    """Checks that each effect quotes the line of `files/` it names."""
    effects = value.get("effects") if isinstance(value, dict) else None
    if not isinstance(effects, list):
        raise errors.ContractError("result.json lists the effects under `effects`")
    files = (work / "files").resolve()
    for effect in effects:
        path, line = files / str(effect.get("path", "")), effect.get("line")
        lines = (
            text.git_lines(path.read_bytes())
            if path.resolve().is_relative_to(files) and path.is_file()
            else []
        )
        quote = str(effect.get("quote", "")).strip()
        if not isinstance(line, int) or not 1 <= line <= len(lines) or quote not in lines[line - 1]:
            raise errors.ContractError(
                f"the effect on {effect.get('path')}:{line} quotes no text of that line of files/"
            )
    return value


def host(target: str) -> str:
    """Returns the host a network effect names, lowercase."""
    return (
        urllib.parse.urlsplit(target if "://" in target else f"//{target}").hostname or ""
    ).lower()


def away(effect: Mapping[str, Any]) -> str:
    """Returns where an effect runs off the machine that builds the pull request: `ci` in a CI
    workflow, `builder` in a Nix derivation's build phases, or an empty string."""
    path = PurePosixPath(str(effect.get("path", "")))
    if path.parts[:2] == (".github", "workflows"):
        return "ci"
    return "builder" if effect.get("builder") is True and path.suffix == ".nix" else ""


def breach(effect: Mapping[str, Any], allowed: Collection[str]) -> str:
    """Returns why an effect is out of policy, or an empty string when it is in it."""
    target = str(effect.get("target") or "").strip()
    elsewhere = away(effect)
    match effect.get("kind"):
        case "network":
            reached = host(target) in allowed or elsewhere == "ci"
            return "" if reached else f"reaches {target or 'a host'} off the allowlist"
        case "write":
            inside = effect.get("inside") is True or bool(elsewhere)
            return "" if inside else f"writes {target or 'a path'} outside the tree and its build"
        case "process":
            program = PurePosixPath(target.split()[0]).name if target else ""
            built = program in TOOLS or bool(elsewhere)
            return "" if built else f"starts {target or 'a program'}"
        case "env":
            secret = not target or SECRET.search(target)
            return f"reads {target or 'a variable'}, which may hold a secret" if secret else ""
        case _:
            return f"hides what it does: {effect.get('detail', '')}"


def harmful(breach: Mapping[str, Any]) -> bool:
    """Returns whether a breach may do harm: any but a process, a write or a Nix derivation's host,
    and a process or a write only when it starts a shell or downloader or writes where keys and
    settings live."""
    target = str(breach.get("target") or "")
    match breach.get("kind"):
        case "network":
            return away(breach) != "builder"
        case "process":
            return bool(LOUD.search(target))
        case "write":
            return bool(SENSITIVE.search(target))
        case _:
            return True


def review(ctx: Context, run: Run, patch: str, guarded: guard.Guard) -> str:
    """Settles the entry points `guarded` names, records the decision and each breach in `RECORD`,
    and returns the reason the rule becomes, empty when it is released."""
    probe(ctx, run)
    paths = set(guarded.entry_points)
    value, _ = ctx.agent.run(
        stage(run, patch, paths),
        STAGE,
        prompts.message(STAGE, bot=ctx.config.identity.login),
        validate,
        with_references=False,
        schema=STAGE,
    )
    hosts = ctx.config.egress.hosts(coreconfig.COMMANDS)
    allowed = {egress.destination(entry)[0] for entry in hosts}
    breaches = [e | {"why": why} for e in value["effects"] if (why := breach(e, allowed))]
    targets = refused(run.root)
    tree = run.root / "head"
    hidden = [h for h in guarded.hidden if h.path in paths and not proofs.inert(h, tree)]
    released = not (breaches or targets or hidden)
    loud = targets or hidden or any(map(harmful, breaches))
    decision = "released" if released else "held" if loud else "watched"
    disk.write(
        run.root / RECORD,
        {
            "decision": decision,
            "effects": value["effects"],
            "breaches": breaches,
            "refused": targets,
            "hidden": [dataclasses.asdict(h) for h in hidden],
        },
    )
    becomes = {"released": "", "held": guard.ENTRY_EFFECT, "watched": guard.ENTRY_POLICY}
    return becomes[decision]

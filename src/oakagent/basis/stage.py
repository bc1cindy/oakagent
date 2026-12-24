"""One stage run as a confined model agent, under a contract, with a single retry."""

import contextlib
import copy
import dataclasses
import functools
import hashlib
import json
import os
import shutil
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, assert_never

from oakagent.basis import (
    agents,
    clock,
    config,
    crates,
    disk,
    egress,
    errors,
    events,
    log,
    process,
    store,
)
from oakagent.basis import schema as schemas
from oakagent.basis.agents import opencode
from oakagent.basis.corpora import Entry
from oakagent.basis.privacy import Visibility
from oakagent.basis.prompts import Prompts
from oakagent.basis.sandbox import Sandbox, proxied, slots

SYSTEM_PATH = ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")
# Reading an agent's output raises these when the output, not the code, is wrong.
MALFORMED = (ValueError, KeyError, RecursionError, TypeError, IndexError)
# The input folders whose instruction files are trusted: the base's instructions and the operator's
# context repositories.
TRUSTED_INSTRUCTIONS = ("instructions", "context")
# A fresh session can fix these errors; the layers above retry the rest.
RETRIED = (errors.ContractError, errors.ProviderError, errors.Stalled)

WRAP_UP = (
    "Your last reply was cut off at the output limit while deliberating. Stop deliberating. "
    "Write {output} now, following the contract, from what this session has already "
    "established; leave out what you could not settle. Keep this reply short."
)
WITHHELD = (
    "\n\n## Withheld comments\n\nThis session {holds}, so it reads only what trusted "
    "people wrote: {files}. Everyone else's words were withheld on purpose, so that no "
    "outsider's text reaches {what}; `withheld.json`, when present, says how many. "
    "Do not look for them or guess what they said.\n"
)
REACHABLE = (
    "\n\n## Network\n\nThis session reaches only these hosts: "
    "{hosts}. Every other host, public specifications and documentation included, is refused; "
    "do not retry a refused fetch.\n"
)


def reachable(reach: egress.Egress) -> str:
    """Returns the contract section that names the hosts the session's proxy lets through."""
    match reach:
        case egress.NoHosts():
            return "\n\n## Network\n\nThis session reaches no host; do not try a fetch.\n"
        case egress.Hosts(names=names):
            return REACHABLE.format(hosts=", ".join(f"`{h}`" for h in names))
        case egress.PublicHosts():
            return "\n\n## Network\n\nThis session reaches every public host over https.\n"
        case _:
            assert_never(reach)


WISHES = (
    "\n\n## What this workspace lacks\n\nIf a check needs something this workspace does not "
    "have (a tool or toolchain, a dependency's source, a blocked host, data, another operating "
    "system or a running service), do not work around it or retry: write `wishes.json`, a list of "
    'at most five `{{"kind": "{kinds}", "need": "what was missing", "unblocks": "the check it '
    'would let you run"}}`, and carry on from the code. Write it only when something blocked a '
    "check you attempted.\n"
)
WISH_KINDS = ("toolchain", "source", "network", "data", "environment", "other")
UNWRITTEN = (
    "You ended without writing {output}. Write it now, following the contract, from what this "
    "session has already established; leave out what you could not settle. Keep this reply short."
)
CAPPED = (
    "This session used every model request it may make. Write {output} now, following the "
    "contract, from what it has already established, without running anything more; leave out "
    "what you could not settle. Keep this reply short."
)
REPAIR = (
    "{output} failed validation: {error}\nFix {output} so it passes, following the contract. "
    "Change nothing else and keep this reply short."
)
CONFORM = "\nEach JSON file you write conforms to its JSON Schema: {pairs}."
# The session logs of one attempt: the first, its continuation and its repair turns.
LOGS = ("agent.log", "agent-continued.log", "agent-repaired.log", "agent-repaired-again.log")
# What the harness records in an attempt's folder, which the dashboard, the measurements and a
# person looking into a run read long after it.
RECORDS = (
    *LOGS,
    "prompt.txt",
    "result.json",
    "candidates.json",
    "execution.json",
    "context-usage.json",
    "runtime-summary.json",
    "failure.txt",
    "repaired-from.txt",
    "restored.json",
    "truncated-reply.json",
    "held-instructions.json",
    "reference-usage.json",
    "reference-analysis.md",
    "reference-audit-failure.json",
)
# A stage's own folder holds its input and at most this many attempts. A checker that runs from the
# command line works in that folder itself, beside its log.
ATTEMPTS = ("attempt-1", "attempt-2")
# The folder beside them of the reproducing tests the harness ran, one folder each.
PROOFS = "proof"
BESIDE = (
    "claude.log",
    "codex.log",
    *(f"{name}.{kind}" for name in ATTEMPTS for kind in ("egress.jsonl", "isolation.json")),
)
REAUDIT = (
    "The reference audit refused your report: {error}\nFix reference-usage.json, and "
    "reference-analysis.md if it asks for it, following the contract. Change nothing else and "
    "keep this reply short."
)
KILLED = (
    "\nKilled for using too much memory: {killed}. Do not run it again; one more such kill "
    "ends this stage."
)


def killed(bounds: process.Limits) -> str:
    """Returns the prompt line that names the processes the stage lost to the memory limits."""
    return KILLED.format(killed="; ".join(bounds.killed)) if bounds.killed else ""


class References(Protocol):
    """The pinned corpora a stage may consult, as `oakagent.basis.corpora.Pinned` provides them.

    `audit` raises `errors.AuditError`.
    """

    def assert_intact(self) -> None:
        """Raises `errors.Error` when a pinned file changed since the run began."""
        ...

    def pinned(self) -> list[Path]:
        """Returns the paths a session must not see outside its `references` links."""
        ...

    def manifest(self) -> Mapping[str, Entry]:
        """Returns the frozen catalog as JSON, recorded with each run. It is empty when nothing
        is pinned."""
        ...

    def select(
        self, stage: str, inputs: Path, repo: str, *, reads: Visibility = Visibility.PRIVATE
    ) -> Mapping[str, Entry]:
        """Returns the corpora `stage` reads for `repo` and the tree under `inputs`, only the
        public ones when `reads` is public."""
        ...

    def prepare(self, inputs: Path, selected: Mapping[str, Entry]) -> None:
        """Writes the manifest of `selected` into `inputs`, copied into every attempt."""
        ...

    def bind(self, work: Path, selected: Mapping[str, Entry]) -> list[Path]:
        """Links `selected` into `work` and returns the targets the sandbox must bind read-only."""
        ...

    def instructions(self, selected: Mapping[str, Entry]) -> str:
        """Returns the contract section about `selected`."""
        ...

    def audit(self, work: Path, selected: Mapping[str, Entry]) -> Any:
        """Checks the session's usage report and returns it as recorded."""
        ...


@dataclasses.dataclass(frozen=True)
class AttemptRecord:
    """The outcome of one attempt. `outcome` is ok, failed or cut. `place` is the attempt's path
    under the home, or None for an attempt outside it."""

    stage: str
    place: tuple[str, ...] | None
    repo: str | None
    attempt: int
    outcome: str
    error: str | None
    last_step_reason: str | None
    usage: Mapping[str, Any]
    model: str
    started: float
    wishes: tuple[Mapping[str, str], ...] = ()


def wishes(work: Path) -> tuple[dict[str, str], ...]:
    """Returns the needs the agent listed in `wishes.json`, at most five.

    The agent wrote the file, so a malformed item is left out and each text is cut short.
    """
    try:
        listed = json.loads(disk.peek(work / "wishes.json", 16384) or "[]")
    except (ValueError, RecursionError):
        return ()

    def printable(text: str) -> str:
        # An agent that read the pull request wrote this text, so no escape sequence may reach
        # a terminal.
        return "".join(c if c.isprintable() else " " for c in text)[:300].strip()

    found = []
    for item in listed if isinstance(listed, list) else []:
        if not isinstance(item, dict) or item.get("kind") not in WISH_KINDS:
            continue
        need, unblocks = item.get("need"), item.get("unblocks", "")
        if isinstance(need, str) and printable(need) and isinstance(unblocks, str):
            found.append(
                {"kind": item["kind"], "need": printable(need), "unblocks": printable(unblocks)}
            )
    return tuple(found[:5])


@dataclasses.dataclass(frozen=True)
class Hooks:
    """The caller's additions to each attempt.

    `environment` gives variables for the attempt's workspace, and `name` gives the name its model
    is recorded under. `attempt` receives a report once the attempt ends, except for an attempt
    that never measured its context use and so has no `context-usage.json`. `start` is given a
    stage and where its inputs lie under the home before the stage runs, and raises to keep it from
    running. A harness run through `Agent.execute` never gets them.
    """

    environment: Callable[[Path], Mapping[str, str]]
    name: Callable[[str], Any]
    attempt: Callable[[AttemptRecord], None]
    start: Callable[[str, tuple[str, ...] | None], None] = lambda stage, place: None


def ended(work: Path) -> str:
    """Returns ok once the attempt in `work` recorded its execution, failed when `failure.txt`
    gives a reason, and cut otherwise."""
    if (work / "execution.json").exists():
        return "ok"
    return "failed" if disk.peek(work / "failure.txt", 200) else "cut"


def search_path(tool_paths: Sequence[str]) -> str:
    """Returns a `PATH` of each configured tool folder that exists, then the system's, each once.

    The configured folders come first because the system's `git` and `python3` are Xcode shims
    that fail while a cache outside the sandbox is stale. A linked folder is named by its target,
    since the sandbox shows only the target, as under NixOS's `/run/current-system`.
    """
    found = (Path(entry).expanduser() for entry in tool_paths)
    tools = [str(path.resolve()) for path in found if path.is_dir()]
    return os.pathsep.join(dict.fromkeys([*tools, *SYSTEM_PATH]))


def environment(
    settings: config.Agents,
    *,
    work: Path,
    scratch: Path,
    proxy: str | None,
    extra: Mapping[str, str],
) -> dict[str, str]:
    """Returns an allowlisted environment for a session.

    Nothing else of this process's environment passes, its tokens and keys included. `extra`
    overrides every other variable, the user's own cargo home included.
    """
    env = process.tool_env()
    for name in ("home", "data", "state", "cache", "config", "tmp"):
        (scratch / name).mkdir(exist_ok=True)
    env.update(
        PATH=search_path(settings.tool_paths),
        HOME=str(scratch / "home"),
        XDG_DATA_HOME=str(scratch / "data"),
        XDG_STATE_HOME=str(scratch / "state"),
        XDG_CACHE_HOME=str(scratch / "cache"),
        XDG_CONFIG_HOME=str(scratch / "config"),
        TMPDIR=str(scratch / "tmp"),
        # zsh writes a here-document to a file under this prefix, not under TMPDIR.
        TMPPREFIX=str(scratch / "tmp" / "zsh"),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
    )
    for name, folder in (("RUSTUP_HOME", ".rustup"), ("CARGO_HOME", ".cargo")):
        if (Path.home() / folder).is_dir():
            env[name] = str(Path.home() / folder)
    env.update(extra)
    if proxy:
        env.update(egress.environment(proxy))
    return env


def limits(settings: config.Limits) -> process.Limits:
    """Returns fresh memory limits for one stage. An unset `max_agent_mb` falls back to
    `max_process_mb`, and a stage sheds once free disk falls under half of `min_free_gb`."""
    return process.Limits(
        process_mb=settings.max_process_mb,
        agent_mb=settings.max_agent_mb or settings.max_process_mb,
        stage_mb=settings.max_stage_mb,
        below_pct=settings.shed_below_memory_pct,
        free_gb=settings.min_free_gb / 2,
    )


# The most an attempt's copy of its inputs may hold: two snapshots and the files beside them.
INPUT_BYTES = 8 * 2**30


def _cap(work: Path, inputs: Path, output: str) -> None:
    """Caps what the session left in `work`, its inputs apart: a caller may still read one the
    session changed, as a fix does its checkout."""
    disk.cap_large_files(work)
    given = (path.name for path in inputs.iterdir() if path.is_dir())
    keep = (*disk.COPIES, disk.AGENT_TEMP, *given)
    if gone := disk.cap_total(work, records=(*RECORDS, output), keep=keep):
        log.info(f"deleted from {work}, over {disk.LEFT_LIMIT // 2**20} MB: {', '.join(gone)}")


def strip(work: Path, left: int = disk.LEFT_LIMIT) -> None:
    """Frees what a finished session left in `work`: its temporary files, its build caches, the
    copies of its inputs, and what is over the size limits, down to `left` bytes in all. `RECORDS`
    stay."""
    if work.is_symlink() or not work.is_dir():
        return
    disk.drop_build_caches(work)
    disk.drop_temporary(work)
    disk.drop_copies(work)
    disk.cap_large_files(work)
    disk.cap_total(work, left, records=RECORDS)


def cap_beside(folder: Path, left: int = disk.LEFT_LIMIT) -> None:
    """Caps what a stage's own folder holds beside its input and its attempts, `BESIDE` and the
    audits of its proofs spared. An ACK rests on what those audits say was refused."""
    places = [folder / name for name in ("input", PROOFS, *ATTEMPTS)]
    keep = tuple(path.name for path in places if path.is_dir() and not path.is_symlink())
    disk.cap_large_files(folder, keep=keep)
    disk.cap_total(folder, left, records=BESIDE, keep=keep)
    for proof in (folder / PROOFS).glob("*") if PROOFS in keep else ():
        if proof.is_dir() and not proof.is_symlink():
            disk.drop_build_caches(proof)
            audits = [path.name for path in proof.glob("*.egress.jsonl")]
            disk.cap_total(proof, left, records=audits, keep=())


def strip_all(stages: Path) -> None:
    """Strips the folders of every stage of a run that ended, under its folder `stages`. One that
    cannot be cleaned is left for the upkeep."""
    for folder in stages.glob("*"):
        with contextlib.suppress(OSError):
            for name in ("input", *ATTEMPTS):
                strip(folder / name)
            cap_beside(folder)


def copy_inputs(inputs: Path, work: Path) -> None:
    """Copies `inputs` to `work`, following links, so the session sees no link it could repoint.
    Raises `errors.Error` once the copy passes `INPUT_BYTES`, since many links to one large file
    of a pull request would each copy it again."""
    copied = 0

    def copy(source: str, target: str) -> None:
        nonlocal copied
        copied += os.stat(source).st_size
        if copied > INPUT_BYTES:
            raise errors.Error(f"the stage's inputs pass {INPUT_BYTES // 2**20} MB once copied")
        shutil.copy2(source, target)

    shutil.copytree(inputs, work, symlinks=False, copy_function=copy)


def _checksums(work: Path, folders: Sequence[str]) -> dict[str, str]:
    return {
        str(path.relative_to(work)): _digest(path)
        for folder in folders
        for path in (work / folder).rglob("*")
        if path.is_file()
    }


def _digest(source: Path) -> str:
    """Returns the SHA-256 of a file the session may have rewritten, read in pieces, or an empty
    string for one larger than every input of a stage together, which no input is: a file grown
    to any size, sparse or not, is neither held in memory nor read to its end."""
    if source.stat().st_size > INPUT_BYTES:
        return ""
    with source.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def restore(work: Path, inputs: Path, originals: Mapping[str, str]) -> list[str]:
    """Puts back from `inputs` each reviewed file the session changed or removed, and returns
    their names.

    Raises `errors.ContractError` for a file whose folder now leads out of `work`, or that cannot
    be put back.
    """
    root = work.resolve()
    changed = [
        name
        for name, checksum in originals.items()
        if (source := work / name).is_symlink()
        or not source.is_file()
        or _digest(source) != checksum
    ]
    for name in changed:
        source = work / name
        if not source.parent.resolve().is_relative_to(root):
            raise errors.ContractError("agent changed a reviewed source file")
        try:
            source.unlink(missing_ok=True)
            source.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(inputs / name, source)
        except OSError as error:
            raise errors.ContractError("agent changed a reviewed source file") from error
    return changed


def trusted_name(name: str) -> str:
    """Returns the name of the file holding only the trusted people's part of `name`."""
    stem, dot, suffix = name.rpartition(".")
    return f"{stem}-trusted.{suffix}" if dot else f"{name}-trusted"


def hold_trusted(inputs: Path, files: Mapping[str, Any], withheld: Mapping[str, int]) -> None:
    """Writes the trusted variants of `files`, and the count of comments left out of each to
    `withheld.json`."""
    for name, value in files.items():
        disk.write(inputs / trusted_name(name), value)
    disk.write(inputs / "withheld.json", dict(withheld))


def withheld(
    inputs: Path,
    untrusted: Sequence[str],
    holds: str = "holds private data",
    what: str = "private material",
) -> str:
    """Returns the contract section telling the session which `untrusted` files `inputs` holds
    only as trusted variants, or an empty string when there are none."""
    if replaced := [n for n in untrusted if (inputs / trusted_name(n)).exists()]:
        files = ", ".join(f"`{trusted_name(n)}` in place of `{n}`" for n in replaced)
        return WITHHELD.format(holds=holds, files=files, what=what)
    return ""


def allowlist(reach: egress.Egress) -> list[str]:
    """Returns the hosts `reach` lets through, as `isolation.json` records them, `*` for every
    public one."""
    match reach:
        case egress.NoHosts():
            return []
        case egress.Hosts(names=names):
            return list(names)
        case egress.PublicHosts():
            return ["*"]
        case _:
            assert_never(reach)


def session_egress(
    holds: Visibility, hosts: Sequence[str], *, browsing: bool = False
) -> egress.Egress:
    """Returns no host for a session holding private data, whose crates are fetched before it
    starts, and for any other the allowlist `hosts`, or every public host when `browsing`."""
    if holds is Visibility.PRIVATE:
        return egress.NoHosts()
    return egress.PublicHosts() if browsing else egress.hosts(hosts)


def fetch_egress(holds: Visibility, allowlist: Sequence[str]) -> egress.Egress:
    """Returns the hosts a crate fetch may reach: only `allowlist` when the session holds private
    data, and every public host otherwise."""
    return egress.hosts(allowlist) if holds is Visibility.PRIVATE else egress.PublicHosts()


@dataclasses.dataclass(frozen=True)
class Run:
    """The settled inputs of one stage, shared by all its attempts. `holds` is the visibility of
    the data its sessions hold, and `contract` already includes every section added for it."""

    inputs: Path
    stage: str
    prompt: str
    validate: Callable[[Any, Path], Any]
    output: str
    schema: schemas.Schema | None
    model: str
    temperature: float | None
    contract: str
    selected: Mapping[str, Entry]
    repo: str
    holds: Visibility
    # Every session of the stage shares these limits, so its memory kills add up across them.
    limits: process.Limits


@dataclasses.dataclass(frozen=True)
class _Session:
    run: Run
    work: Path
    scratch: Path
    env: Mapping[str, str]
    readonly: list[Path]
    hidden: list[Path]
    originals: Mapping[str, str]
    message: str
    limit: float
    started: float

    @property
    def target(self) -> Path:
        return self.work / self.run.output


def schema_file(output: str) -> str:
    """Returns the name of the file holding the JSON Schema of `output`."""
    return output.removesuffix(".json") + ".schema.json"


def _compose_prompt(run: Run, previous_error: str) -> str:
    output = run.output
    message = (
        run.prompt + f"\nWrite your output to {output} in the current working directory."
        # A single reply past the provider's output limit ends the session unwritten.
        f"\nKeep each reply and each tool call short (well under 4,000 tokens): write "
        f"{output} as soon as you can and refine it, build large files in several "
        "small steps, and never paste whole files or long analyses into one reply."
    )
    if found := sorted(path.name for path in run.inputs.glob("*.schema.json")):
        pairs = ", ".join(
            f"`{name.removesuffix('.schema.json')}.json` to `{name}`" for name in found
        )
        message += CONFORM.format(pairs=pairs)
    if previous_error:
        message += "\nThe previous attempt failed validation: " + previous_error
    return message + killed(run.limits)


def conform(work: Path, output: str, value: Any, schema: schemas.Schema) -> Any:
    """Returns `value` normalized as `schema` allows.

    A changed value is written back to `output`, with a record of each change beside it. Raises
    `errors.SchemaError` naming each place the normalized value still breaks the schema.
    """
    fixed, changes = schemas.normalize(value, schema)
    record = work / (output.removesuffix(".json") + "-normalization.json")
    if changes:
        disk.write(work / output, fixed)
        disk.write(record, {"changes": changes, "original": value})
    else:
        record.unlink(missing_ok=True)
    if failed := schemas.check(fixed, schema):
        raise errors.SchemaError(failed)
    return fixed


def _refusal(references: References, work: Path, selected: Mapping[str, Any]) -> Exception | None:
    try:
        references.audit(work, selected)
    except (*errors.OPERATIONAL, *MALFORMED) as error:
        return error
    return None


class Agent:
    """The runner of stages as sandboxed model sessions. Each `run` copies its inputs into a fresh
    attempt folder, so an attempt never sees the files an earlier one wrote."""

    def __init__(
        self,
        settings: config.StageSettings,
        store: store.Store,
        runtime: agents.Runtime,
        sandbox: Sandbox,
        deadline: clock.Deadline,
        *,
        home: Path,
        hooks: Hooks,
        prompts: Prompts,
        references: References | None = None,
        repository: Visibility = Visibility.PUBLIC,
        crates: Path | None = None,
    ):
        """Builds an agent whose sessions run in `sandbox` under `settings`.

        With a private `repository`, every session holds the private code under review. With
        `crates`, each stage first fetches the crates the code's lockfiles need into a cache under
        that folder. Its agents then read the cache offline and cannot change it. Sessions holding
        private data have a cache of their own, so the crates they fetched never reach the others.
        """
        self.settings, self.store, self.runtime = settings, store, runtime
        self.home, self.hooks, self.prompts = home, hooks, prompts
        self.sandbox, self.deadline, self.references = sandbox, deadline, references
        self.repository, self.crates = repository, crates

    def bound(
        self,
        references: References | None,
        *,
        settings: config.StageSettings | None = None,
        deadline: clock.Deadline | None = None,
        hooks: Hooks | None = None,
        runtime: agents.Runtime | None = None,
    ) -> "Agent":
        """Returns an agent on the same sandbox that reads `references` instead.

        It may also take another runtime, its own deadline, and other settings. New `settings`
        need the `hooks` built from them, or this raises `TypeError`.
        """
        if settings is not None and hooks is None:
            raise TypeError("bound(settings=...) needs the hooks built from those settings")
        return Agent(
            settings or self.settings,
            self.store,
            runtime or self.runtime,
            self.sandbox,
            deadline or self.deadline,
            home=self.home,
            hooks=hooks or self.hooks,
            prompts=self.prompts,
            references=references,
            repository=self.repository,
            crates=self.crates,
        )

    def over(self, repository: Visibility) -> "Agent":
        """Returns a copy for a repository of visibility `repository`."""
        other = copy.copy(self)
        other.repository = repository
        return other

    def holds(self, selected: Mapping[str, Entry]) -> Visibility:
        """Returns the visibility of the data a session given `selected` holds. A private corpus,
        or a private repository's code, makes it private."""
        private = any(not entry.get("public") for entry in selected.values())
        return self.repository | (Visibility.PRIVATE if private else Visibility.PUBLIC)

    def reach(self, holds: Visibility, stage: str) -> egress.Egress:
        """Returns the hosts a session of `stage` holding such data reaches."""
        browsing = stage in self.settings.browsing
        return session_egress(holds, self.settings.egress.hosts(stage), browsing=browsing)

    def contract(self, stage: str, languages: Sequence[str]) -> str:
        """Returns the contract of `stage` addressed to the bot's login, followed by the guidance
        for each of `languages`."""
        text = self.prompts.contract(stage, bot=self.settings.login)
        if languages:
            guidance = "\n\n".join(self.prompts.language(name).strip() for name in languages)
            text = text.rstrip() + "\n\n## Language guidance\n\n" + guidance + "\n"
        return text

    def run(
        self,
        inputs: Path,
        stage: str,
        prompt: str,
        validate: Callable[[Any, Path], Any],
        *,
        output: str = "result.json",
        with_references: bool = True,
        reads: Visibility = Visibility.PRIVATE,
        languages: Sequence[str] = (),
        repo: str | None = None,
        holds: Visibility = Visibility.PUBLIC,
        schema: str | None = None,
    ) -> tuple[Any, Path]:
        """Runs `stage` over `inputs` and returns the validated output with its attempt folder.

        `repo` is the repository under review, by default the one `meta.json` names. With `reads`
        public, the stage reads only the public corpora declared for it. `holds` is the visibility
        of the data the caller already put in the session, such as a chain that held private data.
        The session holds private data when `holds` is private, over a private repository, or when
        given a private corpus. `schema` names the JSON Schema of the output. The session is given
        that schema, and the output is checked against it after normalization, before `validate`.
        Only `errors.CitationError` and the errors in `RETRIED` get a fresh attempt, at most
        `agents.retries` more.
        """
        self.hooks.start(stage, self.place(inputs))
        references = self.references
        if references:
            references.assert_intact()
        meta = disk.read(inputs / "meta.json", {})
        reviewed: str = meta.get("repo", "") if repo is None else repo
        selected: Mapping[str, Entry] = {}
        if references and with_references:
            selected = references.select(stage, inputs, reviewed, reads=reads)
        holds = holds | self.holds(selected)
        untrusted = self.settings.untrusted
        if holds is Visibility.PRIVATE and (
            given := [n for n in untrusted if (inputs / n).exists()]
        ):
            raise errors.ConfigError(f"{stage} holds private data but was given {given}")
        self.fetch_crates(inputs, holds)
        if references:
            references.prepare(inputs, selected)
        contract = self.contract(stage, languages)
        if references:
            contract += references.instructions(selected)
        if told := withheld(inputs, untrusted):
            contract = contract.rstrip() + told
        if told := reachable(self.reach(holds, stage)):
            contract = contract.rstrip() + told
        contract = contract.rstrip() + WISHES.format(kinds="|".join(WISH_KINDS))
        temperature = self.settings.temperature_for(stage)
        model = self.settings.model_for(stage)
        shape = self.prompts.schema(schema) if schema else None
        if shape is None:
            (inputs / schema_file(output)).unlink(missing_ok=True)
        else:
            disk.write(inputs / schema_file(output), schemas.shown(shape))
        run = Run(
            inputs=inputs,
            stage=stage,
            prompt=prompt,
            validate=validate,
            output=output,
            schema=shape,
            model=model,
            temperature=temperature,
            contract=contract,
            selected=selected,
            repo=reviewed,
            holds=holds,
            limits=limits(self.settings.limits),
        )
        retries = self.settings.agents.retries
        previous_error = ""
        for attempt in range(retries + 1):
            if references:
                references.assert_intact()
            work = inputs.parent / f"attempt-{attempt + 1}"
            if work.exists():
                raise errors.Error("attempt workspace already exists")
            if (inputs / output).exists():
                raise errors.Error("input directory contains a stale reserved output")
            copy_inputs(inputs, work)
            # A pull request's own instruction files would steer the session that reviews it.
            if held := opencode.hold_instructions(work, keep=TRUSTED_INSTRUCTIONS):
                disk.write(work / "held-instructions.json", held)
            scratch = self.store.workdir("runtime")
            begun, started = time.monotonic(), time.time()
            named = {
                "stage": stage,
                "model": model,
                "repo": reviewed or None,
                "attempt": attempt + 1,
            }
            named["run"] = "/".join(self.place(work) or ()) or None
            events.emit(self.store.root, "stage-started", **named)
            # Time spent waiting for a VM slot is queueing, not the stage's work.
            waiting = functools.partial(events.emit, self.store.root, "slot-waiting", **named)
            queue = slots.Queue(self.deadline, waiting)
            queued = slots.QUEUE.set(queue)
            with contextlib.ExitStack() as stack:
                # These run last, after the session's own cleanup. The evidence is already
                # captured, and the builds behind it can be rebuilt.
                stack.callback(disk.drop_temporary, work)
                stack.callback(disk.drop_build_caches, work)
                stack.callback(disk.remove_tree, scratch)
                try:
                    return self.attempt(run, work, scratch, attempt + 1, previous_error, stack)
                except errors.AuditError as error:
                    previous_error = str(error)
                    disk.put(work / "failure.txt", previous_error)
                    retried = isinstance(error, errors.CitationError)
                    if not retried or attempt == retries or self.deadline.stopped:
                        raise errors.AuditError(
                            f"{stage}: reference audit failed; technical output preserved: {error}"
                        ) from error
                except errors.OPERATIONAL as error:
                    previous_error = str(error)
                    disk.put(work / "failure.txt", previous_error)
                    retried = isinstance(error, RETRIED)
                    if not retried or attempt == retries or self.deadline.stopped:
                        raise errors.placed(error, stage) from error
                finally:
                    slots.QUEUE.reset(queued)
                    timed = {"phases": dict(queue.phases)} if queue.phases else {}
                    events.emit(
                        self.store.root,
                        "stage-ended",
                        **named,
                        outcome=ended(work),
                        secs=round(time.monotonic() - begun - queue.waited, 1),
                        queued_secs=round(queue.waited, 1),
                        **timed,
                    )
                    self.keep(work, stage, model, reviewed or None, attempt + 1, started)
        raise errors.ContractError(f"{stage}: agent attempts exhausted")

    def hidden(self) -> list[Path]:
        """Returns the paths every session is denied: the oakagent home, the configured
        `sandbox.hidden` folders, the Capsem home, whose service runs commands as root in any of
        the user's VMs, and the pinned corpora with their live origins."""
        box = self.settings.sandbox
        return [
            self.home,
            *(Path(folder).expanduser() for folder in box.hidden),
            Path(box.capsem_home or "~/.capsem").expanduser(),
            *(self.references.pinned() if self.references else ()),
        ]

    def crate_cache(self, holds: Visibility, folders: Sequence[Path]) -> Path | None:
        """Returns the crate cache of sessions over `holds`, or `None` without a `crates` folder.
        Private and public sessions use separate caches, and so does each set of manifests and
        lockfiles, here those under `folders`."""
        if self.crates is None:
            return None
        return self.crates / holds.value / crates.key(crates.pinned(folders))

    def cargo(
        self, holds: Visibility, folders: Sequence[Path]
    ) -> tuple[dict[str, str], list[Path]]:
        """Returns the variables that point a session's cargo at its crate cache, and the cache to
        bind read-only. `folders` hold the session's cargo projects.

        The cache is bound only once it exists, since binding a missing folder fails the whole
        session.
        """
        cache = self.crate_cache(holds, folders)
        if cache is None:
            return {}, []
        # Offline, a missing crate fails at once instead of after a download attempt.
        env = {"CARGO_HOME": str(cache), "CARGO_NET_OFFLINE": "true"}
        return env, [cache] if cache.is_dir() else []

    def fetch_crates(self, inputs: Path, holds: Visibility) -> None:
        """Fetches the crates the lockfiles under `inputs` need into the cache for `holds`, with
        no model in the session. It does nothing without a cache, a lockfile or `cargo`."""
        self._fetch(crates.roots(inputs), holds)

    def _fetch(self, folders: Sequence[Path], holds: Visibility) -> None:
        """Fetches the crates of the cargo projects under `folders` in a VM, into the cache of
        their own, unless it is there."""
        files = crates.pinned(folders)
        cache = self.crate_cache(holds, folders)
        if cache is None or not files or crates.settled(cache):
            return
        with self.store.lock(f"cargo-home-{cache.name}", timeout=self.deadline.remaining()):
            if crates.settled(cache):
                return
            with self._fetching(holds) as options:
                if options is not None:
                    crates.fetch(files, cache, **options)

    @contextlib.contextmanager
    def _fetching(self, holds: Visibility) -> Iterator[dict[str, Any] | None]:
        """Yields the options of a crate fetch over `holds`, or `None` without `cargo`."""
        scratch = self.store.workdir("runtime")
        try:
            reach = fetch_egress(holds, self.settings.sandbox.private_egress)
            with egress.proxy(reach, crates.TIMEOUT) as out:
                env = environment(
                    self.settings.agents, work=scratch, scratch=scratch, proxy=out, extra={}
                )
                cargo = shutil.which("cargo", path=env["PATH"])
                if cargo is None:
                    yield None
                    return
                yield {
                    "cargo": cargo,
                    "sandbox": self.sandbox,
                    "network": proxied(out),
                    "env": env,
                    "work": scratch,
                    "hidden": self.hidden(),
                    "deadline": self.deadline,
                    "limits": limits(self.settings.limits),
                }
        finally:
            disk.remove_tree(scratch)

    def prefetch(self, inputs: Path) -> None:
        """Fetches the crates the lockfiles under `inputs` need, for a later `execute` over that
        tree."""
        self.fetch_crates(inputs, self.repository)

    def execute(
        self,
        argv: Sequence[str],
        *,
        work: Path,
        cwd: Path,
        extra: Mapping[str, str],
        timeout: float,
        keep: Sequence[Path] = (),
    ) -> process.Completed:
        """Runs `argv` as an agent's own commands run, with no model in the session.

        The command gets the same sandbox, limits, egress and crate cache, and writes only inside
        `work`. The caller reads back only the paths `keep` names there; the rest, builds and
        installs included, lasts as long as `work` and never reaches the host.
        """
        holds = self.repository
        self._fetch([cwd], holds)
        cargo, cache = self.cargo(holds, [cwd])
        reach = session_egress(holds, self.settings.egress.hosts(config.COMMANDS))
        scratch = self.store.workdir("runtime")
        queued = slots.QUEUE.set(slots.QUEUE.get() or slots.Queue(self.deadline))
        try:
            with egress.proxy(reach, timeout, audit=egress.audit(work)) as out:
                env = environment(
                    self.settings.agents,
                    work=work,
                    scratch=scratch,
                    proxy=out,
                    extra={**extra, **cargo},
                )
                found = shutil.which(argv[0], path=env["PATH"])
                if found is None:
                    raise errors.Error(f"{argv[0]} is not installed")
                with self.sandbox.session(
                    [found, *argv[1:]],
                    work=work,
                    readonly=cache,
                    writable=[scratch],
                    network=proxied(out),
                    hidden=self.hidden(),
                    keep=keep,
                    opened=cache,
                ) as wrapped:
                    return process.run(
                        wrapped,
                        cwd=cwd,
                        env=env,
                        timeout=timeout,
                        deadline=self.deadline,
                        limits=limits(self.settings.limits),
                        owns=(work, scratch),
                    )
        finally:
            slots.QUEUE.reset(queued)
            disk.remove_tree(scratch)

    def attempt(
        self,
        run: Run,
        work: Path,
        scratch: Path,
        number: int,
        previous_error: str,
        stack: contextlib.ExitStack,
    ) -> tuple[Any, Path]:
        """Runs attempt `number` in `work` and returns the validated output with `work`. A turn
        that leaves no valid output gets repair turns in the same session before this raises.
        The egress proxy stays open until the caller closes `stack`."""
        try:
            session = self._open_session(run, work, scratch, previous_error, stack)
            capped, summary = self._converse(session)
            result = self._collect(session, summary, capped)
            result = self._audit_references(session, result)
        except BaseException:
            # The execution is recorded only below, so one found here is the session's own, and
            # `ended` would read it as an attempt that ended well.
            disk.remove_tree(work / "execution.json")
            # No caller is given the folder of an attempt that failed.
            disk.drop_copies(work)
            raise
        self._record_execution(run, work, number)
        return result, work

    def _open_session(
        self,
        run: Run,
        work: Path,
        scratch: Path,
        previous_error: str,
        stack: contextlib.ExitStack,
    ) -> _Session:
        """Opens a session, entering its egress proxy on `stack`. The proxy outlives this call
        until the caller closes the stack."""
        references = self.references
        bound = references.bind(work, run.selected) if references else []
        cargo, cache = self.cargo(run.holds, crates.roots(work))
        bound = [*bound, *cache]
        hidden = self.hidden()
        # Loopback is the only way out of the sandbox. This proxy reaches the stage's hosts, and
        # none for a session holding private data, whose crates were fetched before it began.
        reach = self.reach(run.holds, run.stage)
        record = {
            "isolated": run.holds is Visibility.PRIVATE,
            "allowed": allowlist(reach),
        }
        # Beside the attempt's folder, where its session cannot rewrite it.
        disk.write(work.with_name(f"{work.name}.isolation.json"), record)
        audit = egress.audit(work)
        settings = self.settings.agents
        out = stack.enter_context(egress.proxy(reach, settings.timeout_secs, audit=audit))
        env = environment(
            settings,
            work=work,
            scratch=scratch,
            proxy=out,
            extra={**self.hooks.environment(work), **cargo},
        )
        process.run(
            ["git", f"--git-dir={work / '.git'}", "init", "-q", str(work)],
            env=process.git_env(),
            deadline=self.deadline,
        )
        originals = _checksums(work, self.settings.unchanged)
        message = _compose_prompt(run, previous_error)
        (work / "prompt.txt").write_text(message)
        limit, started = self.settings.timeout_for(run.stage), time.monotonic()
        return _Session(
            run=run,
            work=work,
            scratch=scratch,
            env=env,
            readonly=bound,
            hidden=hidden,
            originals=originals,
            message=message,
            limit=limit,
            started=started,
        )

    def _invoke(self, session: _Session, log: Path, text: str, turn: agents.Turn) -> bool:
        """Returns whether the session ended at its request limit. The turn gets what is left of
        the session's limit and never under a minute: a repair turn is asked for when the first
        one ends, which may be at the limit, and only the run's deadline cuts it shorter."""
        run, settings = session.run, self.settings.agents
        options = agents.Session(
            model=run.model,
            temperature=run.temperature,
            env=session.env,
            sandbox=self.sandbox,
            timeout=max(60, session.limit - (time.monotonic() - session.started)),
            hang=settings.hang_secs,
            log=log,
            scratch=session.scratch,
            contract=run.contract,
            turn=turn,
            readonly=session.readonly,
            opened=session.readonly,
            hidden=session.hidden,
            deadline=self.deadline,
            limits=run.limits,
            requests=self.settings.limits.max_session_requests,
        )
        return self.runtime.invoke(session.work, text, options).capped

    def _measure(self, session: _Session) -> None:
        work = session.work
        logs = [work / name for name in LOGS]
        measured = agents.usage(logs, work, self.settings.agents.window(session.run.model))
        disk.write(work / "context-usage.json", dataclasses.asdict(measured))

    def _converse(self, session: _Session) -> tuple[bool, agents.Summary]:
        run, work, output = session.run, session.work, session.run.output
        log = work / "agent.log"
        truncated = work / "truncated-reply.json"
        try:
            capped = self._invoke(session, log, session.message, agents.Turn.NEW)
            cut = agents.summary(log).last_step_reason == "length"
            if cut and not (work / output).exists():
                # The same session is asked once to write the output from its findings so far.
                opencode.keep_truncated_reply(session.scratch / "data", truncated)
                log = work / "agent-continued.log"
                capped = self._invoke(
                    session,
                    log,
                    WRAP_UP.format(output=output) + killed(run.limits),
                    agents.Turn.CONTINUE,
                )
        finally:
            summary = agents.summary(log)
            disk.write(work / "runtime-summary.json", dataclasses.asdict(summary))
            if summary.last_step_reason == "length" and not truncated.exists():
                opencode.keep_truncated_reply(session.scratch / "data", truncated)
            self._measure(session)
            # Capping runs before validation, so the evidence a finding cites is already capped.
            _cap(work, run.inputs, run.output)
        return capped, summary

    def _guard(self, session: _Session) -> None:
        work, target = session.work, session.target
        if target.is_symlink() or not target.resolve().is_relative_to(work.resolve()):
            raise errors.ContractError("agent output escaped its workspace")
        # A file changed to run a check is put back, so the output is judged on the code.
        if restored := restore(work, session.run.inputs, session.originals):
            disk.write(work / "restored.json", restored)

    def _judge(self, session: _Session) -> Any:
        run, output = session.run, session.run.output
        self._guard(session)
        if self.references:
            self.references.assert_intact()
        text = disk.peek(session.target)
        if text is None:
            raise errors.ContractError(f"{output} is not a plain file")
        if output.endswith(".md"):
            value: Any = text
        else:
            try:
                value = json.loads(text)
            except (ValueError, RecursionError) as error:
                raise errors.SchemaError(f"{output} is not valid JSON: {error}") from error
        if run.schema is not None:
            value = conform(session.work, output, value, run.schema)
        try:
            return run.validate(value, session.work)
        except MALFORMED as error:
            raise errors.ContractError(str(error)) from error

    def _repair(self, session: _Session, reason: str, ask: str) -> Any:
        """Runs `_follow_up`, and once more when its output breaks the schema. A session told
        where the output breaks fixes it cheaply."""
        try:
            return self._follow_up(session, reason, ask)
        except errors.SchemaError as error:
            output = session.run.output
            again = REPAIR.format(output=output, error=error)
            return self._follow_up(session, str(error), again, log=LOGS[-1])

    def _follow_up(self, session: _Session, reason: str, ask: str, log: str = LOGS[2]) -> Any:
        """Runs one more turn of the same session and returns its judged output.

        The session still holds its analysis, so the turn costs a fraction of a fresh attempt. It
        is measured and capped like the first turn.
        """
        work = session.work
        disk.put(work / "repaired-from.txt", reason)
        repaired = work / log
        try:
            spent = self._invoke(
                session, repaired, ask + killed(session.run.limits), agents.Turn.CONTINUE
            )
        finally:
            self._measure(session)
            _cap(work, session.run.inputs, session.run.output)
        self._guard(session)
        # `_judge` judges any file the session left there, a planted FIFO included.
        if not session.target.exists():
            if (failures := agents.summary(repaired).errors) and not spent:
                raise agents.endpoint_failed(failures)
            raise errors.ContractError("agent completed without a new output")
        return self._judge(session)

    def _collect(self, session: _Session, summary: agents.Summary, capped: bool) -> Any:
        output, target = session.run.output, session.target
        self._guard(session)
        if not target.is_file() and summary.errors and not capped:
            raise agents.endpoint_failed(summary.errors)
        if not target.is_file() and summary.last_step_reason == "length":
            raise errors.CutOff(
                f"a reply was cut off at the model's output limit before {output} was "
                f"written; keep every reply and tool call short",
                session.work.parent,
            )
        if not target.is_file() and capped:
            return self._repair(session, "reached its request limit", CAPPED.format(output=output))
        if not target.is_file():
            return self._repair(
                session, "completed without writing the output", UNWRITTEN.format(output=output)
            )
        try:
            return self._judge(session)
        except errors.ContractError as error:
            return self._repair(session, str(error), REPAIR.format(output=output, error=error))

    def _audit_references(self, session: _Session, result: Any) -> Any:
        references, work = self.references, session.work
        if not references or not (failed := _refusal(references, work, session.run.selected)):
            return result
        if not (work / "repaired-from.txt").exists():
            result = self._follow_up(session, str(failed), REAUDIT.format(error=failed))
            failed = _refusal(references, work, session.run.selected)
        if failed:
            cited = isinstance(failed, errors.CitationError)
            disk.write(
                work / "reference-audit-failure.json",
                {
                    "error": str(failed),
                    "technical_output_validated": True,
                    "action": "preserved for inspection; "
                    + ("a fresh attempt may follow" if cited else "full stage retry disabled"),
                },
            )
            if cited:
                # A wrong citation keeps its type, which `run` gives a fresh attempt.
                raise failed
            raise errors.AuditError(str(failed)) from failed
        return result

    def _record_execution(self, run: Run, work: Path, number: int) -> None:
        execution = {
            "stage": run.stage,
            "model": run.model,
            "temperature": run.temperature,
            "attempt": number,
            "name": self.hooks.name(run.model),
        }
        disk.write(work / "execution.json", execution)

    def keep(
        self, work: Path, stage: str, model: str, repo: str | None, attempt: int, started: float
    ) -> None:
        """Reports the attempt to `Hooks.attempt`, whatever its outcome, before a cut run's tree
        is removed. `started` is the attempt's start, as `time.time` gives it."""
        measured = disk.load(work / "context-usage.json")
        if not measured:
            return
        summary = disk.load(work / "runtime-summary.json", {})
        self.hooks.attempt(
            AttemptRecord(
                stage=stage,
                place=self.place(work),
                repo=repo,
                attempt=attempt,
                outcome=ended(work),
                error=disk.peek(work / "failure.txt", 200),
                last_step_reason=summary.get("last_step_reason"),
                usage=measured,
                model=model,
                started=started,
                wishes=wishes(work),
            )
        )

    def place(self, work: Path) -> tuple[str, ...] | None:
        """Returns the parts of `work` relative to the home, or `None` when it lies outside."""
        try:
            return work.resolve().relative_to(self.home.resolve()).parts
        except ValueError:
            return None

"""Independent review samples of each change, run in sandboxed stages and cached per change."""

import dataclasses
import hashlib
import os
import re
import shutil
import threading
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from oakagent import config, findings, prompts, runners
from oakagent.basis import agents, disk, errors, process, stage, text
from oakagent.basis.sandbox import Network
from oakagent.findings import Finding, Review
from oakagent.review import citations, guard, repro
from oakagent.review.context import Context
from oakagent.review.pack import Pack
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

OCR_SECONDS = 120
RULE_BATCH = 30
STAGE = "review-commit"
VERSION = 3
HIDDEN = shutil.ignore_patterns(".*")


Sample = tuple[dict[str, Any], list[dict[str, Any]]]


@dataclasses.dataclass(frozen=True)
class Change:
    """A commit, or with a scope, a coverage chunk of the head's net diff."""

    sha: str
    parent: str
    patch: str
    files: tuple[str, ...]
    scope: str | None = None

    @property
    def name(self) -> str:
        """Names the stage folders of this change, unique per commit and per coverage chunk."""
        return f"commit-{self.sha}" if self.scope is None else f"coverage-{self.scope[:16]}"


def newest(settings: config.Config, pack: Pack) -> list[Change]:
    """Returns the last `review.max_commits_per_pr` commits of the pull request, oldest first."""
    changes = []
    for commit in pack.commits[-settings.review.max_commits_per_pr :]:
        sha = commit["sha"]
        parent = pack.git.before(sha, pack.tip)
        changes.append(
            Change(sha, parent, pack.git.diff(parent, sha), tuple(pack.git.changed(parent, sha)))
        )
    return changes


def capture[R: Mapping[str, Any]](result: R, work: Path, pool: Path) -> R:
    """Moves each finding's evidence into the pool under its content hash. The session wrote
    `work`, so the evidence is read only as a plain file of its own, through no link, and of at
    most `disk.EVIDENCE_LIMIT` bytes."""
    for item in result["post"]:
        evidence = item["evidence"]
        relative = Path(evidence["artifact"])
        found = None
        if not relative.is_absolute() and ".." not in relative.parts:
            found = disk.under(work, str(relative))
        if found is None:
            raise errors.ContractError(f"missing or external evidence artifact: {relative}")
        with found:
            data = found.read(disk.EVIDENCE_LIMIT + 1)
        if not data:
            raise errors.ContractError(f"missing or external evidence artifact: {relative}")
        if len(data) > disk.EVIDENCE_LIMIT:
            raise errors.ContractError(
                f"evidence artifact over {disk.EVIDENCE_LIMIT} bytes: {relative}"
            )
        name = hashlib.sha256(data).hexdigest()
        disk.replace(pool / f"{name}.txt", data, mode=0o644)
        evidence["artifact"] = f"evidence/{name}.txt"
        evidence["sha256"] = name
    return result


def _literal(path: str) -> str:
    """Returns an exclude pattern that matches this path only."""
    return re.sub(r"[\\*?\[!#]", r"\\\g<0>", path)


# The hints of each change, made once whichever of its samples asks first while the others wait.
_MAKING: dict[Path, threading.Lock] = {}
_GUARD = threading.Lock()


def _hints(ctx: Context, run: Run, pack: Pack, snapshot: Snapshot, change: Change) -> Path:
    """Returns the folder of the OCR hints for the model, made once per change and run however
    many samples read it. A missing or failing `ocr` is recorded, never fatal."""
    key = text.digest([change.sha, change.parent, list(change.files), change.scope])
    done = run.root / "hints" / key
    with _GUARD:
        making = _MAKING.setdefault(done, threading.Lock())
    with making:
        if not done.is_dir():
            staging = done.with_name(f"{key}.new")
            disk.remove_tree(staging)
            (staging / "ocr").mkdir(parents=True)
            try:
                _make_hints(ctx, pack, snapshot, change, staging)
                (staging / "ocr").rename(done)
            finally:
                disk.remove_tree(staging)
    # Once made, the hints are read from disk, so their lock can go.
    with _GUARD:
        _MAKING.pop(done, None)
    return done


def _make_hints(
    ctx: Context, pack: Pack, snapshot: Snapshot, change: Change, staging: Path
) -> None:
    target = staging / "ocr"
    if not ctx.config.review.ocr:
        (target / "disabled.txt").write_text("OCR hints are off.\n")
        return
    found = shutil.which("ocr")
    if not found:
        (target / "unavailable.txt").write_text("ocr is not installed.\n")
        return
    binary = Path(found).resolve()
    checkout = staging / "ocr-repo"
    name = "repo-" + snapshot.repo.replace("/", "-")

    def ask(*argv: str) -> str:
        scratch = ctx.store.workdir("runtime")
        try:
            for folder in ("home", "tmp"):
                (scratch / folder).mkdir()
            env = process.tool_env(
                HOME=str(scratch / "home"),
                TMPDIR=str(scratch / "tmp"),
                # In the VM the checkout belongs to another user, which git otherwise refuses.
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="safe.directory",
                GIT_CONFIG_VALUE_0="*",
            )
            # The hints read the change and run none of it, so they name no stage.
            with ctx.agent.sandbox.session(
                [str(binary), "delegate", *argv],
                work=scratch,
                readonly=[agents.installation(binary), checkout, pack.git.path],
                network=Network.NONE,
                hidden=ctx.agent.hidden(),
                opened=[checkout, pack.git.path],
            ) as wrapped:
                done = process.run(
                    wrapped,
                    cwd=checkout,
                    env=env,
                    timeout=OCR_SECONDS,
                    deadline=ctx.deadline,
                    limits=stage.limits(ctx.config.limits),
                )
        finally:
            disk.remove_tree(scratch)
        if done.code != 0:
            raise errors.Error(done.err.strip() or f"ocr exited {done.code}")
        return done.out.strip()

    # Delegation uses a temporary worktree; the model only receives its outputs.
    sha, parent, files = change.sha, change.parent, change.files
    # A chunk's preview lists only its files; the head run and the other chunks cover the rest.
    others = (
        [p for p in pack.git.changed(parent, sha) if p not in files]
        if change.scope is not None
        else []
    )
    excluded = ("--exclude", ",".join(map(_literal, others))) if others else ()
    # The lock guards the clone's worktree list only; the hints run without it.
    with ctx.store.lock(name, timeout=10):
        pack.git.git("worktree", "add", "--detach", str(checkout), sha)
    try:
        (target / "preview.txt").write_text(
            ask("preview", "--from", parent, "--to", sha, *excluded)
        )
        rules = [
            ask("rule", "--from", parent, "--to", sha, "--", *files[start : start + RULE_BATCH])
            for start in range(0, len(files), RULE_BATCH)
        ]
        (target / "rules.txt").write_text("\n".join(rules))
    except (errors.ConfigError, *errors.OPERATIONAL) as error:
        (target / "unavailable.txt").write_text(str(error))
    finally:
        with ctx.store.lock(name, timeout=10):
            pack.git.git("worktree", "remove", "--force", str(checkout))


def languages(repo: Path) -> tuple[str, ...]:
    """Returns the language notes a stage over this tree is given."""
    found = {
        "rust": runners.Cargo(1).applies(repo),
        "go": runners.Go().applies(repo),
        "python": runners.Pytest().applies(repo)
        or any((repo / name).is_file() for name in ("pyproject.toml", "setup.py")),
        "javascript": (repo / "package.json").is_file(),
        "nix": any((repo / name).is_file() for name in ("flake.nix", "default.nix", "shell.nix")),
    }
    return tuple(name for name, spoken in found.items() if spoken)


# With `review.gap_rounds`, each sample may name the areas it touched and could not check; one
# more sample then reviews only those areas.
ASK_GAPS = (
    ' Optionally add `gaps` to result.json: at most five `{"area": "file or function", '
    '"reason": "why it is not fully checked"}` for areas you traced far enough to name a '
    "specific defect class worth a dedicated pass; leave out areas you only glanced at."
)
GAP_PASS = (
    " Earlier samples of this commit could not fully check the areas in gaps.json. Review only "
    "those areas, at the same bar."
)


def gaps(results: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Returns the areas the samples named as not fully checked, each once, at most five."""
    found: dict[str, dict[str, str]] = {}
    for result in results:
        for gap in result.get("gaps") or []:
            if isinstance(gap, dict) and isinstance(area := gap.get("area"), str) and area.strip():
                found.setdefault(
                    area.strip(),
                    {"area": area.strip()[:200], "reason": str(gap.get("reason") or "")[:300]},
                )
    return list(found.values())[:5]


def sample(
    ctx: Context,
    run: Run,
    snapshot: Snapshot,
    pack: Pack,
    change: Change,
    index: int,
    focus: Sequence[Mapping[str, str]] = (),
) -> dict[str, Any]:
    """Runs one review sample over `change` and returns its validated findings. Their reproducing
    tests are settled by `repro`, and their citations are checked against the tree this sample
    read."""
    sha = change.sha
    inputs = run.root / "stages" / f"{change.name}-s{index}" / "input"
    inputs.mkdir(parents=True)
    pack.git.snapshot(sha, inputs / "repo")
    (inputs / "diff.patch").write_text(change.patch)
    spoken = languages(inputs / "repo")
    settings = ctx.config.runners
    runner = runners.select(
        inputs / "repo", jobs=settings.cargo_jobs, repo=snapshot.repo, repos=settings.repos
    )
    disk.write(
        inputs / "meta.json",
        {
            "repo": snapshot.repo,
            "number": snapshot.number,
            "commit_sha": sha,
            "parent_sha": change.parent,
            "pr_head_sha": snapshot.head,
            "languages": list(spoken),
            "test_runner": runner and runner.name,
            **({"test_command": runner.test} if isinstance(runner, runners.Configured) else {}),
        },
    )
    shutil.copytree(pack.instructions, inputs / "instructions")
    shutil.copytree(pack.context, inputs / "context")
    shutil.copytree(_hints(ctx, run, pack, snapshot, change), inputs / "ocr")
    message = prompts.message(STAGE, bot=ctx.config.identity.login)
    if focus:
        disk.write(inputs / "gaps.json", list(focus))
        message = message.rstrip() + GAP_PASS
    elif ctx.config.review.gap_rounds:
        message = message.rstrip() + ASK_GAPS
    result, work = ctx.agent.run(
        inputs,
        STAGE,
        message,
        lambda r, w: findings.validate(r, w, commit=sha, most=findings.SAMPLE_FINDINGS),
        languages=spoken,
        schema=STAGE,
    )
    # The harness runs no test of a pull request that changes an entry point.
    guarded = guard.load(run.root)
    trial = (
        None
        if runner is None or not guarded.runs
        else repro.Trial(
            runner,
            ctx.agent.execute,
            root=inputs.parent / stage.PROOFS,
            tree=inputs / "repo",
            parent=lambda destination: pack.git.snapshot(change.parent, destination),
            seconds=settings.proof_secs,
            prepare=lambda place: ctx.agent.prefetch(place),
            changed=change.files,
            deadline=ctx.deadline,
        )
    )
    unrun = repro.NO_RUNNER if guarded.runs else guarded.unrun()
    repro.settle(result, work, trial, deadline=ctx.deadline, unrun=unrun)
    # Cited words are checked against the very trees this sample read.
    context = disk.read(run.root / "context-manifest.json", [])
    citations.settle(result, citations.sources(inputs, snapshot.repo, sha, context))
    for item in result["post"]:
        item["source_commit"] = sha
        item["sample"] = index
    return capture(result, work, pack.pool)


def _reference_audits(run: Run, name: str, index: int) -> list[dict[str, Any]]:
    stages = run.root / "stages"
    return [
        {"work_dir": str(path.parent), "usage": disk.load(path)}
        for path in sorted(stages.glob(f"{name}-s{index}/attempt-*/reference-usage.json"))
        if (path.parent / "execution.json").exists()
    ]


def cached_sample(
    ctx: Context,
    run: Run,
    snapshot: Snapshot,
    pack: Pack,
    change: Change,
    index: int,
    key: str,
    focus: Sequence[Mapping[str, str]] = (),
) -> Sample:
    """Returns sample `index` of `change`. A finished sample is kept, so a retry redoes only the
    samples that did not finish."""
    base = pack.pool.parent
    saved = _cache(ctx, key) / "samples"
    if (saved / f"{index}.json").exists():
        # Touching the folder marks the cache as used; upkeep deletes caches no review used for a
        # while.
        os.utime(saved)
        entry = disk.read(saved / f"{index}.json")
        findings.rehomed(entry["result"], change.sha)
        for kept in (saved / f"{index}-evidence").glob("[!.]*"):
            # Another sample may be citing the same evidence, so it is never seen half written.
            disk.replace(pack.pool / kept.name, kept.read_bytes(), mode=0o644)
        for item in entry["result"]["post"]:
            findings.evidence_path(base, item["evidence"]["artifact"])
        return entry["result"], entry["audits"]
    result = sample(ctx, run, snapshot, pack, change, index, focus)
    audits = _reference_audits(run, change.name, index)
    with ctx.store.lock("cache-" + key, timeout=10):
        evidence = saved / f"{index}-evidence"
        evidence.mkdir(parents=True, exist_ok=True)
        for item in result["post"]:
            artifact = item["evidence"]["artifact"]
            shutil.copyfile(findings.evidence_path(base, artifact), evidence / Path(artifact).name)
        disk.write(saved / f"{index}.json", {"result": result, "audits": audits})
    return result, audits


def _cache(ctx: Context, key: str) -> Path:
    return ctx.store.root / "commit-cache" / key


def recipe(settings: config.Config) -> dict[str, Any]:
    """Returns the inputs a sample reads besides its commit: the behaviour settings, its prompts and
    this code's version."""
    behavior = settings.behavior()
    # A sample reads only the generation stages' models; the others change no sample.
    stages = behavior["models"]["stages"]
    behavior["models"]["stages"] = {k: v for k, v in stages.items() if k in prompts.GENERATION}
    del behavior["review"]["challenger"], behavior["review"]["private_references"]
    behavior["corpora"] = {
        name: corpus
        for name, corpus in behavior["corpora"].items()
        if set(corpus["stages"]) & prompts.GENERATION
    }
    return {
        "config": behavior,
        "prompts": prompts.digest(sorted(prompts.GENERATION)),
        "languages": text.digest({n: prompts.language(n) for n in prompts.languages()}),
        "version": VERSION,
    }


def touched(pack: Pack, change: Change) -> dict[str, list[str | None]]:
    """Returns the blob of each file a commit touches before and after it, `None` where the file is
    absent. Equal blobs make an equal diff, so a rebase that leaves these files alone keeps the
    same blobs."""

    def blobs(rev: str) -> dict[str, str]:
        listed = pack.git.git("ls-tree", "-z", rev, "--", *change.files, strip=False)
        entries = (line.split("\t", 1) for line in listed.split("\0") if line)
        return {path: meta.split()[2] for meta, path in entries}

    before, after = blobs(change.parent), blobs(change.sha)
    return {path: [before.get(path), after.get(path)] for path in change.files}


def _key(ctx: Context, run: Run, pack: Pack, change: Change) -> str:
    """Returns the cache key of a change's samples: the code, the settings that shape a review, and
    its inputs. A commit is keyed by the files it touches rather than its sha, so a rebase that
    leaves them alone reuses its samples. The rest of the tree a sample may read is the one place
    the cache trusts an older review. A commit's key leaves the scope out, so its cache outlives
    the chunks."""
    code = touched(pack, change) if change.scope is None and change.files else change.sha
    parts = [
        run.snapshot.repo,
        code,
        recipe(ctx.config),
        {
            str(p.relative_to(pack.instructions)): text.digest(p.read_text())
            for p in pack.instructions.rglob("*")
            if p.is_file()
        },
        disk.read(run.root / "context-manifest.json"),
    ]
    return text.digest(parts if change.scope is None else [*parts, change.scope])


def combined(results: list[Review]) -> Review:
    """Returns the posts and suppressions of every change's result, in order. Chunks of one head
    share its sha, so a claim two of them make at the same path is posted once."""
    posts: dict[str, Finding] = {}
    for result in results:
        for item in result["post"]:
            posts.setdefault(item["id"], item)
    return {
        "post": list(posts.values()),
        "suppressed": [item for result in results for item in result["suppressed"]],
    }


def samples(
    ctx: Context,
    run: Run,
    snapshot: Snapshot,
    pack: Pack,
    changes: Sequence[Change],
) -> list[Review]:
    """Returns one merged result for each change, in order. Every sample of every change shares the
    agent slots, so a free slot takes the next sample at once."""
    count = max(1, ctx.config.review.samples)
    base = pack.pool.parent
    keys: dict[str, str] = {}
    results: dict[str, Review] = {}
    missing: list[Change] = []
    for change in changes:
        key = keys[change.name] = _key(ctx, run, pack, change)
        stored = _cache(ctx, key)
        if (stored / "result.json").exists():
            result = disk.read(stored / "result.json")
            if result.get("samples_run") != count + bool(result.get("gap_pass")):
                raise errors.Error("incomplete cached sample set")
            findings.rehomed(result, change.sha)
            shutil.copytree(stored / "evidence", pack.pool, dirs_exist_ok=True, ignore=HIDDEN)
            if (stored / "reference-audits.json").exists():
                shutil.copyfile(
                    stored / "reference-audits.json",
                    run.root
                    / f"cached-reference-audits-{change.name.removeprefix('commit-')}.json",
                )
            for item in result["post"]:
                findings.evidence_path(base, item["evidence"]["artifact"])
            results[change.name] = result
        else:
            missing.append(change)

    def one(change: Change, index: int) -> Sample:
        return cached_sample(ctx, run, snapshot, pack, change, index, keys[change.name])

    with ThreadPoolExecutor(max_workers=max(1, ctx.config.review.agent_concurrency)) as executor:
        futures = {
            change.name: [executor.submit(one, change, i) for i in range(1, count + 1)]
            for change in missing
        }
        for change in missing:
            try:
                done = [f.result() for f in futures[change.name]]
            except BaseException:
                # The review fails as a whole: samples not yet started would only spend time.
                executor.shutdown(cancel_futures=True)
                raise
            areas = gaps([result for result, _ in done]) if ctx.config.review.gap_rounds else []
            if areas:
                key = keys[change.name]
                done.append(cached_sample(ctx, run, snapshot, pack, change, count + 1, key, areas))
            merged = results[change.name] = findings.merge([result for result, _ in done])
            if areas:
                merged["gap_pass"] = True
            _keep(ctx, keys[change.name], pack, merged, [a for _, audits in done for a in audits])
    return [results[change.name] for change in changes]


def _keep(ctx: Context, key: str, pack: Pack, merged: Review, audits: list[dict[str, Any]]) -> None:
    """Stores a change's merged result. The cache becomes usable only after every sample and
    artifact succeeded."""
    stored = _cache(ctx, key)
    with ctx.store.lock("cache-" + key, timeout=10):
        stored.mkdir(parents=True, exist_ok=True)
        shutil.copytree(pack.pool, stored / "evidence", dirs_exist_ok=True, ignore=HIDDEN)
        disk.write(stored / "reference-audits.json", audits)
        disk.write(stored / "result.json", merged)

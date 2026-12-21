"""Primary verification: each finding is confirmed against the real code with its own proof."""

import shutil
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import findings, prompts
from oakagent.basis import corpora, disk, errors, identity
from oakagent.basis.privacy import Visibility
from oakagent.basis.stage import Agent, trusted_name
from oakagent.findings import Finding, Review, Verdict
from oakagent.review import corpus, gate, generate
from oakagent.review.context import Context
from oakagent.review.run import Run

STAGE = "review-verify"
NAME = "verify"
DESCRIPTION = "description.json"
# What may decide a dismissal, as the contract lists it.
DISMISSALS = ("false", "resolved", "intended", "deferred")
Gate = gate.Gate


def validate(value: Any, expected: Collection[str], root: Path) -> list[gate.Verdict]:
    """Types the verifier's verdicts on the `expected` candidates. Raises `ContractError` when a
    confirmation's evidence artifact, or a numeric check's, is missing or outside `root`, or when
    a dismissal does not name its code."""
    given = findings.verdicts(value, expected)
    for verdict in given:
        if verdict["verdict"] == Verdict.REFUTED.value and verdict.get("code") not in DISMISSALS:
            raise errors.ContractError(
                f"dismissal of {verdict['id']!r} names its code: one of {', '.join(DISMISSALS)}"
            )
    typed = [gate.parse(v) for v in given]
    for verdict in typed:
        if isinstance(verdict, gate.Confirmed):
            findings.evidence_path(root, verdict.artifact)
            for check in verdict.checks.values():
                findings.evidence_path(root, check.get("artifact", ""))
    return typed


def _suppression(
    candidate: Finding,
    received: dict[str, Any] | None,
    at: Gate,
    team: gate.Team | None,
    weighed: bool,
) -> dict[str, Any] | None:
    verdict = None if received is None else gate.read(received)
    match gate.decide(candidate, verdict, gate=at, team=team, weighed=weighed):
        case gate.Post():
            return None
        case gate.Drop(cause=cause, reason=reason, wording=wording, grounds=grounds):
            entry = {
                "id": candidate["id"],
                "finding": candidate["body"],
                "reason": reason,
                "cause": cause.value,
                "code": cause.value,
            }
            if grounds:
                entry["grounds"] = entry["code"] = grounds.value
            elif cause is gate.Cause.REFUTED and received and received.get("code"):
                entry["code"] = received["code"]
            if received and received.get("reference_refs"):
                entry["reference_refs"] = received["reference_refs"]
            if wording:
                entry["wording"] = wording
            return entry


def split(
    candidates: Sequence[Finding],
    verdicts: Sequence[dict[str, Any]],
    *,
    gate: Gate = Gate.PRIMARY,
    team: gate.Team | None = None,
    weighed: Collection[str] = (),
) -> tuple[list[Finding], list[dict[str, Any]]]:
    """Splits the candidates into the findings kept and a suppression, with its reason, for each
    of the rest."""
    by_id = {v["id"]: v for v in verdicts}
    keep: list[Finding] = []
    suppressed: list[dict[str, Any]] = []
    for candidate in candidates:
        received = by_id.get(candidate["id"])
        entry = _suppression(candidate, received, gate, team, candidate["id"] in weighed)
        if entry is None:
            keep.append(_titled(candidate, received) if gate is Gate.PRIMARY else candidate)
        else:
            suppressed.append(entry)
    return keep, suppressed


def _titled(candidate: Finding, received: dict[str, Any] | None) -> Finding:
    """Marks a kept finding whose title the verifier found unclear with the objection, so a later
    stage can give it a new title. A generated notice keeps the title it was given."""
    verdict = None if received is None else gate.read(received)
    if (
        isinstance(verdict, gate.Confirmed)
        and verdict.title
        and candidate.get("title")
        and candidate.get("evidence", {}).get("kind") != "history"
    ):
        return {**candidate, "title_objection": verdict.title}
    return candidate


def apply(
    final: Review,
    verdicts: Sequence[dict[str, Any]],
    *,
    gate: Gate = Gate.PRIMARY,
    team: gate.Team | None = None,
    weighed: Collection[str] = (),
) -> Review:
    """Returns a new review: the findings the verdicts keep, with the rest appended to the
    suppressions."""
    keep, dropped = split(final["post"], verdicts, gate=gate, team=team, weighed=weighed)
    return {**final, "post": keep, "suppressed": [*final["suppressed"], *dropped]}


def recorded(root: Path, suffix: str = "") -> Path:
    """Returns the path of a run's verdicts."""
    return root / f"{NAME}{suffix}.json"


def offered(root: Path, suffix: str = "") -> Path:
    """Returns the path of the candidates a run's verifier read."""
    return root / "stages" / f"{NAME}{suffix}" / "input" / "candidates.json"


def stage(run: Run, name: str) -> Path:
    """Creates the input folder of the stage `name` in the run. Fails when the folder exists, so two
    stages never share inputs."""
    path = run.root / "stages" / name / "input"
    path.mkdir(parents=True)
    return path


def share(pool: Path, target: Path) -> None:
    """Copies the run's evidence pool into the stage's inputs, so the stage can open the artifacts
    the findings cite."""
    if pool.exists():
        shutil.copytree(pool, target / "evidence", dirs_exist_ok=True)


def delivered(
    agent: Agent, name: str, inputs: Path, repo: str, *, reads: Visibility = Visibility.PRIVATE
) -> Mapping[str, corpora.Entry]:
    """Returns the corpora a stage is given, by name."""
    return agent.references.select(name, inputs, repo, reads=reads) if agent.references else {}


def describe(root: Path, inputs: Path, holds: Visibility) -> None:
    """Copies the pull request's title and description into `inputs`. A session holding private
    data gets them only from a trusted author."""
    name = DESCRIPTION if holds is Visibility.PUBLIC else trusted_name(DESCRIPTION)
    if (root / name).is_file():
        shutil.copyfile(root / name, inputs / name)


def team(
    ctx: Context, run: Run, *, suffix: str = "", reads: Visibility = Visibility.PRIVATE
) -> gate.Team | None:
    """Returns the team's notes from the pinned copy the verifier received, never from the live
    corpus. A configured corpus not delivered as an export silences nothing."""
    name = ctx.config.review.team_corpus
    if name is None:
        return None
    inputs = run.root / "stages" / (NAME + suffix) / "input"
    entry = delivered(ctx.agent, STAGE, inputs, run.snapshot.repo, reads=reads).get(name)
    notes = None
    if (
        entry
        and entry["status"] == corpora.Status.AVAILABLE
        and "index.json" in entry["source"]["files"]
    ):
        notes = corpus.notes(Path(entry["source"]["path"]) / "index.json")
    author = identity.author(disk.read(run.root / "pr.json", {}))
    return gate.Team(name, notes or {}, author if isinstance(author, str) else None)


def record(run: Run, team: gate.Team | None, verdicts: Sequence[Any], *, suffix: str = "") -> None:
    """Records the team inputs a decision read, so a replay decides the same way."""
    if team is None:
        return
    cited = {
        note
        for v in verdicts
        if isinstance(v, Mapping)
        and isinstance(relevance := v.get("relevance"), Mapping)
        and isinstance(notes := relevance.get("team_notes"), list)
        for note in notes
        if isinstance(note, str) and note in team.notes
    }
    disk.write(
        run.root / f"team{suffix}.json",
        {
            "corpus": team.corpus,
            "author": team.author,
            "notes": {note: team.notes[note] for note in sorted(cited)},
        },
    )


def run(
    ctx: Context,
    run: Run,
    candidates: Sequence[Finding],
    *,
    suffix: str = "",
    reads: Visibility = Visibility.PRIVATE,
) -> list[dict[str, Any]]:
    """Returns the verdicts on the unchanged candidate text. A claim is never silently repaired: a
    rewording is a new text, verified again under its own stage name."""
    agent = ctx.agent
    snapshot = run.snapshot
    inputs = stage(run, NAME + suffix)
    disk.write(inputs / "meta.json", {"repo": snapshot.repo})
    shutil.copytree(run.root / "head", inputs / "repo")
    shutil.copyfile(run.root / "diff.patch", inputs / "diff.patch")
    share(run.root / "evidence", inputs)
    disk.write(inputs / "candidates.json", list(candidates))
    expected = {c["id"] for c in candidates}
    offered = delivered(agent, STAGE, inputs, snapshot.repo, reads=reads)
    describe(run.root, inputs, agent.holds(offered))

    def independent(value: Any, work: Path) -> Any:
        validate(value, expected, work)
        for verdict in value["verdicts"]:
            corpora.check_refs(offered, verdict.get("reference_refs", []))
        for verdict in value["verdicts"]:
            if verdict["verdict"] == Verdict.CONFIRMED.value:
                # This catches only a proof left as it was given, under the name it was given
                # with. The same bytes under another name pass, and are not refused: a verifier
                # that honestly runs the same command again writes the same bytes.
                given, made = inputs / verdict["artifact"], work / verdict["artifact"]
                if given.is_file() and given.read_bytes() == made.read_bytes():
                    raise errors.ContractError(
                        "primary verifier reused existing proof without an independent check"
                    )
        return value

    prompt = prompts.message(STAGE, bot=ctx.config.identity.login)
    try:
        value, work = agent.run(
            inputs,
            STAGE,
            prompt,
            independent,
            reads=reads,
            languages=generate.languages(inputs / "repo"),
            schema=STAGE,
        )
    except errors.Error as error:
        # First-party verification is required; only the crosscheck is optional.
        raise type(error)(f"primary verification unavailable; leave PR pending: {error}") from error
    value["work_dir"] = str(work)
    disk.write(run.root / f"{NAME}{suffix}.json", value)
    return value["verdicts"]

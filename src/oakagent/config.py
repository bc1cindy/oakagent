"""Typed, strictly keyed configuration."""

import dataclasses
import enum
import json
import math
import re
import types
import typing
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Literal

from oakagent import findings, prompts
from oakagent.basis import config as coreconfig
from oakagent.basis import corpora, envfile, errors, identity
from oakagent.basis.privacy import Visibility
from oakagent.basis.prompts import MESSAGES
from oakagent.prompts import stages
from oakagent.runners.configured import Configured


class Mode(enum.Enum):
    """Whether a run posts to GitHub. `OAKAGENT_DRY_RUN=1` forces `DRY` whatever the file says. A
    check beside the review posts only when its own `run` is `live` as well."""

    LIVE = "live"
    DRY = "dry"


class Running(enum.Enum):
    """The way a check beside the review runs: not at all, recording the posts it would make, or
    posting them."""

    OFF = "off"
    DRY = "dry"
    LIVE = "live"


MAX_FINDINGS_PER_PR = 20
OPERATIONAL_KEYS = frozenset(
    {
        "agents",
        "sandbox",
        "egress",
        "limits",
        "tick",
        "crosscheck",
        "runners",
        "ack",
        "ackloop",
        "followup",
        "outcomes",
        "typos",
        "docs",
        "description",
        "commit_messages",
        "decisions",
        "conversations",
        "fix",
        "ask",
        "chat",
        "opening",
        "metrics",
        "mentions",
        "signature",
        "prompts",
        "mode",
        "identity.previous_logins",
        "github.api",
        "github.repos",
        "github.private_repos",
        "github.skip_private",
        "github.skip_drafts",
        "github.skip_authors",
        "github.skip_prs",
        "github.trusted_authors",
        "github.vouch_file",
        "github.review_associations",
        "github.no_post_authors",
        "github.context_refs",
        "github.updated_within_days",
        "models.names",
        "review.agent_concurrency",
        "review.team_corpus",
        "review.show_failing_tests",
        "review.show_citations",
        "review.max_findings_per_review",
        "review.retitle",
        "review.max_findings_per_pr",
        "review.coverage",
        "review.coverage_chunk_files",
        "review.coverage_chunks",
        "review.coverage_max_findings_per_pr",
    }
)
# The recipe names these keys as reviews were made under them, so renaming one redoes no review.
RECIPE_NAMES = {"github.owner": "org"}
REPO = re.compile(r"[\w.-]+/[\w.-]+")
# What `prompts.stages` declares of each stage, as the names the corpora and the stage settings
# take. `Stage` says what each means.
GUARDED = stages.named(lambda stage: stage.guarded)
PRIVATE_DEFAULT = stages.named(lambda stage: stage.private_by_default)
READING = frozenset(stages.named(lambda stage: stage.reads))
DECIDING = frozenset(stages.named(lambda stage: stage.decides))
VERIFYING = frozenset(stages.named(lambda stage: stage.verifies))

# The stages `chat.web` opens the web to.
CHATTING = frozenset({"comment-chat", "comment-chat-verify"})


def _contracts() -> set[str]:
    return {n for n in prompts.names() if not n.startswith(MESSAGES)}


class Logins(tuple[str, ...]):
    """GitHub logins, matched in any case because GitHub treats `Bob` and `bob` as one login."""

    def __contains__(self, login: object) -> bool:
        return isinstance(login, str) and login.casefold() in {name.casefold() for name in self}

    def without(self, login: str) -> "Logins":
        """Returns these logins less `login`, in any case."""
        return Logins(name for name in self if name.casefold() != login.casefold())


NOBODY = Logins()


@dataclasses.dataclass(frozen=True, slots=True)
class Github:
    """The repositories reviewed and the authors trusted. `owner` is an organization or a user.
    `repos` narrows the owner's repositories, or names repositories across owners when `owner` is
    unset. `vouch_file`, a path in the repository, lists more authors whose pull requests are
    reviewed, as the default branch holds it; an empty path reads none."""

    owner: str | None = None
    repos: tuple[str, ...] = ()
    api: str = coreconfig.GITHUB_API
    private_repos: tuple[str, ...] = ()
    skip_private: bool = True
    skip_drafts: bool = False
    skip_authors: Logins = NOBODY
    skip_prs: tuple[str, ...] = ()
    trusted_authors: Logins = NOBODY
    vouch_file: str = ".github/VOUCHED"
    review_associations: tuple[str, ...] = ("OWNER", "MEMBER")
    no_post_authors: Logins = NOBODY
    context_repos: tuple[str, ...] = ()
    context_refs: Mapping[str, str] = dataclasses.field(default_factory=dict)
    updated_within_days: int | None = None

    def __post_init__(self) -> None:
        for name in ("skip_authors", "trusted_authors", "no_post_authors"):
            object.__setattr__(self, name, Logins(getattr(self, name)))
        if self.owner is None and not self.repos:
            raise errors.ConfigError("missing key: github.owner, or github.repos")
        if self.owner is not None and not self.owner.strip():
            raise errors.ConfigError("github.owner must name an organization or a user")
        # The token is sent with every request to this address.
        if not self.api.startswith("https://"):
            raise errors.ConfigError("github.api must be an https:// address")
        for repo in self.repos:
            if not REPO.fullmatch(repo):
                raise errors.ConfigError(f"github.repos entries are owner/name, not {repo!r}")
            if self.owner is not None and repo.split("/")[0].lower() != self.owner.lower():
                raise errors.ConfigError(
                    f"github.repos names a repository of another owner: {repo}"
                )
        if self.updated_within_days is not None and self.updated_within_days < 1:
            raise errors.ConfigError("github.updated_within_days must be at least 1")

    def covers(self, repo: str) -> bool:
        """Returns whether `repo`, written `owner/name`, is one of the repositories reviewed:
        named in `repos`, or any of `owner`'s when `repos` names none."""
        if self.repos:
            return repo.lower() in {r.lower() for r in self.repos}
        return self.owner is not None and repo.split("/")[0].lower() == self.owner.lower()

    def trusts(self, item: Mapping[str, Any]) -> bool:
        """Returns whether the author of a pull request, comment or review is trusted."""
        return self.trusts_login(identity.author(item), item.get("author_association"))

    def trusts_login(self, login: str | None, association: str | None) -> bool:
        """Returns whether `association` or `login` is trusted. Logins count because GitHub shows
        private members as CONTRIBUTOR."""
        return association in self.review_associations or login in self.trusted_authors

    def heard(self, login: str | None, association: str | None, bot: str) -> bool:
        """Returns whether a stage holding private data may read words by `login`. Only the
        bot's and trusted people's words qualify."""
        return login == bot or self.trusts_login(login, association)

    def kept[T](
        self, items: Iterable[T], bot: str, who: Callable[[T], tuple[str | None, str | None]]
    ) -> tuple[list[T], int]:
        """Returns the items a stage holding private data may read, and how many it leaves out."""
        items = list(items)
        kept = [item for item in items if self.heard(*who(item), bot)]
        return kept, len(items) - len(kept)


# The files that run when a repository is built, tested or reviewed. The harness runs no
# test of a pull request that changes one.
ENTRY_POINTS = (
    "build.rs",
    "**/build.rs",
    "Cargo.toml",
    "**/Cargo.toml",
    "conftest.py",
    "**/conftest.py",
    "setup.py",
    "**/setup.py",
    "setup.cfg",
    "**/setup.cfg",
    "**/pytest.ini",
    "**/.pytest.ini",
    "**/tox.ini",
    "**/noxfile.py",
    "**/sitecustomize.py",
    "**/*.pth",
    "pyproject.toml",
    "**/pyproject.toml",
    "package.json",
    "**/package.json",
    "**/.npmrc",
    "**/.yarnrc*",
    ".yarn/**",
    "**/.pnpmfile.cjs",
    "**/.eslintrc.js",
    "**/.eslintrc.cjs",
    "**/.mocharc.*",
    "**/.babelrc*",
    "**/babel.config.json",
    "**/jest.config.json",
    "*.config.js",
    "**/*.config.js",
    "*.config.cjs",
    "**/*.config.cjs",
    "*.config.mjs",
    "**/*.config.mjs",
    "*.config.ts",
    "**/*.config.ts",
    "**/*.config.mts",
    "**/*.config.cts",
    "Makefile",
    "**/Makefile",
    "**/GNUmakefile",
    "justfile",
    "**/justfile",
    "**/Dockerfile",
    "**/*.nix",
    "flake.lock",
    "**/flake.lock",
    "**/.envrc",
    "**/.mise.toml",
    "**/.tool-versions",
    ".github/workflows/**",
    ".github/actions/**",
    ".pre-commit-config.yaml",
    "**/.gitattributes",
    ".gitmodules",
    ".github/VOUCHED",
    ".vscode/**",
    ".cargo/config*",
    "**/.cargo/config*",
    "**/rust-toolchain*",
    "AGENTS.md",
    "**/AGENTS.md",
    "REVIEW.md",
    "**/REVIEW.md",
    "**/CONTEXT.md",
    "CLAUDE.md",
    "**/CLAUDE.md",
    ".oakagent/**",
    "opencode.json",
    ".opencode/**",
)

# The files the hidden-code rules on blobs, long lines and binary files leave out: lockfiles,
# minified and vendored code, and test data, whose long lines and encoded blobs are what such files
# hold. The other rules read them too.
HIDDEN_CODE_EXCLUDE = (
    "**/package-lock.json",
    "**/npm-shrinkwrap.json",
    "**/yarn.lock",
    "**/pnpm-lock.yaml",
    "**/bun.lock",
    "**/Cargo.lock",
    "**/poetry.lock",
    "**/uv.lock",
    "**/Pipfile.lock",
    "**/go.sum",
    "**/flake.lock",
    "**/*.min.js",
    "**/*.min.css",
    "**/*.map",
    "**/vendor/**",
    "**/third_party/**",
    "**/node_modules/**",
    "**/fixtures/**",
    "**/testdata/**",
    "**/__snapshots__/**",
    "**/*.snap",
)


@dataclasses.dataclass(frozen=True, slots=True)
class Review:
    """The settings of the review itself. Every key outside `OPERATIONAL_KEYS` is part of the
    recipe, so changing it reviews open pull requests again. The finding caps are checked on load:
    `max_findings_per_review` against `findings.MAX_FINDINGS`, the per pull request caps against
    `MAX_FINDINGS_PER_PR`."""

    samples: int = 2
    max_commits_per_pr: int = 6
    agent_concurrency: int = 2
    rebase_gate: bool = True
    challenger: bool = False
    max_findings_per_review: int = findings.MAX_FINDINGS
    max_findings_per_pr: int | None = None
    coverage: bool = False
    coverage_chunk_files: int = 10
    coverage_chunks: int = 1
    coverage_max_findings_per_pr: int | None = None

    rewrite_wording: bool = True
    retitle: bool = False
    show_failing_tests: bool = False
    show_citations: bool = False
    ocr: bool = True
    private_references: bool = False
    team_corpus: str | None = None
    refuted_memory: bool = False
    gap_rounds: int = 0
    entry_points: tuple[str, ...] = ENTRY_POINTS
    hidden_code_exclude: tuple[str, ...] = HIDDEN_CODE_EXCLUDE

    def __post_init__(self) -> None:
        most = findings.MAX_FINDINGS
        if not 1 <= self.max_findings_per_review <= most:
            raise errors.ConfigError(f"review.max_findings_per_review must be from 1 to {most}")
        for name in ("max_findings_per_pr", "coverage_max_findings_per_pr"):
            cap = getattr(self, name)
            if cap is not None and not 1 <= cap <= MAX_FINDINGS_PER_PR:
                raise errors.ConfigError(f"review.{name} must be from 1 to {MAX_FINDINGS_PER_PR}")
        coreconfig.at_least(self, "review", 1, "samples", "agent_concurrency", "max_commits_per_pr")
        coreconfig.at_least(self, "review", 1, "coverage_chunk_files", "coverage_chunks")
        coreconfig.at_least(self, "review", 0, "gap_rounds")

    @property
    def reads(self) -> Visibility:
        """The visibility of the corpora a review reads: private ones too only with
        `private_references` on."""
        return Visibility.PRIVATE if self.private_references else Visibility.PUBLIC


@dataclasses.dataclass(frozen=True, slots=True)
class Checker:
    """A second opinion: `codex` or `claude` with its own login, an `agents.alternates` entry run
    through OpenCode, or the main provider when `runtime` is unset."""

    runtime: str | None = None
    model: str | None = None


# The checkers that run their own command line and hold their own login.
COMMAND_LINE = ("codex", "claude")


@dataclasses.dataclass(frozen=True, slots=True)
class Models(coreconfig.Models):
    """The model of each stage and the second opinions. Every key of `stages` must name a shipped
    contract, and only `names`, the display names in footers, is outside the recipe."""

    checkers: tuple[Checker, ...] | None = None
    crosscheck: str | None = None
    crosscheck_reasoning: str = "high"
    crosscheck_fallback: Literal["claude", "none"] = "claude"
    crosscheck_fallback_model: str | None = None
    names: Mapping[str, Any] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        contracts = _contracts()
        for stage in self.stages:
            if stage not in contracts:
                raise errors.ConfigError(f"models.stages names no stage: {stage}")


# Each listing reads every open pull request of every repository. Listing more often would spend
# the API's rate limit on lists instead of reviews.
QUEUE_REFRESH_LEAST = 60
# Each pass over the conversations reads every open pull request's threads.
CONVERSE_LEAST = 60


@dataclasses.dataclass(frozen=True, slots=True)
class Tick:
    """How much one tick does and how long it may run. Its keys are outside the recipe.
    `queue_refresh_secs` is 0 or at least `QUEUE_REFRESH_LEAST`, so a refresh cannot spend the API
    rate limit on listings, and `converse_secs` is 0 or at least `CONVERSE_LEAST`, as each pass
    reads the mentions and the threads of every pull request."""

    max_prs: int = 5
    max_posts: int = 5
    max_findings: int = 15
    max_recipe_reviews_per_day: int = 0
    settle_minutes: int = 0
    review_concurrency: int = 1
    review_cap_secs: int = 6000
    after_reviews_secs: int = 900
    interval_secs: int = 900
    run_timeout_secs: int = 3600
    # When another reviewer posts under the same login, a head it already reviewed is skipped.
    skip_heads_reviewed_elsewhere: bool = False
    # The open pull requests are listed again during the reviews once the queue is this many
    # seconds old. Zero turns the refresh off.
    queue_refresh_secs: int = 0
    # The mentions and conversations are answered again this often while the reviews run. Zero
    # answers them once per tick.
    converse_secs: int = 300

    def __post_init__(self) -> None:
        if self.max_recipe_reviews_per_day < 0:
            raise errors.ConfigError("tick.max_recipe_reviews_per_day must not be negative")
        if self.settle_minutes < 0:
            raise errors.ConfigError("tick.settle_minutes must not be negative")
        coreconfig.at_least(self, "tick", 1, "max_prs", "max_posts", "max_findings")
        if self.interval_secs < 1:
            raise errors.ConfigError("tick.interval_secs must be positive")
        coreconfig.at_least(
            self, "tick", 1, "review_concurrency", "run_timeout_secs", "review_cap_secs"
        )
        coreconfig.at_least(self, "tick", 0, "after_reviews_secs")
        if self.queue_refresh_secs and self.queue_refresh_secs < QUEUE_REFRESH_LEAST:
            raise errors.ConfigError(
                f"tick.queue_refresh_secs is 0 or at least {QUEUE_REFRESH_LEAST}"
            )
        if self.converse_secs and self.converse_secs < CONVERSE_LEAST:
            raise errors.ConfigError(f"tick.converse_secs is 0 or at least {CONVERSE_LEAST}")


@dataclasses.dataclass(frozen=True, slots=True)
class Runners:
    """The harness's test runners. `repos` maps a repository pattern to a
    `Configured` runner, and the first pattern matching `owner/name` wins over the built-in
    runners."""

    cargo_jobs: int = 2
    proof_secs: int = 1800
    repos: Mapping[str, Configured] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        coreconfig.at_least(self, "runners", 1, "cargo_jobs", "proof_secs")


@dataclasses.dataclass(frozen=True, slots=True)
class Ack:
    """The `ACK` comment on a clean, quiet head. `per_day` is counted from the record on disk, so
    ticks run back to back cannot exceed it, and it must be at least 1."""

    run: Running = Running.OFF
    quiet_hours: int = 12
    per_tick: int = 3
    per_day: int = 3

    def __post_init__(self) -> None:
        coreconfig.at_least(self, "ack", 1, "per_tick", "per_day")
        coreconfig.at_least(self, "ack", 0, "quiet_hours")


@dataclasses.dataclass(frozen=True, slots=True)
class Ackloop:
    """The steps that give a head held from its `ACK` a next step of its own instead of a wait on
    a person. `dry` records in the run folder what each step would change and changes nothing;
    `live` acts. `check_secs` bounds each cargo command that checks the ground of a dismissed
    finding. `post_notes` posts a finding shown real but unreachable now as a note; without it
    the finding stays in the run's record and the `ACK` counts it."""

    run: Running = Running.OFF
    check_secs: int = 900
    post_notes: bool = False

    def __post_init__(self) -> None:
        if self.check_secs < 10:
            raise errors.ConfigError("ackloop.check_secs must be at least 10")


@dataclasses.dataclass(frozen=True, slots=True)
class Followup:
    """The `followup-threads` stage, which reads the bot's open threads. `resolve` decides whether
    the bot resolves its own threads, `resolve_settled` whether it also resolves those the code or
    someone other than the author settled, and `reviewers_resolve` lists other people's answered
    threads in the `ACK` without holding it back. `sweep` is the pull requests a tick reads
    outside the `ACK`. `max_rounds` bounds the replies the bot gives in the thread of a finding
    that stood the check of its ground."""

    resolve: Running = Running.OFF
    resolve_settled: Running = Running.OFF
    reviewers_resolve: bool = False
    sweep: int = 0
    max_rounds: int = 2

    def __post_init__(self) -> None:
        if self.max_rounds < 0 or self.sweep < 0:
            raise errors.ConfigError("followup.max_rounds and followup.sweep must not be negative")


@dataclasses.dataclass(frozen=True, slots=True)
class Outcomes:
    """The check that reads the outcomes of earlier comments. It posts nothing, so `dry` and
    `live` behave alike."""

    run: Running = Running.OFF
    per_tick: int = 10

    def __post_init__(self) -> None:
        if self.per_tick < 1:
            raise errors.ConfigError("outcomes.per_tick must be at least 1")


@dataclasses.dataclass(frozen=True, slots=True)
class Typos:
    """The spelling check. It runs on no repository until `repos` names one."""

    run: Running = Running.OFF
    repos: tuple[str, ...] = ()
    per_tick: int = 3
    max_lines: int = 350

    def __post_init__(self) -> None:
        coreconfig.at_least(self, "typos", 1, "per_tick", "max_lines")


@dataclasses.dataclass(frozen=True, slots=True)
class Docs:
    """The doc comment check, Rust only. It runs on no repository until `repos` names one."""

    run: Running = Running.OFF
    repos: tuple[str, ...] = ()
    per_tick: int = 3
    max_blocks: int = 60
    max_items: int = 5

    def __post_init__(self) -> None:
        coreconfig.at_least(self, "docs", 1, "per_tick", "max_blocks", "max_items")


@dataclasses.dataclass(frozen=True, slots=True)
class Description:
    """The check of statements in a pull request's description that its head no longer matches."""

    run: Running = Running.OFF
    repos: tuple[str, ...] = ("*",)
    per_tick: int = 3

    def __post_init__(self) -> None:
        coreconfig.at_least(self, "description", 1, "per_tick")


@dataclasses.dataclass(frozen=True, slots=True)
class CommitMessages:
    """The check of statements in a commit message that its own change makes false."""

    run: Running = Running.OFF
    repos: tuple[str, ...] = ("*",)
    per_tick: int = 6

    def __post_init__(self) -> None:
        coreconfig.at_least(self, "commit_messages", 1, "per_tick")


@dataclasses.dataclass(frozen=True, slots=True)
class Decisions:
    """The check against the architecture decision records in force at the base. A configured
    `paths` replaces the default globs, and a `*` never crosses a `/`."""

    run: Running = Running.OFF
    repos: tuple[str, ...] = ("*",)
    per_tick: int = 3
    paths: tuple[str, ...] = (
        "docs/adr/*.md",
        "docs/adrs/*.md",
        "docs/decisions/*.md",
        "doc/adr/*.md",
        "adr/*.md",
        "decisions/*.md",
    )

    def __post_init__(self) -> None:
        coreconfig.at_least(self, "decisions", 1, "per_tick")


@dataclasses.dataclass(frozen=True, slots=True)
class Conversations:
    """The replies to trusted people in the bot's threads. A reply past `per_week` waits while its
    message is younger than `fresh_hours` and the head is unchanged. With `experiments` on, a reply
    may rest on at most `max_experiments` commands the harness runs over the head in the VM
    of its own commands, each for at most `experiment_secs`."""

    run: Running = Running.OFF
    per_tick: int = 3
    per_week: int = 5
    max_age_days: int = 30
    fresh_hours: int = 72
    experiments: Literal["off", "on"] = "off"
    max_experiments: int = 2
    experiment_secs: int = 300

    def __post_init__(self) -> None:
        coreconfig.at_least(self, "conversations", 1, "per_tick", "max_age_days")
        coreconfig.at_least(self, "conversations", 0, "per_week", "fresh_hours")
        if self.max_experiments < 0:
            raise errors.ConfigError("conversations.max_experiments must not be negative")
        if self.experiment_secs < 10:
            raise errors.ConfigError("conversations.experiment_secs must be at least 10")


MODE_KEY = re.compile(r"[a-z][a-z0-9-]{0,30}")


@dataclasses.dataclass(frozen=True, slots=True)
class ChatMode:
    """A model, and the `agents.alternates` entry it runs on. With no `runtime`, it runs on the main
    provider."""

    model: str
    runtime: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class Chat:
    """The answers to mentions of the bot in issues and Discussions. It reads issue mentions from
    the `mentions` check, so it needs `mentions.run` too. With `web`, a question asked in a public
    repository is answered from web pages as well. `verify_mode`, when set, must be a key of
    `modes`."""

    run: Running = Running.OFF
    per_tick: int = 3
    per_person_day: int = 10
    max_age_days: int = 7
    sources: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    web: bool = False
    modes: Mapping[str, ChatMode] = dataclasses.field(default_factory=dict)
    verify_mode: str | None = None

    def __post_init__(self) -> None:
        coreconfig.at_least(self, "chat", 1, "per_tick", "per_person_day", "max_age_days")
        for key in self.modes:
            if not MODE_KEY.fullmatch(key):
                raise errors.ConfigError(f"chat.modes key must match {MODE_KEY.pattern}: {key!r}")
        if self.verify_mode is not None and self.verify_mode not in self.modes:
            raise errors.ConfigError(
                f"chat.verify_mode names no entry of chat.modes: {self.verify_mode}"
            )


@dataclasses.dataclass(frozen=True, slots=True)
class Opening:
    """The Discussion the bot opens in `category` of `repo` from a text an operator wrote. `dry`
    records what would be posted, `live` posts it in a live run, and `off` opens nothing."""

    run: Running = Running.DRY
    repo: str = ""
    category: str = "General"

    def __post_init__(self) -> None:
        if self.repo and not re.fullmatch(r"[^/\s]+/[^/\s]+", self.repo):
            raise errors.ConfigError(f"opening.repo is owner/name, not {self.repo!r}")


@dataclasses.dataclass(frozen=True, slots=True)
class Fix:
    """The changes a trusted person asks for, made and proven in the sandbox.

    `dry` records each outcome in its run folder and posts nothing. `live` acts, with the bot's own
    token, on a request said outright as `@bot fix`. For an issue it opens a draft pull request
    from the bot's fork. On the bot's own pull request it amends the branch, and on anyone else's
    it replies with the change.

    A run stops ready only when the whole gate passes. It stops not ready at `max_rounds`, a
    ceiling against a loop that never ends. After `stall_rounds` rounds in a row without progress,
    the run starts again. A live request that reaches the ceiling posts nothing and goes on from its
    best round `retry_hours` later, on the next run by default. The third time, counting runs cut by
    their time limit, it says that it gave up, and is not made again.

    `checks` maps repository patterns to build, lint and test command lines. A repository that no
    pattern matches is checked with the commands of the test runner its tree has. The steps of the
    repository's CI workflows run as checks too. A fix run may last `run_timeout_secs`, the tick's
    `run_timeout_secs` by default, and a run cut off resumes from its finished rounds.

    Each stage runs on the default model unless given one. `detect` decides which messages ask for
    a change at all. The request's checker, the judges and `adversary`, a judge that hunts for
    defects, are meant to run on models other than the request's writer and the generator."""

    run: Running = Running.OFF
    per_tick: int = 1
    stall_rounds: int = 3
    max_rounds: int = 20
    retry_hours: float = 0.0
    max_patch_lines: int = 400
    check_secs: int = 1800
    run_timeout_secs: int | None = None
    checks: Mapping[str, tuple[str, ...]] = dataclasses.field(default_factory=dict)
    detect: ChatMode | None = None
    request: ChatMode | None = None
    request_check: ChatMode | None = None
    generate: ChatMode | None = None
    judges: tuple[ChatMode, ...] = ()
    adversary: ChatMode | None = None
    judge_fallback: ChatMode | None = None

    def __post_init__(self) -> None:
        if self.per_tick < 1 or self.stall_rounds < 1:
            raise errors.ConfigError("fix.per_tick and fix.stall_rounds must be at least 1")
        if self.max_rounds < self.stall_rounds:
            raise errors.ConfigError("fix.max_rounds must be at least fix.stall_rounds")
        if self.max_patch_lines < 1 or self.check_secs < 1:
            raise errors.ConfigError("fix.max_patch_lines and fix.check_secs must be positive")
        if self.run_timeout_secs is not None and self.run_timeout_secs < 1:
            raise errors.ConfigError("fix.run_timeout_secs must be positive")
        if self.retry_hours < 0:
            raise errors.ConfigError("fix.retry_hours must not be negative")
        if self.request and self.request_check and self.request.model == self.request_check.model:
            raise errors.ConfigError("fix.request_check must name a model other than fix.request's")
        judging = (*self.judges, *(m for m in (self.adversary, self.judge_fallback) if m))
        if self.generate and any(j.model == self.generate.model for j in judging):
            raise errors.ConfigError(
                "fix.judges, fix.adversary and fix.judge_fallback must name models other than "
                "fix.generate's"
            )

    def fallback(self) -> ChatMode | None:
        """Returns the judge that stands in for one cut off at its output limit twice:
        `judge_fallback`, else the first of `judges` that is not on Codex, else None for the
        default model."""
        return self.judge_fallback or next((j for j in self.judges if j.runtime != "codex"), None)

    def modes(self) -> tuple[ChatMode, ...]:
        """Returns every stage's mode that is set, so `Config` can check each one's runtime."""
        return tuple(
            m
            for m in (
                self.detect,
                self.request,
                self.request_check,
                self.generate,
                *self.judges,
                self.adversary,
                self.judge_fallback,
            )
            if m
        )


@dataclasses.dataclass(frozen=True, slots=True)
class Ask:
    """The maintainers who agreed to be asked about intent, as a name mapped to that person's
    logins, and the questions each may get in a week."""

    people: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    per_week: int = 3

    def __post_init__(self) -> None:
        coreconfig.at_least(self, "ask", 0, "per_week")


@dataclasses.dataclass(frozen=True, slots=True)
class Metrics:
    """The pull requests, as `owner/repo#N`, used to tune the prompts. The acceptance report and
    precision leave them out, since they are a development set."""

    exclude_prs: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True, slots=True)
class Mentions:
    """The check that records mentions of the bot. It posts nothing, so `dry` and `live`
    behave alike."""

    run: Running = Running.OFF


@dataclasses.dataclass(frozen=True, slots=True)
class Signature:
    """The line that ends every comment the bot posts."""

    footer: str = "oakagent · automated"


@dataclasses.dataclass(frozen=True, slots=True)
class Prompts:
    """A folder whose files replace the shipped stage prompts. A relative path is read from the
    home, and editing a prompt changes the recipe."""

    dir: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class Config:
    """The whole configuration. Construction checks the rules that span sections: corpus stages,
    the runtimes chat and fix name, models that must differ from the writer's or verifier's, and
    `review.team_corpus`. A private corpus without `stages` reaches `PRIVATE_DEFAULT` only, a
    public one every stage of `GUARDED`."""

    identity: coreconfig.Identity
    github: Github
    models: Models
    review: Review = dataclasses.field(default_factory=Review)
    agents: coreconfig.Agents = dataclasses.field(default_factory=coreconfig.Agents)
    sandbox: coreconfig.Sandbox = dataclasses.field(default_factory=coreconfig.Sandbox)
    egress: coreconfig.Egress = dataclasses.field(default_factory=coreconfig.Egress)
    limits: coreconfig.Limits = dataclasses.field(default_factory=coreconfig.Limits)
    tick: Tick = dataclasses.field(default_factory=Tick)
    crosscheck: coreconfig.Crosscheck = dataclasses.field(default_factory=coreconfig.Crosscheck)
    runners: Runners = dataclasses.field(default_factory=Runners)
    ack: Ack = dataclasses.field(default_factory=Ack)
    ackloop: Ackloop = dataclasses.field(default_factory=Ackloop)
    followup: Followup = dataclasses.field(default_factory=Followup)
    outcomes: Outcomes = dataclasses.field(default_factory=Outcomes)
    typos: Typos = dataclasses.field(default_factory=Typos)
    docs: Docs = dataclasses.field(default_factory=Docs)
    description: Description = dataclasses.field(default_factory=Description)
    commit_messages: CommitMessages = dataclasses.field(default_factory=CommitMessages)
    decisions: Decisions = dataclasses.field(default_factory=Decisions)
    conversations: Conversations = dataclasses.field(default_factory=Conversations)
    fix: Fix = dataclasses.field(default_factory=Fix)
    ask: Ask = dataclasses.field(default_factory=Ask)
    chat: Chat = dataclasses.field(default_factory=Chat)
    opening: Opening = dataclasses.field(default_factory=Opening)
    corpora: Mapping[str, coreconfig.Corpus] = dataclasses.field(default_factory=dict)
    metrics: Metrics = dataclasses.field(default_factory=Metrics)
    mentions: Mentions = dataclasses.field(default_factory=Mentions)
    signature: Signature = dataclasses.field(default_factory=Signature)
    prompts: Prompts = dataclasses.field(default_factory=Prompts)
    mode: Mode = Mode.DRY

    def __post_init__(self) -> None:
        given = {
            name: dataclasses.replace(
                corpus,
                stages=(GUARDED if corpus.public else PRIVATE_DEFAULT)
                if corpus.stages is None
                else corpus.stages,
            )
            for name, corpus in self.corpora.items()
        }
        object.__setattr__(self, "corpora", given)
        corpora.check(given, stages=READING, private_stages=GUARDED)
        for key, mode in self.chat.modes.items():
            if mode.runtime is not None and mode.runtime not in self.agents.alternates:
                raise errors.ConfigError(
                    f"chat.modes.{key}.runtime names no entry of agents.alternates: {mode.runtime}"
                )
        fix = self.fix
        judging = (*fix.judges, *([fix.adversary] if fix.adversary else []))
        for mode in fix.modes():
            allowed = (*self.agents.alternates, *(["codex"] if mode in judging else []))
            if mode is fix.judge_fallback:
                allowed = tuple(self.agents.alternates)
            if mode.runtime is not None and mode.runtime not in allowed:
                raise errors.ConfigError(
                    "fix names a runtime that is no entry of agents.alternates, nor codex for "
                    f"a judge: {mode.runtime}"
                )
        default = stage_settings(self)
        writer = default.model_for("comment-chat")
        verifier = default.model_for("comment-chat-verify")
        verifying = self.chat.modes.get(self.chat.verify_mode or "")
        if verifying is not None and verifying.model == writer:
            raise errors.ConfigError(
                f"chat.verify_mode must name a model other than comment-chat's: {writer}"
            )
        for key, mode in self.chat.modes.items():
            if mode.model == verifier:
                raise errors.ConfigError(
                    f"chat.modes.{key} must name a model other than "
                    f"comment-chat-verify's: {verifier}"
                )
        for stage in self.egress.stages:
            if stage != coreconfig.COMMANDS and stage not in _contracts():
                raise errors.ConfigError(f"egress.stages names no stage: {stage}")
        if self.conversations.experiments == "on" and not self.sandbox.capsem_image:
            # An experiment runs a model's command over anyone's code, so it never runs on the host.
            raise errors.ConfigError(
                "conversations.experiments runs commands only in a VM: set sandbox.capsem_image"
            )
        self._check_checkers(default.model_for("review-verify"))
        self._check_codex()
        team = self.review.team_corpus
        if team is not None and (team not in given or given[team].stages != ("review-verify",)):
            raise errors.ConfigError(
                'review.team_corpus must name a corpus whose stages are exactly ["review-verify"]'
            )

    def _check_codex(self) -> None:
        """Refuses a temperature for a model a Codex check runs, since Codex takes none."""
        models = self.models
        routed = (
            [c.model for c in models.checkers if c.runtime == "codex"]
            if models.checkers is not None
            else [models.crosscheck]
        )
        routed += [m.model for m in self.fix.modes() if m.runtime == "codex"]
        temperatures = self.agents.temperatures
        if tempered := sorted({m for m in routed if m and temperatures.get(m) is not None}):
            raise errors.ConfigError(
                f"agents.temperatures sets a temperature for {', '.join(tempered)}, which a Codex "
                "check runs; Codex takes none, so set it to null or leave it out"
            )

    def _check_checkers(self, verifier: str | None) -> None:
        models = self.models
        if models.checkers is None:
            return
        if models.crosscheck is not None or models.crosscheck_fallback_model is not None:
            raise errors.ConfigError(
                "models.checkers replaces models.crosscheck and "
                "models.crosscheck_fallback_model: set one or the other"
            )
        for number, checker in enumerate(models.checkers):
            path = f"models.checkers[{number}]"
            runtime = checker.runtime
            if runtime not in (*COMMAND_LINE, None, *self.agents.alternates):
                raise errors.ConfigError(
                    f"{path}.runtime is codex, claude, an entry of agents.alternates or empty, "
                    f"not {runtime}"
                )
            if runtime not in COMMAND_LINE and not checker.model:
                raise errors.ConfigError(f"{path} needs a model")
            if checker.model is not None and checker.model == verifier:
                raise errors.ConfigError(
                    f"{path} must name a model other than review-verify's: {verifier}"
                )

    def behavior(self) -> dict[str, Any]:
        """Returns the settings that shape a review's output, the input to its recipe. Keys in
        `OPERATIONAL_KEYS` are left out, so changing one reviews no pull request again."""
        result: dict[str, Any] = {}
        for section in dataclasses.fields(self):
            if section.name in OPERATIONAL_KEYS:
                continue
            value = getattr(self, section.name)
            if dataclasses.is_dataclass(value):
                value = {
                    RECIPE_NAMES.get(f"{section.name}.{f.name}", f.name): getattr(value, f.name)
                    for f in dataclasses.fields(value)
                    if f"{section.name}.{f.name}" not in OPERATIONAL_KEYS
                }
            result[section.name] = _plain(value)
        return result


REVIEWED = ("repo", "context", "instructions")


# The files that carry anyone's words. A stage holding private data reads their trusted variants
# instead.
UNTRUSTED = (
    "comments.json",
    "stack-comments.json",
    "points.json",
    "elsewhere.json",
    "context.json",
    "description.json",
)


def stage_settings(config: Config) -> coreconfig.StageSettings:
    """Returns the settings every agent stage runs with: `models.verify` for the stages in
    `VERIFYING`, `models.review` for the rest, and `models.stages` overriding both."""
    models = config.models
    return coreconfig.StageSettings(
        config.agents,
        config.sandbox,
        config.limits,
        config.identity.login,
        model=models.review,
        models={stage: models.verify for stage in VERIFYING} | dict(models.stages),
        egress=config.egress,
        temperatures={"review-commit": 0.8},
        deciding=DECIDING,
        browsing=CHATTING if config.chat.web else frozenset(),
        unchanged=REVIEWED,
        untrusted=UNTRUSTED,
    )


def _plain(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, tuple | list):
        return [_plain(v) for v in value]
    return value


def _fail(path: str, expected: str) -> errors.ConfigError:
    return errors.ConfigError(f"invalid value for {path}: expected {expected}")


def _convert(value: Any, hint: Any, path: str) -> Any:
    if hint is Any:
        return value
    if hint is Logins:
        return Logins(_convert(value, tuple[str, ...], path))
    origin = typing.get_origin(hint)
    if origin in (typing.Union, types.UnionType, Literal, tuple, Mapping):
        return _generic(value, hint, origin, path)
    if isinstance(hint, type) and issubclass(hint, enum.Enum):
        try:
            return hint(value)
        except ValueError:
            names = ", ".join(str(m.value) for m in hint)
            raise _fail(path, f"one of {names}") from None
    if dataclasses.is_dataclass(hint):
        return _section(value, hint, path)
    return _scalar(value, hint, path)


def _generic(value: Any, hint: Any, origin: Any, path: str) -> Any:
    """Converts `value` for an optional, a literal, a tuple or a mapping type, or raises
    `ConfigError` naming `path`."""
    if origin is typing.Union or origin is types.UnionType:
        members = [a for a in typing.get_args(hint) if a is not type(None)]
        if value is None:
            if len(members) == len(typing.get_args(hint)):
                raise _fail(path, "a value")
            return None
        failures = []
        for member in members:
            try:
                return _convert(value, member, path)
            except errors.ConfigError as error:
                failures.append(error)
        # A list is meant for the list member, so its error is the one that helps.
        raise failures[-1] if isinstance(value, list) else failures[0]
    if origin is Literal:
        if value not in typing.get_args(hint) or not isinstance(value, str):
            options = ", ".join(typing.get_args(hint))
            raise _fail(path, f"one of {options}")
        return value
    if origin is tuple:
        if not isinstance(value, list | tuple):
            raise _fail(path, "a list")
        item = typing.get_args(hint)[0]
        return tuple(_convert(v, item, f"{path}[{i}]") for i, v in enumerate(value))
    if not isinstance(value, Mapping):
        raise _fail(path, "an object")
    item = typing.get_args(hint)[1]
    if item is Any:
        return dict(value)
    return {k: _convert(v, item, f"{path}.{k}") for k, v in value.items()}


def _scalar(value: Any, hint: Any, path: str) -> Any:
    """Returns `value` once it fits a boolean, integer, number or string `hint`. A boolean is
    never taken for a number, and an integer given for a float is converted to one."""
    if hint is bool:
        if not isinstance(value, bool):
            raise _fail(path, "a boolean")
        return value
    if hint is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise _fail(path, "an integer")
        return value
    if hint is float:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise _fail(path, "a number")
        # `json.loads` takes `NaN`, which passes every check of a range.
        if not math.isfinite(value):
            raise _fail(path, "a finite number")
        return float(value)
    if hint is str:
        if not isinstance(value, str):
            raise _fail(path, "a string")
        return value
    raise TypeError(f"unsupported type at {path}")


def _section(raw: Any, cls: Any, path: str) -> Any:
    if not isinstance(raw, Mapping):
        raise _fail(path or "config", "an object")
    prefix = f"{path}." if path else ""
    hints = typing.get_type_hints(cls)
    fields = {f.name: f for f in dataclasses.fields(cls)}
    for key in raw:
        if key not in fields:
            raise errors.ConfigError(f"unknown key: {prefix}{key}")
    kwargs: dict[str, Any] = {}
    for name, field in fields.items():
        if name in raw:
            kwargs[name] = _convert(raw[name], hints[name], f"{prefix}{name}")
        elif field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING:
            if not dataclasses.is_dataclass(hints[name]):
                raise errors.ConfigError(f"missing key: {prefix}{name}")
            kwargs[name] = _section({}, hints[name], f"{prefix}{name}")
    return cls(**kwargs)


def parse(raw: Mapping[str, Any]) -> Config:
    """Builds a `Config` from decoded JSON, refusing an unknown key or a value of the wrong type
    with the key's path. `OAKAGENT_DRY_RUN=1` forces `Mode.DRY`."""
    if not isinstance(raw, Mapping):
        raise _fail("config", "an object")
    config = _section(raw, Config, "")
    if envfile.get("OAKAGENT_DRY_RUN") == "1":
        config = dataclasses.replace(config, mode=Mode.DRY)
    return config


def missing(path: Path) -> errors.ConfigError:
    """Returns the error for a home without a config, telling the user to run `oakagent init` or
    pass `--home`."""
    return errors.ConfigError(f"no config at {path}; run oakagent init first, or pass --home")


def confined(settings: Config) -> None:
    """Raises `ConfigError` for a live mode without an image for the VMs, where other people's code
    runs before anything is posted."""
    if settings.mode is Mode.LIVE and not settings.sandbox.capsem_image:
        raise errors.ConfigError(
            "live mode needs sandbox.capsem_image, the image of the VM each session runs in "
            "(docs/capsem.md). To go back to dry mode: oakagent mode dry"
        )


def rooted(settings: Config, home: Path) -> Config:
    """Returns `settings` with the relative secret files resolved against `home`: each provider's
    `api_key_file` and the crosscheck's login files."""
    agents = settings.agents
    providers = {name: p.rooted(home) for name, p in agents.alternates.items()}
    resolved = dataclasses.replace(
        agents, provider=agents.provider.rooted(home), alternates=providers
    )
    crosscheck = settings.crosscheck.rooted(home)
    return dataclasses.replace(settings, agents=resolved, crosscheck=crosscheck)


def load(path: Path) -> Config:
    """Reads and parses the config file. An unreadable file or invalid JSON raises `ConfigError`
    naming `path`."""
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError as exc:
        raise missing(path) from exc
    except OSError as exc:
        raise errors.ConfigError(f"cannot read {path}: {exc.strerror}") from exc
    except ValueError as exc:
        raise errors.ConfigError(f"invalid JSON in {path}: {exc}") from exc
    return parse(raw)

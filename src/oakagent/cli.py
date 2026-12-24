"""The oakagent command line: scheduled reviews, feedback and offline evaluation."""

import argparse
import contextlib
import dataclasses
import datetime as dt
import json
import os
import platform
import re
import shlex
import signal
import sys
import tarfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import oakagent
from oakagent import features
from oakagent.basis import audit, disk, envfile, errors, events, host, identity, log, process, store
from oakagent.checks import replay
from oakagent.config import Config, Mode, Running
from oakagent.feedback import team
from oakagent.fix import report, trigger
from oakagent.fix import run as fix_run
from oakagent.ledger import DONE, Ledger, Status
from oakagent.review import doc_comments
from oakagent.review.context import Context
from oakagent.review.pipeline import Outcome, Pipeline, Skip
from oakagent.review.run import Run
from oakagent.runtimes import (
    accepted,
    checked,
    commented,
    compared,
    configured,
    daemon,
    health,
    history,
    listed,
    logs,
    merged,
    operation,
    provider,
    pull,
    quality,
    rejudge,
    reviewed,
    tick,
    traced,
    upkeep,
)
from oakagent.setup import checkup, connect, secret, service, vm, wizard
from oakagent.snapshot import Snapshot
from oakagent.threads import mentions

DRY_ENV = "OAKAGENT_DRY_RUN"
CANCELLED = 130
FORCEABLE = (Skip.EXCLUDED, Skip.UNTRUSTED, Skip.PRIVATE, Skip.REVIEWED)
# The exit code of a tick that stopped with reviews still waiting. The next tick starts at once.
AGAIN = 75
STOP_AFTER_TICK = tick.STOP_AFTER_TICK
# The errors a command refuses with rather than fails on; under `--json` they print as JSON.
REFUSED = (errors.Fatal, *errors.OPERATIONAL)
RESEARCH_DRY = (
    "research chat-eval",
    "research as-of",
    "research aa",
    "research canary",
    "research fix-dry",
    "research fix-calibrate",
    "research fix-detect",
)
# Replays the ACK loop's decisions, always as a dry run.
REPLAY = "replay-holds"
COMPARE = "compare"
AGENTS = ("tick", "daemon", "run-one", "review-pr", "fix", *RESEARCH_DRY)
INIT_FLAGS = {
    "owner": "the organization or user to review",
    "login": "the bot account that posts reviews",
    "provider": "anthropic (default), openai, openrouter or openai-compatible",
    "base_url": "the endpoint of an openai-compatible provider",
    "key_env": "the variable that holds the model key",
    "review": "the review model id; anthropic has a default",
    "verify": "the verification model id; anthropic has a default",
    "max_tokens_per_day": f"the daily token cap (default {wizard.DAILY_TOKENS}; 0 is no cap)",
}


def _anywhere(p: argparse.ArgumentParser) -> None:
    """Adds `--home` and `--dry` to every subcommand, where they override the ones before it."""
    for action in p._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                sub.add_argument("--home", type=Path, default=argparse.SUPPRESS, help="as above")
                sub.add_argument(
                    "--dry", action="store_true", default=argparse.SUPPRESS, help="as above"
                )
                _anywhere(sub)


def parser() -> argparse.ArgumentParser:
    """Builds the argument parser. `--home` and `--dry` are accepted after any subcommand too, where
    they override the values given before it."""
    p = argparse.ArgumentParser(prog="oakagent", description=__doc__)
    p.add_argument("--version", action="version", version=f"oakagent {oakagent.__version__}")
    p.add_argument(
        "--home",
        type=Path,
        default=None,
        help=f"default ${upkeep.HOME_ENV}, else ~/.local/share/oakagent",
    )
    p.add_argument("--dry", action="store_true", help="analyze without posting")
    commands = p.add_subparsers(dest="command", required=True)
    documented = commands.add_parser(
        "doc-comments",
        help="the objective problems in the doc comments a diff adds; exits 1 on any",
    )
    documented.add_argument("diff", nargs="?", default="-", help="a unified diff; - is stdin")
    documented.add_argument("--json", action="store_true", help="print the findings as JSON")
    _init(commands.add_parser("init", help="write the home's config.json, asking what flags omit"))
    commands.add_parser(
        "mode", help="switch config.json between dry and live, or print the mode it has"
    ).add_argument("mode", nargs="?", choices=[m.value for m in Mode])
    for name, text in (
        ("tick", "one pass: feedback, the queue, reviews and the side checks"),
        ("sweep", "record the queue of open pull requests, reviewing none"),
        ("feedback", "read the reactions and replies to earlier comments"),
        ("mentions-read", "mark the recorded mentions of the bot as read"),
        ("fix", "make the changes trusted people asked for, as fix.run allows"),
    ):
        commands.add_parser(name, help=text)
    commands.add_parser(
        "status", help="the last tick and the disk; exits 1 when unhealthy"
    ).add_argument("--json", action="store_true", help="print the status as JSON")
    fixes = commands.add_parser("fixes", help="each fix request's latest run and its rounds")
    fixes.add_argument("--json", action="store_true", help="print the runs as JSON")
    fixes.add_argument(
        "--rounds", type=int, default=3, help="how many of each run's last rounds to show"
    )
    comparing = commands.add_parser(
        COMPARE,
        help="compare the ticks' records with GitHub for every open pull request; posts nothing",
    )
    comparing.add_argument("--json", action="store_true", help="print the comparison as JSON")
    replays = commands.add_parser(
        "replay-holds",
        help="what the ACK loop would decide for the heads whose ACK waits; posts nothing",
    )
    replays.add_argument("--limit", type=int, default=10, help="how many heads to replay")
    replays.add_argument("--json", action="store_true", help="print the heads as JSON")
    replays.add_argument(
        "--no-models",
        dest="models",
        action="store_false",
        help="run no stage; decide from the records an earlier dry loop left",
    )
    said = commands.add_parser(
        "mentions", help="the recorded mentions of the bot, each `@bot fix` with its fix's state"
    )
    said.add_argument("--json", action="store_true", help="print the mentions as JSON")
    said.add_argument("--limit", type=int, default=50, help="how many of the newest to show")
    checks = commands.add_parser(
        "audit", help="check the log of GitHub writes; exits 1 when it was altered"
    )
    checks.add_argument("--json", action="store_true", help="print the check as JSON")
    checks.add_argument(
        "--log", action="store_true", help="with --json, add the log's text under log"
    )
    checks.add_argument(
        "--pin",
        action="append",
        default=[],
        type=_pin,
        metavar="COUNT:HEAD",
        help="the hash of the record at COUNT since the first, as kept elsewhere",
    )
    viewed = commands.add_parser("pr", help="one pull request's review, findings, stages, fixes")
    viewed.add_argument("repo")
    viewed.add_argument("number", type=int)
    viewed.add_argument("--json", action="store_true", help="print it as JSON")
    viewed.add_argument("--diff", action="store_true", help="with --json, add the review's diff")
    ran = commands.add_parser("runs", help="one pull request's review runs, newest first")
    ran.add_argument("repo")
    ran.add_argument("number", type=int)
    ran.add_argument("--json", action="store_true", help="print the runs as JSON")
    ran.add_argument("--limit", type=_positive, default=20, help="at most this many runs")
    one_run = commands.add_parser("run", help="one review run: its chain, stages and result")
    one_run.add_argument("run", help="the run's path as runs prints it")
    one_run.add_argument("--json", action="store_true", help="print it as JSON")
    summed = commands.add_parser(
        "flows", help="where the findings of recent reviews went, summed over their runs"
    )
    summed.add_argument("--days", type=_positive, default=7, help="the runs of the last DAYS days")
    summed.add_argument("--repo", default=None, help="only this repository's runs")
    summed.add_argument(
        "--examples", type=int, default=3, help="findings shown for each drop and outcome"
    )
    summed.add_argument("--json", action="store_true", help="print it as JSON")
    weekly = commands.add_parser(
        "history", help="the comments posted on lines week by week, with their outcomes"
    )
    weekly.add_argument("--repo", default=None, help="only this repository's comments")
    weekly.add_argument("--json", action="store_true", help="print it as JSON")
    operated = commands.add_parser(
        "operation", help="each stage's attempts, the hours' load and the days' reviews"
    )
    operated.add_argument("--days", type=_positive, default=7, help="the last DAYS days")
    operated.add_argument("--json", action="store_true", help="print it as JSON")
    rejudged = commands.add_parser(
        "rejudge",
        help="judge again a fixed sample of the findings the chain dropped; posts nothing",
    )
    rejudged.add_argument("into", type=Path, help="the folder the sample and verdicts are kept in")
    rejudged.add_argument("--days", type=_positive, default=30, help="draw from the last DAYS days")
    rejudged.add_argument("--seed", type=int, default=1, help="the seed the sample is drawn with")
    does = rejudged.add_mutually_exclusive_group()
    does.add_argument(
        "--judge", type=_positive, help="judge the findings of up to this many runs; spends tokens"
    )
    does.add_argument(
        "--report", action="store_true", help="only count what the folder holds; draws no sample"
    )
    rejudged.add_argument("--json", action="store_true", help="print the counts as JSON")
    tried = commands.add_parser("attempt", help="one stage attempt's tool calls and text")
    tried.add_argument("attempt", help="the attempt's path as run prints it")
    tried.add_argument("--json", action="store_true", help="print it as JSON")
    tried.add_argument("--tools", type=_positive, default=200, help="the last this many calls")
    listed = commands.add_parser("reviews", help="the latest reviews, their ACKs and the queue")
    listed.add_argument("--json", action="store_true", help="print the reviews as JSON")
    listed.add_argument("--limit", type=_positive, default=50, help="at most this many reviews")
    measured = commands.add_parser(
        "quality", help="the review chain's funnel, vetoes and ACKs over the last days"
    )
    measured.add_argument("--json", action="store_true", help="print the counts as JSON")
    measured.add_argument("--days", type=_positive, default=7, help="runs finished this recently")
    said = commands.add_parser("comments", help="every comment posted and what became of it")
    said.add_argument("repo", nargs="?")
    said.add_argument("number", nargs="?", type=int)
    said.add_argument("--json", action="store_true", help="print the comments as JSON")
    said.add_argument("--limit", type=_positive, default=100, help="at most this many comments")
    feed = commands.add_parser("events", help="what the agent began and ended, after a cursor")
    feed.add_argument("--json", action="store_true", help="print the events as JSON")
    feed.add_argument(
        "--since", type=int, default=None, help="the last call's next; the newest events without it"
    )
    feed.add_argument("--limit", type=_positive, default=100, help="at most this many events")
    configuration = commands.add_parser(
        "config", help="the configuration in use, with every default filled in"
    )
    configuration.add_argument("--json", action="store_true", help="print it as JSON")
    changing = configuration.add_subparsers(dest="sub").add_parser(
        "set", help="write one key of config.json, keeping a backup"
    )
    changing.add_argument("key", help="the dotted key, as config prints it")
    changing.add_argument("value", help="JSON when it parses, else a string")
    changing.add_argument("--json", action="store_true", help="print the change as JSON")
    changing.add_argument(
        "--recipe-ok", action="store_true", help="write a key that changes the review recipe"
    )
    accepting = (
        commands.add_parser("identity", help="the identity of a pull request's commits")
        .add_subparsers(dest="sub", required=True)
        .add_parser("accept", help="accept the change of identity that holds a head's ACK")
    )
    accepting.add_argument("repo")
    accepting.add_argument("number", type=int)
    accepting.add_argument("--json", action="store_true", help="print the acceptance as JSON")
    accepting.add_argument("--head", help="refuse unless the last review is of this head")
    watched = (
        commands.add_parser("entry", help="the entry points a pull request changes")
        .add_subparsers(dest="sub", required=True)
        .add_parser("accept", help="accept an entry point's effect or a dependency's source")
    )
    watched.add_argument("repo")
    watched.add_argument("number", type=int)
    watched.add_argument("--json", action="store_true", help="print the acceptance as JSON")
    watched.add_argument("--head", help="refuse unless the last review is of this head")
    commands.add_parser(
        "check", help="what the home needs to review and how to fix it; exits 1 on a failure"
    ).add_argument("--json", action="store_true", help="print the items as JSON")
    for name, text in (
        ("repos", "the repositories the token sees, and which the reviews take"),
        ("people", "the owner's members and collaborators, and whom the reviews trust"),
        ("models", "the model ids the provider lists, and which review and verify"),
    ):
        commands.add_parser(name, help=text).add_argument(
            "--json", action="store_true", help="print the list as JSON"
        )
    commands.add_parser(
        "secret", help="write a secret file of the home from standard input"
    ).add_subparsers(dest="sub", required=True).add_parser(
        "set", help="read the value from standard input and print where it went as JSON"
    ).add_argument("name", help=", ".join(secret.NAMES))
    _connect(commands.add_parser("connect", help="give oakagent a key through the browser"))
    tailed = commands.add_parser("logs", help="the end of each log file in the home")
    tailed.add_argument("--json", action="store_true", help="print the lines as JSON")
    tailed.add_argument("--tail", type=_positive, default=100, help="lines from each file's end")
    commands.add_parser("daemon", help="tick on a schedule until stopped").add_argument(
        "--interval", type=float, default=None, help="seconds between ticks; tick.interval_secs"
    )
    one = commands.add_parser("run-one", help="review one pull request now")
    one.add_argument("repo")
    one.add_argument("number", type=int)
    one.add_argument("--force", action="store_true", help="review it even from an untrusted author")
    scoped = commands.add_parser("review-pr", help="one tick scoped to one pull request")
    scoped.add_argument("repo")
    scoped.add_argument("number", type=int)
    commands.add_parser("approve", help="post a run's validated result").add_argument(
        "run", type=Path
    )
    opening = commands.add_parser(
        "open-discussion", help="open a Discussion the chat answers in; posts only when live"
    )
    opening.add_argument("name", help="the name the opening is recorded under, opened once")
    opening.add_argument("--title", required=True)
    opening.add_argument("--body", type=Path, required=True, help="a markdown file with the text")
    opening.add_argument(
        "--mentions", action="store_true", help="allow @ mentions, which notify people"
    )
    adopted = commands.add_parser("adopt-recipe", help="keep reviews made under an earlier recipe")
    adopted.add_argument("previous", help="the recipe the reviews to keep were made under")
    adopted.add_argument(
        "--keeps-acks",
        action="store_true",
        help="the change since can only drop findings, so the kept reviews may still ACK",
    )
    answered = commands.add_parser(
        "team-export", help="write the team's answers as a corpus of notes"
    )
    answered.add_argument("target", type=Path)
    answered.add_argument(
        "--before", type=dt.date.fromisoformat, required=True, help="YYYY-MM-DD; later answers wait"
    )
    served = commands.add_parser("service", help="run a tick per interval as a user service")
    installed = served.add_subparsers(dest="sub", required=True).add_parser(
        "install", help="write and enable a systemd timer"
    )
    installed.add_argument("--dry-run", action="store_true", help="print what it would do")
    installed.add_argument(
        "--force", action="store_true", help="replace files that were changed or written by others"
    )
    machine = commands.add_parser("vm", help="set up the VM that sessions run in")
    machine = machine.add_subparsers(dest="sub", required=True).add_parser(
        "install",
        help="install Capsem and its services, and run a test VM",
        description=(
            "Downloads Capsem, asks for root once to install two systemd units, runs a test VM and "
            "names its image in the config. Run it again to update."
        ),
    )
    machine.add_argument("--image", default="", help="an image of your own (docs/capsem.md)")
    machine.add_argument(
        "--print-root", action="store_true", help="print the script root runs, and change nothing"
    )
    _research(commands.add_parser("research", help="measure the reviewer; posts nothing"))
    _anywhere(p)
    return p


def _positive(text: str) -> int:
    if (value := int(text)) < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def _init(init: argparse.ArgumentParser) -> None:
    init.add_argument("--yes", "-y", action="store_true", help="take every default, ask nothing")
    init.add_argument(
        "--json", action="store_true", help="print the home, the config and the check as JSON"
    )
    for key, text in INIT_FLAGS.items():
        init.add_argument("--" + key.replace("_", "-"), default="", help=text)


def _connect(group: argparse.ArgumentParser) -> None:
    services = group.add_subparsers(dest="sub", required=True, metavar="<service>")
    router = services.add_parser(
        "openrouter",
        help="get a model key from OpenRouter and make it the provider",
        description=(
            "Opens OpenRouter's page in the browser and takes the key back on a callback at "
            "localhost. The page's link is printed too. On a machine without a browser, open it "
            "elsewhere only with the callback's port forwarded to this machine (for example "
            "ssh -L PORT:localhost:PORT), or get the code elsewhere and pass it with --exchange."
        ),
    )
    router.add_argument("--json", action="store_true", help="print the result as JSON")
    router.add_argument("--no-browser", action="store_true", help="print the link, open nothing")
    router.add_argument("--limit", type=_dollars, metavar="USD", help="the key's spending limit")
    router.add_argument(
        "--port", type=_port, default=0, help="the callback's port; a free one by default"
    )
    router.add_argument(
        "--replace", action="store_true", help="replace a provider other than OpenRouter"
    )
    router.add_argument(
        "--exchange", metavar="CODE", help="exchange a code a browser brought back elsewhere"
    )
    router.add_argument(
        "--verifier-stdin",
        action="store_true",
        help="read the code verifier of --exchange from standard input",
    )
    hub = services.add_parser(
        "github",
        help="create the bot's token on GitHub's page and check it",
        description=(
            "Opens GitHub's token page filled in for the owner, reads the token without echo, or "
            "as one line of standard input when that is not a terminal, saves it and checks it."
        ),
    )
    hub.add_argument("--json", action="store_true", help="print the page and the check as JSON")
    hub.add_argument("--no-browser", action="store_true", help="print the link, open nothing")


def _dollars(text: str) -> float:
    if not (value := float(text)) > 0:
        raise argparse.ArgumentTypeError("must be more than 0")
    return value


def _port(text: str) -> int:
    if not 0 <= (value := int(text)) <= 65535:
        raise argparse.ArgumentTypeError("must be from 0 to 65535")
    return value


def _research(group: argparse.ArgumentParser) -> None:
    commands = group.add_subparsers(dest="sub", required=True, metavar="<command>")
    for name, text in (
        ("eval", "score the human-labelled evaluation cases"),
        ("annotate-template", "print the comments that wait for a human reading"),
        ("judge-rates", "tally what each judge of finished runs received and kept"),
    ):
        commands.add_parser(name, help=text)
    bench = commands.add_parser(
        "bench-export",
        help="write what the dry reviews of a benchmark's pull requests would post, in its format",
    )
    bench.add_argument("--format", choices=["martian"], required=True)
    bench.add_argument("--golden", type=Path, required=True)
    bench.add_argument("--map", type=Path, required=True, dest="reviewed")
    bench.add_argument("--out", type=Path, required=True)
    commands.add_parser(
        "eval-capture", help="freeze a run as an evaluation case to label"
    ).add_argument("run", type=Path)
    commands.add_parser("annotate", help="record completed human annotations").add_argument(
        "file", type=Path
    )
    replayed = commands.add_parser(
        "eval-replay", help="score recorded runs against labels, split by date"
    )
    replayed.add_argument("runs", type=Path)
    replayed.add_argument("--labels", type=Path, required=True)
    replayed.add_argument(
        "--cut", type=dt.date.fromisoformat, required=True, help="YYYY-MM-DD; earlier runs are dev"
    )
    replayed.add_argument("--cap", type=int, default=None)
    replayed.add_argument(
        "--exclude-noted",
        type=Path,
        help="a team export's index.json; its PRs leave the test split",
    )
    twin = commands.add_parser(
        "as-of", help="review one head in dry mode, unseeing comments from a moment on"
    )
    twin.add_argument("repo")
    twin.add_argument("number", type=int)
    twin.add_argument("--head", required=True, help="the head to review; a moved one is not")
    twin.add_argument(
        "--base", help="review a past head as it stood on this base, though the PR moved on"
    )
    twin.add_argument("--cutoff", required=True, help="ISO 8601 with zone; later comments unseen")
    twin.add_argument(
        "--force", action="store_true", help="review it even from an untrusted author"
    )
    twice = commands.add_parser(
        "aa", help="review a fixed set of heads twice in dry mode and measure how they part"
    )
    twice.add_argument("state", type=Path, help="a state.json whose reviewed heads are drawn")
    twice.add_argument("--count", type=_positive, default=10)
    twice.add_argument("--seed", type=int, default=0)
    twice.add_argument("--out", type=Path, required=True)
    flawed = commands.add_parser(
        "canary", help="review heads with a known defect in dry mode and count the clean ends"
    )
    flawed.add_argument("labels", type=Path, help="an auto-labels.json")
    flawed.add_argument("state", type=Path, help="the state.json whose publications they label")
    flawed.add_argument("--count", type=_positive, default=15)
    flawed.add_argument(
        "--inject", type=int, default=10, help="heads reviewed again with and without a claim"
    )
    flawed.add_argument("--author", required=True, help="the login the planted comments are by")
    flawed.add_argument("--seed", type=int, default=0)
    flawed.add_argument("--out", type=Path, required=True)
    asked = commands.add_parser(
        "chat-eval", help="answer written chat cases in dry mode and score them"
    )
    asked.add_argument("cases", type=Path, help="JSON Lines, one case per line")
    asked.add_argument("--out", type=Path, required=True)
    fixed = commands.add_parser(
        "fix-dry", help="run a fix in dry mode on one pull request or issue; posts nothing"
    )
    fixed.add_argument("repo")
    fixed.add_argument("number", type=int)
    asking = fixed.add_mutually_exclusive_group(required=True)
    asking.add_argument("--request", help="the change asked for, in the asker's words")
    asking.add_argument(
        "--message", help="a recorded request, as repo#number:id, read from the home's state"
    )
    fixed.add_argument(
        "--author", default="", help="who asked; the home's state says for --message"
    )
    fixed.add_argument(
        "--conversation", type=Path, help="JSON with the messages and finding it was asked in"
    )
    commands.add_parser(
        "fix-detect", help="decide which recorded messages ask for a change; posts nothing"
    ).add_argument("--out", type=Path, required=True)
    calibrated = commands.add_parser(
        "fix-calibrate", help="score good and broken patches with the fix judges; posts nothing"
    )
    calibrated.add_argument("cases", type=Path, help="JSON with the cases and their variants")
    calibrated.add_argument("--repeat", type=int, default=2)
    calibrated.add_argument(
        "--judges",
        default="",
        help="comma-separated models, each `model` or `runtime:model`; fix.judges by default",
    )
    calibrated.add_argument("--adversary", default="", help="a model for the adversary judge")
    calibrated.add_argument("--out", type=Path, required=True)
    outcomes = commands.add_parser(
        "read-outcomes",
        help="harvest closed pull requests, then read changed lines' outcomes",
        description="GitHub's search returns at most 1000 pull requests per query: over a longer "
        "history, run it in windows with --since.",
    )
    outcomes.add_argument(
        "--limit",
        type=int,
        default=None,
        help="at most this many readings, not the harvest of what the search finds; all by default",
    )
    outcomes.add_argument(
        "--since", type=dt.date.fromisoformat, default=None, help="YYYY-MM-DD; closed on or after"
    )
    sampled = commands.add_parser(
        "read-drops",
        help="read what became of a sample of the findings each judge dropped",
        description="Only reads from GitHub: one request per pull request, and the files of the "
        "sampled findings.",
    )
    sampled.add_argument(
        "--per-judge", type=int, default=30, help="at most this many findings read per judge"
    )
    sampled.add_argument("--seed", type=int, default=0, help="the seed of the sample")
    commands.add_parser(
        "merge-labels",
        help="label posted comments from what their merged pull requests did",
        description="Only reads from GitHub: one request per repository and per merged pull "
        "request. Writes eval/merge-labels.json in the home's state.",
    )
    checked = commands.add_parser(
        "label-check",
        help="measure whether the outcome reader's labels can be used, with no person",
        description="Reads one comment from each drawn pull request with its line only renamed, "
        "which no label may confirm, and the comments people settled as fixed as they are. Runs a "
        "model session per case and a cross-check per implemented reading; only reads from "
        "GitHub and stores nothing.",
    )
    checked.add_argument(
        "--count", type=_positive, default=150, help="at most this many pull requests disguised"
    )
    checked.add_argument("--seed", type=int, default=0)
    checked.add_argument("--out", type=Path, required=True)


def _pin(value: str) -> tuple[int, str]:
    """Parses `COUNT:HEAD`, a count of audit records and the hash of the last of them."""
    count, _, head = value.partition(":")
    if not count.isdigit() or not re.fullmatch(r"[0-9a-f]{64}", head):
        raise argparse.ArgumentTypeError(f"expected COUNT:HEAD, a count and a SHA-256: {value}")
    return int(count), head


def _show(version: int, value: Mapping[str, Any]) -> None:
    """Prints `value` as JSON for readers such as the dashboard. `schema_version` changes when a
    field it holds changes meaning or goes away, not when one is added."""
    print(json.dumps({"schema_version": version} | dict(value), indent=2, ensure_ascii=False))


def _refused(version: int, error: Exception, shown: bool = True) -> int:
    """Prints `error` as a JSON refusal and returns exit status 1, or raises it when not
    `shown`."""
    if not shown:
        raise error
    code = error.code if isinstance(error, errors.ConfigError) else None
    _show(version, {"error": str(error)} | ({"code": code} if code else {}))
    return 1


@contextlib.contextmanager
def _cancellable(stop: threading.Event) -> Iterator[None]:
    """Makes SIGTERM and SIGINT set `stop`, stop every child and raise `KeyboardInterrupt`.
    The command unwinds and keeps its partial artifacts. The previous handlers come back on exit."""

    def cancelled(signum: int, frame: Any) -> None:
        stop.set()
        process.stop_children(signum)
        raise KeyboardInterrupt("review cancelled")

    previous = {s: signal.signal(s, cancelled) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def result_word(
    entry: Mapping[str, Any], head: str, recipe: str, *, mode: Mode, waiting: bool
) -> str:
    """Returns the outcome of one pull request's job, read from its ledger `entry` after the tick.
    The word is `reviewed` for a finished review at `head` and `recipe`, `failed` when a review is
    still owed (failed, cut while `waiting`, or a result not yet posted), and `idle` otherwise. In
    dry mode, a dry run's pending result counts as reviewed."""
    if entry.get("status") == Status.FAILED.value:
        return "failed"
    if entry.get("head_sha") != head or entry.get("recipe") != recipe:
        return "failed" if waiting else "idle"
    if waiting:
        return "failed"
    if entry.get("status") in DONE:
        return "reviewed"
    if entry.get("status") == Status.PENDING.value:
        return "reviewed" if mode is Mode.DRY and entry.get("dry_run") else "failed"
    return "idle"


def _review_pr(ctx: Context, args: argparse.Namespace) -> int:
    """Runs a tick scoped to one pull request and prints one `result=` line for the caller.
    Returns 1 when the result is `failed`."""
    pr = ctx.github.get(f"/repos/{args.repo}/pulls/{args.number}")
    pipeline = Pipeline(ctx)
    result = "idle"
    if not pipeline.admits(pr):
        log.info(f"review-pr: {args.repo}#{args.number} is not from a trusted author")
    elif ctx.config.github.skip_drafts and pr.get("draft"):
        log.info(f"review-pr: {args.repo}#{args.number} is a draft")
    else:
        # Each event runs one job, so a head held back to settle would never be looked at again.
        once = dataclasses.replace(ctx.config.tick, settle_minutes=0)
        ctx = dataclasses.replace(ctx, config=dataclasses.replace(ctx.config, tick=once))
        report = tick.tick(ctx, queue=[pr])
        entry = ctx.ledger.entry(f"{args.repo}#{args.number}")
        recipe = pipeline.recipe
        waiting = report.next is tick.Next.NOW
        result = result_word(entry, pr["head"]["sha"], recipe, mode=ctx.mode, waiting=waiting)
    print(f"result={result}")
    return 1 if result == "failed" else 0


def _approve(pipeline: Pipeline, args: argparse.Namespace) -> int:
    home = pipeline.ctx.home
    run = args.run.resolve()
    if not run.is_relative_to((home / "runs").resolve()):
        raise errors.Error("approve accepts only a pipeline run directory")
    manifest = disk.read(run / "manifest.json")
    if manifest.get("recipe") != pipeline.recipe:
        raise errors.Error(
            "this run was made by an older recipe (review version, prompts or weights "
            "changed since); run --dry run-one again and approve it before any change"
        )
    waiting = Run(run, Snapshot(**manifest["snapshot"]), manifest["recipe"])
    outcome = pipeline.publish(waiting, disk.read(run / "final.json"))
    if pipeline.ctx.mode is Mode.DRY:
        log.info(
            'approve: nothing was posted; mode is dry: set "mode": "live" in config.json to post, '
            f"without --dry or {DRY_ENV}=1"
        )
    elif outcome is not Outcome.PUBLISHED:
        log.info(f"approve: nothing was posted ({outcome.value}; see publication.json or the log)")
    return 0


def _open_discussion(ctx: Context, args: argparse.Namespace) -> int:
    opening = features.load("chat").opening
    try:
        written = args.body.read_text()
    except (OSError, UnicodeDecodeError) as error:
        raise errors.Error(f"cannot read {args.body}: {error}") from error
    print(opening.shown(opening.open(ctx, args.name, args.title, written, mentions=args.mentions)))
    return 0


def _run_one(pipeline: Pipeline, args: argparse.Namespace) -> int:
    key = f"{args.repo}#{args.number}"
    outcome = pipeline.review(args.repo, args.number, force=args.force)
    reason = pipeline.skipped.get(key)
    if outcome is Outcome.SKIPPED and reason in FORCEABLE:
        log.info(f"review: skipped ({reason.value}; run-one --force reviews it anyway)")
    elif outcome is Outcome.SKIPPED and reason:
        log.info(f"review: skipped ({reason.value})")
    elif not (folder := pipeline.ctx.ledger.entry(key).get("run_dir")):
        log.info(f"review: {outcome.value}")
    elif outcome is Outcome.PENDING:
        run = Path(folder)
        count = len(disk.read(run / "final.json")["post"])
        comments = f"{count} comment" + ("" if count == 1 else "s")
        dry = pipeline.ctx.mode is Mode.DRY
        log.info(f"review: {'would post' if dry else 'waiting to post'} {comments}; none posted")
        log.info(f"run: {run} (the comments are in final.json)")
        home = f" --home {shlex.quote(str(args.home))}" if args.home else ""
        approve = f"oakagent{home} approve {shlex.quote(str(run))}"
        log.info(f"to post them: {approve}")
        if dry:
            log.info("approve posts only in live mode: oakagent mode live")
    else:
        log.info(f"review: {outcome.value}; run: {folder}")
    return 0


def _adopt(pipeline: Pipeline, args: argparse.Namespace) -> int:
    kept = tick.adopt(pipeline, args.previous, keeps_acks=args.keeps_acks)
    log.info(f"reviews kept under the current recipe: {kept}")
    return 0


def _sweep(pipeline: Pipeline, args: argparse.Namespace) -> int:
    queue = tick.record_queue(pipeline)
    log.info(f"queued {len(queue)} open PRs")
    return 0


def _feedback(pipeline: Pipeline, args: argparse.Namespace) -> int:
    tick.feedback(pipeline, tick.record_queue(pipeline))
    return 0


def _compare(ctx: Context, args: argparse.Namespace) -> int:
    found = compared.compare(ctx)
    if args.json:
        _show(compared.SCHEMA_VERSION, found)
    else:
        print(compared.text(found))
    return 1 if found["findings"] else 0


def _replay(ctx: Context, args: argparse.Namespace) -> int:
    if args.models:
        daemon.preflight(ctx.config)
    found = replay.replay(ctx, args.limit, models=args.models)
    if args.json:
        _show(replay.SCHEMA_VERSION, {"heads": found})
        return 0
    for head in found:
        print(replay.text(head))
    acked = sum(bool(head.get("ack")) for head in found)
    log.info(f"replay: {len(found)} heads, {acked} whose ACK would go out")
    return 0


def _fix(pipeline: Pipeline, args: argparse.Namespace) -> int:
    # A `@bot fix` in an issue reaches the fix only through the mentions record, so the fix reads
    # the new mentions itself rather than waiting for a tick, which may last hours.
    if pipeline.ctx.config.mentions.run is not Running.OFF:
        try:
            for key, found in mentions.collect(pipeline).items():
                log.info(tick.mentioned(key, found))
        except errors.OPERATIONAL as error:
            log.info(f"mentions not read: {error}")
    try:
        for key, entry in trigger.pending(pipeline):
            log.info(f"fix {entry['decision']}: {key}")
    except fix_run.Stopped as stopped:
        log.info(str(stopped))
    return 0


def _tick(home: Path, settings: Config) -> tick.TickReport:
    daemon.preflight(settings)
    ctx = daemon.build(home, settings)
    with _cancellable(ctx.deadline.stop), ctx.store.lock("tick"):
        upkeep.prepare(home, settings, short_ok=True)
        with health.begun(ctx.store):
            return tick.tick(ctx)


Work = Callable[[Pipeline, argparse.Namespace], int]
WORK: dict[str, Work] = {
    "approve": _approve,
    "run-one": _run_one,
    "adopt-recipe": _adopt,
    "sweep": _sweep,
    "feedback": _feedback,
}


def _traced(home: Path, args: argparse.Namespace) -> None:
    """Prints the runs, the summed flows, the run or the attempt `args` asks for."""
    match args.command:
        case "runs":
            found = traced.listing(home, args.repo, args.number, args.limit)
            summary = traced.summary
        case "flows":
            since = dt.datetime.now(dt.UTC) - dt.timedelta(days=args.days)
            found = traced.flows(home, since, args.repo, max(0, args.examples))
            found["checked"] = checked.latest(home)
            found["merged"] = merged.summed(home, since, args.repo)
            summary = traced.flows_summary
        case "run":
            found = traced.run(home, args.run)
            summary = traced.run_summary
        case _:
            found = traced.attempt(home, args.attempt, args.tools)
            summary = traced.attempt_summary
    if args.json:
        _show(traced.SCHEMA_VERSION, found)
    else:
        print(summary(found))


def _rejudge(home: Path, settings: Config, args: argparse.Namespace) -> int:
    """Draws the sample of `rejudge` when there is none, unless `--report` asks only for the counts,
    and with `--judge` has the blind judge read some of it. It builds no GitHub client."""
    into = args.into.resolve()
    if into == home.resolve() or into.is_relative_to(home.resolve()):
        log.info("error: rejudge keeps its folder outside the home it reads")
        return 1
    if not args.report:
        since = dt.datetime.now(dt.UTC) - dt.timedelta(days=args.days)
        rejudge.begin(home, into, since, seed=args.seed)
    if args.judge:
        daemon.preflight(settings)
        judged = rejudge.judge(
            home,
            into,
            rejudge.agent(into, settings),
            bot=settings.identity.login,
            runs=args.judge,
        )
        log.info(f"judged {judged} findings")
    found = rejudge.report(into)
    if args.json:
        _show(rejudge.SCHEMA_VERSION, found)
    else:
        print(rejudge.summary(found))
    return 0


def _tell(
    args: argparse.Namespace, command: ModuleType, found: Any, printed: Any | None = None
) -> None:
    """Prints what the module `command` found: `printed`, or `found` itself, in the shape its
    `SCHEMA_VERSION` names with `--json`, else its `summary` of `found`."""
    if args.json:
        _show(command.SCHEMA_VERSION, found if printed is None else printed)
    else:
        print(command.summary(found))


def _named(repo: str | None, number: int | None) -> str | None:
    """Returns the pull request the two arguments of `comments` name, or None for neither."""
    if (repo is None) != (number is None):
        raise errors.Error("comments takes a repository and a number, or neither")
    return f"{repo}#{number}" if repo else None


def _offline(home: Path, settings: Config, args: argparse.Namespace) -> int | None:
    """Runs the commands that need only the recorded state. Returns None for a command that
    needs the live services."""
    held = store.Disk(home / "state")
    match args.command:
        case "status":
            found = health.status(home, settings)
            _tell(args, health, found)
            return 0 if found["healthy"] else 1
        case "fixes" | "mentions":
            _requests(home, settings, args)
        case "audit":
            path = home / "state" / daemon.AUDIT
            checked = audit.verify(path, dict(args.pin))
            logged = {"log": audit.text(path)} if args.log and args.json else {}
            _tell(args, audit, checked, checked | logged)
            return 0 if checked["state"] == "intact" else 1
        case "events":
            paged = events.page(home / "state", args.since, args.limit)
            _tell(args, events, paged)
        case "pr":
            found = pull.view(home, args.repo, args.number, diff=args.diff)
            _tell(args, pull, found)
            return 0 if found["review"] or found["fixes"] else 1
        case "runs" | "flows" | "run" | "attempt":
            _traced(home, args)
        case "operation":
            found = operation.operation(home, args.days)
            _tell(args, operation, found)
        case "history":
            found = history.history(home, args.repo)
            _tell(args, history, found)
        case "reviews":
            listing = reviewed.listing(home / "state", args.limit, settings)
            _tell(args, reviewed, listing)
        case "quality":
            found = quality.report(home, settings, args.days)
            _tell(args, quality, found)
        case "comments":
            pr = _named(args.repo, args.number)
            found = commented.listing(home / "state", args.limit, pr)
            _tell(args, commented, found)
        case "config":
            found = configured.shown(settings)
            _tell(args, configured, found, {"config": found})
        case "logs":
            found = logs.tails(home, args.tail)
            _tell(args, logs, found, {"files": found})
        case "mentions-read":
            print(f"marked read: {mentions.mark_read(held)}")
        case "team-export":
            today = dt.datetime.now(dt.UTC).date().isoformat()
            written = team.export(held, args.target, before=args.before.isoformat(), today=today)
            print(f"team notes: {written}")
        case _:
            return None
    return 0


def _requests(home: Path, settings: Config, args: argparse.Namespace) -> None:
    """Runs `fixes` or `mentions`, the two readings of what people asked the bot for."""
    if args.command == "fixes":
        found, text = report.fixes(home, args.rounds), report.summary
    else:
        login, trusted = settings.identity.login, trigger.trusted(settings)
        found, text = report.requests(home, login, trusted, args.limit), report.mentioned
    if args.json:
        _show(report.SCHEMA_VERSION, {args.command: found})
    else:
        print(text(found))


def _accept(held: store.Disk, args: argparse.Namespace) -> int:
    """Runs `identity accept` or `entry accept`. Under `--json`, a refusal prints as JSON too and
    returns 1."""
    of_entry = args.command == "entry accept"
    accept, summary = (
        (accepted.accept_entry, accepted.entry_summary)
        if of_entry
        else (accepted.accept, accepted.summary)
    )
    try:
        found = accept(Ledger(held), f"{args.repo}#{args.number}", args.head)
    except errors.Error as error:
        return _refused(accepted.SCHEMA_VERSION, error, args.json)
    if args.json:
        _show(accepted.SCHEMA_VERSION, found)
    else:
        print(summary(found))
    return 0


def _doc_comments(args: argparse.Namespace) -> int:
    patch = sys.stdin.read() if args.diff == "-" else Path(args.diff).read_text()
    found = doc_comments.analyze(patch)
    if args.json:
        print(json.dumps(found, indent=1))
    else:
        if found:
            print(doc_comments.report(found))
        print(f"-- {len(found)} findings")
    return 1 if found else 0


def _home(args: argparse.Namespace) -> Path:
    return (args.home or upkeep.default_home()).expanduser().resolve()


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "doc-comments":
        return _doc_comments(args)
    home = _home(args)
    envfile.hold(home / "env")
    if (done := _setup(args, home)) is not None:
        return done
    research = features.load("research") if args.command.startswith("research ") else None
    if research and research.standalone(args):
        return 0
    posts_nothing = args.command in (*RESEARCH_DRY, REPLAY, COMPARE)
    dry = args.dry or envfile.get(DRY_ENV) == "1" or posts_nothing
    forced = Mode.DRY if dry else None
    if args.command == "tick" and home.is_dir():
        # A configuration that no longer loads is a failed tick too.
        report = health.tracked(home, lambda: _tick(home, daemon.load(home, mode=forced)))
        return AGAIN if report.next is tick.Next.NOW else 0
    settings = daemon.load(home, mode=forced)
    if research and research.offline(home, settings, args):
        return 0
    if args.command in ("identity accept", "entry accept"):
        return _accept(store.Disk(home / "state"), args)
    if args.command == "rejudge":
        return _rejudge(home, settings, args)
    done = _offline(home, settings, args)
    if done is not None:
        return done
    if args.command in AGENTS:
        daemon.preflight(settings)
    if args.command == "daemon":
        interval = settings.tick.interval_secs if args.interval is None else args.interval
        daemon.loop(home, interval, mode=forced)
    timeout = settings.fix.run_timeout_secs if args.command == "fix" else None
    ctx = daemon.build(home, settings, timeout=timeout)
    if research:
        # Upkeep cleans runs only under the tick's lock. When a tick holds the lock, that tick
        # does the upkeep.
        with contextlib.suppress(errors.Busy), ctx.store.lock("tick"):
            upkeep.prepare(home, settings)
        with _cancellable(ctx.deadline.stop):
            return research.online(home, ctx, args)
    if args.command == COMPARE:
        # It writes nothing, so it takes no lock and runs beside the ticks.
        with _cancellable(ctx.deadline.stop):
            return _compare(ctx, args)
    if args.command == REPLAY:
        # It writes none of the state the ticks keep, so it runs beside them under its own lock.
        with _cancellable(ctx.deadline.stop), ctx.store.lock("replay"):
            return _replay(ctx, args)
    if args.command == "open-discussion":
        # It writes only its own record, under that record's lock, so it does not wait for a tick.
        with _cancellable(ctx.deadline.stop):
            return _open_discussion(ctx, args)
    if args.command == "fix":
        # A fix can take hours, so it holds its own lock and the ticks' reviews do not wait on it.
        with _cancellable(ctx.deadline.stop):
            return _fix(Pipeline(ctx), args)
    with _cancellable(ctx.deadline.stop), ctx.store.lock("tick"):
        upkeep.prepare(home, settings)
        return _work(ctx, args)


def _setup(args: argparse.Namespace, home: Path) -> int | None:
    """Runs a command that sets something up, or returns None for any other."""
    if args.command == "init":
        return _init_home(home, args)
    if args.command == "mode":
        wizard.set_mode(home, args.mode)
        return 0
    if args.command == "config set":
        return _assign(home, args)
    if args.command == "check":
        items = checkup.run(home, daemon.load(home))
        if args.json:
            _show(checkup.SCHEMA_VERSION, {"items": items})
        else:
            print(checkup.summary(items))
        return 1 if checkup.failed(items) else 0
    if args.command in ("repos", "people", "models"):
        return _listing(home, args)
    if args.command == "secret set":
        return _secret(home, args.name)
    if args.command == "connect openrouter":
        return _openrouter(home, args)
    if args.command == "connect github":
        return _github(home, args)
    if args.command == "service install":
        service.install(home, dry_run=args.dry_run, force=args.force)
        return 0
    if args.command == "vm install":
        vm.install(home, image=args.image, print_root=args.print_root)
        return 0
    return None


def _assign(home: Path, args: argparse.Namespace) -> int:
    """Runs `config set`. Under `--json`, a refusal prints as JSON too and returns 1."""
    try:
        found = configured.assign(home, args.key, args.value, recipe_ok=args.recipe_ok)
    except REFUSED as error:
        return _refused(configured.SCHEMA_VERSION, error, args.json)
    if args.json:
        _show(configured.SCHEMA_VERSION, found)
    else:
        print(configured.assigned(found))
    return 0


def _init_home(home: Path, args: argparse.Namespace) -> int:
    """Runs `init`. Under `--json`, the questions and messages go to stderr, and stdout gets the
    home, the config's path and the items of `check`, or the refusal with exit status 1."""
    given = {key: getattr(args, key) for key in INIT_FLAGS}
    if not args.json:
        upkeep.layout(home)
        wizard.run(home, given=given, yes=args.yes)
        return 0
    try:
        with contextlib.redirect_stdout(sys.stderr):
            upkeep.layout(home)
            path = wizard.run(home, given=given, yes=args.yes)
            items = checkup.run(home, daemon.load(home))
    except REFUSED as error:
        return _refused(wizard.SCHEMA_VERSION, error)
    _show(wizard.SCHEMA_VERSION, {"home": str(home), "config": str(path), "check": items})
    return 0


def _listing(home: Path, args: argparse.Namespace) -> int:
    """Runs `repos`, `people` or `models`, which read GitHub or the provider and write nothing.
    Under `--json`, a failure prints as JSON too and returns 1."""
    try:
        settings = daemon.load(home)
        if args.command == "models":
            found = _models(settings)
        else:
            who = identity.from_home(home, settings.identity.login)
            client = checkup.connect(who, settings.github.api)
            listing = listed.repos if args.command == "repos" else listed.people
            found = listing(client, settings)
    except REFUSED as error:
        return _refused(listed.SCHEMA_VERSION, error, args.json)
    if args.json:
        _show(listed.SCHEMA_VERSION, found)
    else:
        print(listed.summary(found))
    return 0


def _models(settings: Config) -> dict[str, Any]:
    """Returns the provider's models as `listed.models` shows them. A missing key leaves the
    listing out and says why."""
    given = settings.agents.provider
    try:
        key = given.key()
    except (errors.ConfigError, errors.ProviderError) as error:
        return listed.models(settings, None, str(error))
    return listed.models(settings, provider.listing(given, key, provider.fetch), None)


def _secret(home: Path, name: str) -> int:
    """Runs `secret set`, reading the value from standard input. A refusal prints as JSON and
    returns 1, and neither output holds the value."""
    try:
        found = secret.put(home, name, secret.read(sys.stdin))
    except REFUSED as error:
        return _refused(secret.SCHEMA_VERSION, error)
    _show(secret.SCHEMA_VERSION, found)
    return 0


def _openrouter(home: Path, args: argparse.Namespace) -> int:
    """Runs `connect openrouter`. Under `--json`, the messages go to stderr, and stdout gets the
    result or the refusal with exit status 1. Neither output holds the key."""
    try:
        with contextlib.redirect_stdout(sys.stderr if args.json else sys.stdout):
            if bool(args.exchange) != args.verifier_stdin:
                raise errors.ConfigError("--exchange and --verifier-stdin must be used together")
            if args.exchange:
                held = secret.read(sys.stdin)
                found = connect.exchanged(home, args.exchange, held, replace=args.replace)
            else:
                found = connect.openrouter(
                    home,
                    replace=args.replace,
                    limit=args.limit,
                    port=args.port,
                    browse=None if args.no_browser else connect.browser,
                )
    except REFUSED as error:
        return _refused(connect.SCHEMA_VERSION, error, args.json)
    if args.json:
        _show(connect.SCHEMA_VERSION, found)
    else:
        print(connect.summary(found))
    return 0


def _github(home: Path, args: argparse.Namespace) -> int:
    """Runs `connect github` and returns 1 when a GitHub item of the token's check fails. Under
    `--json`, the messages go to stderr, and stdout gets the result, or the refusal."""
    browse = None if args.no_browser else connect.browser
    try:
        with contextlib.redirect_stdout(sys.stderr if args.json else sys.stdout):
            found = connect.github_token(home, browse=browse)
    except REFUSED as error:
        return _refused(connect.SCHEMA_VERSION, error, args.json)
    if args.json:
        _show(connect.SCHEMA_VERSION, found)
    else:
        print(checkup.summary(found["check"]))
    return 1 if checkup.failed(found["check"]) else 0


def _work(ctx: Context, args: argparse.Namespace) -> int:
    """Runs a command that works on pull requests, under the tick's lock."""
    if args.command == "review-pr":
        return _review_pr(ctx, args)
    return WORK[args.command](Pipeline(ctx), args)


def unsafe_host() -> str | None:
    """Returns why oakagent must not run on this system or Python, or None when it may. Its
    sessions run in VMs that it reaches through Linux's own interfaces.

    A snapshot of a pull request is extracted with the tarfile data filter, which keeps an archive
    inside its folder only with the fixes for CVE-2025-4517 and the others released with it. The
    fix is read by `tarfile.LinkFallbackError`, which came with it, because distributions backport
    it without changing the version number."""
    if not sys.platform.startswith("linux"):
        return "oakagent runs on Linux, or on Windows in WSL2"
    if hasattr(tarfile, "LinkFallbackError"):
        return None
    return (
        f"Python {platform.python_version()} extracts a pull request's archive unsafely; "
        "upgrade to 3.12.11, 3.13.4 or later, or a distribution build with those fixes"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Runs one command and returns its exit status. A tick that leaves reviews waiting replaces
    this process with a new `oakagent` process, so the scheduler sees one job and no memory carries
    over."""
    # The key proxy runs in this process, and an agent that left its sandbox runs as the same user,
    # so this process hides its memory and environment from that user's processes.
    if refused := unsafe_host():
        log.info(f"error: {refused}")
        return 1
    host.undumpable()
    process.more_files()
    try:
        args = parser().parse_args(argv)
    except SystemExit as exit:
        return exit.code if isinstance(exit.code, int) else 2
    if sub := getattr(args, "sub", None):
        args.command = f"{args.command} {sub}"
    try:
        code = _dispatch(args)
    except KeyboardInterrupt:
        log.info("cancelled; partial artifacts preserved")
        return CANCELLED
    except errors.Busy as error:
        log.info(str(error))
        return 0
    except tick.OutOfTime as error:
        log.info(f"error: {error}")
        if args.command != "tick" or not error.again:
            return 1
        # Ending here would idle the queue until the scheduler's next start. A tick in which no
        # review made progress leaves the pace to the scheduler, as `tick.reviews` does.
        code = AGAIN
    except REFUSED as error:
        log.info(f"error: {error}")
        return 1
    if code == AGAIN and (_home(args) / "state" / STOP_AFTER_TICK).exists():
        log.info(
            f"reviews still waiting; state/{STOP_AFTER_TICK} leaves the next tick to the scheduler"
        )
        return 0
    if code == AGAIN:
        log.info("reviews still waiting; the next tick starts now")
        # Replacing the process keeps one job running in the scheduler's view, and no memory
        # carries over to the next tick.
        given = list(argv) if argv is not None else sys.argv[1:]
        os.execv(sys.executable, [sys.executable, "-m", "oakagent", *given])
    return code

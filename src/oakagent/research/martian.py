"""Dry-run reviews in the data format of the Martian Code Review Benchmark."""

import re
from pathlib import Path
from typing import Any

from oakagent.basis import disk, log
from oakagent.config import Config
from oakagent.memory import privacy
from oakagent.review.publish import compose
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

TOOL = "oakagent"
URL = re.compile(r"github\.com/([^/]+)/([^/]+)/pull/(\d+)")


def _finished(folder: Path) -> Path | None:
    """Returns the latest run that settled a review; run names sort by start time."""
    for run in sorted((p for p in folder.iterdir() if p.is_dir()), reverse=True):
        if (run / "final.json").is_file() and "final_digest" in disk.read(
            run / "manifest.json", {}
        ):
            return run
    return None


def _runs(home: Path) -> dict[str, Path]:
    root = home / "runs"
    return {p.name.lower(): p for p in root.iterdir() if p.is_dir()} if root.is_dir() else {}


def _comments(
    config: Config, home: Path, run: Path, manifest: dict[str, Any], url: str
) -> list[dict[str, Any]]:
    """Returns the comments oakagent would post: the body of its pull-request findings, then each
    inline comment. As publication does, it leaves out a finding that reproduces a private
    corpus."""
    posting = Run(run, Snapshot(**manifest["snapshot"]), manifest["recipe"])
    secret = privacy.guard(
        disk.read(run / "reference-manifest.json", {}), home / "state" / "references"
    )
    post = []
    for c in disk.read(run / "final.json")["post"]:
        if secret and secret.leaks(c["body"]):
            log.info(f"{url}: dropped {c['id']}: reproduces private corpus text")
        else:
            post.append(c)
    body, inline = compose(config, posting, post, secret=secret)
    made = manifest["created_at"]
    return [
        {"path": c.get("path"), "line": c.get("line"), "body": c["body"], "created_at": made}
        for c in ([{"body": body}] if body else []) + inline
    ]


def export(
    home: Path, golden: Path, reviewed: dict[str, str], config: Config
) -> tuple[dict[str, Any], list[str]]:
    """Returns Martian's entries for the golden pull requests whose reviewed pull request
    (`owner/repo#N`, by golden URL) has a finished run, and the URLs of the others."""
    folders = _runs(home)
    data: dict[str, Any] = {}
    missing: list[str] = []
    for path in sorted(golden.glob("*.json")):
        for entry in disk.read(path):
            found = URL.findall(entry["url"])
            target = reviewed.get(entry["url"])
            folder = target and folders.get(target.replace("/", "-").replace("#", "-pr").lower())
            run = _finished(folder) if folder else None
            if run is None or not found:
                missing.append(entry["url"])
                continue
            manifest = disk.read(run / "manifest.json")
            repo_name, number = manifest["snapshot"]["repo"], manifest["snapshot"]["number"]
            data[entry["url"]] = {
                "pr_title": entry.get("pr_title"),
                "original_url": entry.get("original_url"),
                "source_repo": found[0][1],
                "golden_comments": entry.get("comments", []),
                "golden_source_file": path.name,
                "az_comment": entry.get("az_comment"),
                "reviews": [
                    {
                        "tool": TOOL,
                        "repo_name": repo_name,
                        "pr_url": f"https://github.com/{repo_name}/pull/{number}",
                        "review_comments": _comments(config, home, run, manifest, entry["url"]),
                    }
                ],
            }
    return data, missing

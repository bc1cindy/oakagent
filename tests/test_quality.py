import json
import os
import time
from pathlib import Path

import pytest

import stages
import test_traced
from oakagent import cli, config
from oakagent.basis import disk
from oakagent.runtimes import quality

NOW = time.time()
SETTINGS = config.parse(
    stages.MINIMAL | {"models": {"review": "route", "verify": "fast", "names": {"fast": "Fast"}}}
)


def empty(home: Path, name: str, *, age_days: float = 0) -> Path:
    """Writes a run whose samples found nothing, its final record `age_days` old."""
    run = home / "runs/acme-widget-pr6" / name
    disk.write(run / "candidates.json", {"post": [], "suppressed": []})
    disk.write(run / "final.json", {"post": [], "suppressed": []})
    when = NOW - age_days * quality.DAY
    os.utime(run / "final.json", (when, when))
    return run


def at(days_ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(NOW - days_ago * quality.DAY))


def test_the_funnel_counts_each_step_over_recent_runs(tmp_path: Path) -> None:
    full = test_traced.reviewed(tmp_path)
    empty(tmp_path, "recent")
    empty(tmp_path, "old", age_days=30)
    found = quality.report(tmp_path, SETTINGS, 7, now=NOW)
    assert (found["days"], found["runs"]) == (7, 2)
    assert found["funnel"] == {
        "candidates": 4,
        "curator": 3,
        "challenger": None,
        "verify": 2,
        "crosscheck": 1,
        "final": 2,
    }
    assert found["crosscheck"] == {"seen": 2, "vetoed": 1}
    assert found["models"] == {"route": "model-a", "fast": "Fast"}
    os.utime(full / "final.json", (NOW - 9 * quality.DAY,) * 2)
    later = quality.report(tmp_path, SETTINGS, 7, now=NOW)
    assert later["funnel"]["verify"] is None
    assert later["crosscheck"] == {"seen": None, "vetoed": None}
    assert later["models"] == {"route": None, "fast": "Fast"}


def test_acks_split_by_what_their_run_found(tmp_path: Path) -> None:
    full = test_traced.reviewed(tmp_path)
    bare = empty(tmp_path, "recent")
    record = {
        "acme/widget#6": {"posted": True, "at": at(1), "run": str(bare)},
        "acme/widget#5": {
            "posted": True,
            "at": at(2),
            "run": str(full),
            "history": [
                {"posted": True, "at": at(3), "run": str(tmp_path / "runs/gone")},
                {"posted": True, "at": at(20), "run": str(full)},
            ],
        },
        "acme/widget#7": {"posted": False, "at": at(1), "run": str(bare)},
        "acme/widget#8": {"posted": True, "at": at(1)},
    }
    disk.write(tmp_path / "state/acks.json", record)
    assert quality.acked(tmp_path / "state", NOW - 7 * quality.DAY) == {
        "posted": 4,
        "no_candidates": 1,
        "set_aside": 1,
    }


def test_quality_prints_its_json_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    disk.write(tmp_path / "config.json", stages.MINIMAL)
    empty(tmp_path, "recent")
    before = sorted(p for p in tmp_path.rglob("*"))
    assert cli.main(["--home", str(tmp_path), "quality", "--json", "--days", "3"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["schema_version"] == 1 and (printed["days"], printed["runs"]) == (3, 1)
    assert printed["acks"] == {"posted": 0, "no_candidates": 0, "set_aside": 0}
    assert cli.main(["--home", str(tmp_path), "quality"]) == 0
    shown = capsys.readouterr().out
    assert "1 review runs in 7 days" in shown and "final 0" in shown
    assert sorted(p for p in tmp_path.rglob("*")) == before

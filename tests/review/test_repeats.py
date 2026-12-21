import json
from pathlib import Path
from typing import Any

import pytest
from test_rewrite import Rewriter

from oakagent.basis import disk
from oakagent.review import crosscheck, reconcile, repeats
from stages import BOT, World, finding

DATA = Path(__file__).parent / "data" / "own-repeats"


def comments() -> dict[str, Any]:
    return json.loads((DATA / "comments.json").read_text())


def found() -> list[dict[str, Any]]:
    return [
        finding(item["title"], **item) for item in json.loads((DATA / "findings.json").read_text())
    ]


def checked(world: World, said: dict[str, Any], *items: dict[str, Any]) -> dict[str, Any]:
    disk.write(world.run.root / "comments.json", said)
    return repeats.check(world.run, {"post": list(items), "suppressed": []}, BOT)


def test_a_finding_the_bot_already_posted_is_dropped_naming_its_comment(tmp_path: Path) -> None:
    world = World(tmp_path)
    usage, bounds = found()
    result = checked(world, comments(), usage, bounds)
    assert result["post"] == []
    assert [(x["id"], x["repeats"]) for x in result["suppressed"]] == [
        (usage["id"], 1002),
        (bounds["id"], 1001),
    ]
    assert result["suppressed"][1]["reason"] == (
        "repeats the bot's own comment 1001 at src/parse.rs:40"
    )
    record = disk.read(world.run.root / "repeats.json")
    assert record["checked"] == [usage["id"], bounds["id"]]
    assert record["dropped"] == result["suppressed"]


def test_another_defect_on_the_same_line_is_kept(tmp_path: Path) -> None:
    other = finding(
        "Assertion aborts on untrusted input",
        path="src/parse.rs",
        line=40,
        quote="    assert!(end <= input.len());",
        title="Assertion aborts on untrusted input",
        body="`assert!(end <= input.len())` turns an oversized offset in untrusted input into a "
        "process abort; a library parser should return an error the caller can handle.",
    )
    result = checked(World(tmp_path), comments(), other)
    assert result["post"] == [other]
    assert result["suppressed"] == []


def test_a_repeat_of_a_comment_on_a_pull_request_sharing_commits_is_dropped(
    tmp_path: Path,
) -> None:
    # acme/widget#2 got the first comment; this pull request, which carries its commits, the second.
    world = World(tmp_path)
    there = {
        "id": 2027,
        "pull": 2,
        "path": "src/error.rs",
        "line": 27,
        "body": "**ParseError cannot be propagated as an error**\n\n`ParseError` is the public "
        "error `widget::parse` returns, but it implements neither `Display` nor "
        "`std::error::Error`, so callers cannot print it or propagate it with `?` into "
        "`Box<dyn Error>`.",
        "replies": [],
    }
    disk.write(world.run.root / "stack-comments.json", [there])
    again = finding(
        "ParseError lacks Display and Error impls",
        path="src/error.rs",
        line=27,
        title="`ParseError` lacks `Display` and `Error` impls",
        body="`ParseError` implements neither `Display` nor `std::error::Error`, so a caller of "
        "`widget::parse` cannot print it or propagate it with `?` into `Box<dyn Error>`.",
    )
    result = checked(world, {"inline": []}, again)
    assert result["post"] == []
    assert result["suppressed"][0]["reason"] == (
        "repeats the bot's own comment 2027 at src/error.rs:27 on #2"
    )
    assert result["suppressed"][0]["pull"] == 2


def test_someone_else_s_comment_is_left_to_the_curator(tmp_path: Path) -> None:
    said = comments()
    for c in said["inline"]:
        c["user"] = {"login": "alice"}
    items = found()
    assert checked(World(tmp_path), said, *items)["post"] == items


@pytest.mark.parametrize(
    ("hunk", "repeated"),
    [
        ('+let widget = widget::parse("size=0x10")?;', True),
        ("+Each widget is parsed from a list of key=value pairs.", False),
    ],
)
def test_an_outdated_comment_is_found_by_the_line_it_sat_on(
    tmp_path: Path, hunk: str, repeated: bool
) -> None:
    said = comments()
    [usage] = [c for c in said["inline"] if c["path"] == "docs/usage.md"]
    usage |= {"line": None, "original_line": 40, "diff_hunk": hunk}
    item = found()[0]
    assert bool(checked(World(tmp_path), said, item)["suppressed"]) is repeated


def test_a_pull_request_level_finding_is_left_to_publication(tmp_path: Path) -> None:
    item = found()[0] | {"scope": "pr"}
    assert checked(World(tmp_path), comments(), item)["post"] == [item]


def own(path: str, line: int, title: str, body: str) -> dict[str, Any]:
    comment = {"id": 7, "user": {"login": BOT.login}, "path": path, "line": line}
    return comment | {"original_line": line, "body": f"**{title}**\n\n{body}"}


def test_a_rescued_rewording_is_not_posted_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: None)
    agent = Rewriter(
        World(tmp_path, {"review": {"rewrite_wording": True}}),
        rewrite=lambda c: {"id": c["id"], "title": "Bad result returned", "body": "corrected"},
    )
    said = own("a.rs", 1, "Bad result returned", "corrected: a bad result is returned")
    disk.write(agent.world.run.root / "comments.json", {"inline": [said]})
    final = agent.review()
    assert agent.count("review-rewrite") == 1
    assert final["post"] == []
    assert final["suppressed"][-1]["repeats"] == 7


def test_the_review_drops_what_the_curator_kept_of_its_own_comment(tmp_path: Path) -> None:
    world = World(tmp_path)
    said = own("a.rs", 1, "Bad result returned", "a bad result is returned to callers")
    disk.write(world.run.root / "comments.json", {"inline": [said]})
    item = finding("a bad result is returned", title="Bad result returned")
    final = reconcile.run(world.context(), world.run, world.run.snapshot, world.candidates(item))
    assert final["post"] == []
    assert final["suppressed"] == [
        {
            "id": item["id"],
            "finding": item["body"],
            "reason": "repeats the bot's own comment 7 at a.rs:1",
            "repeats": 7,
            "pull": None,
        }
    ]

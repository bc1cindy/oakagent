import time

import pytest

import vault
from oakagent import config
from oakagent.basis import errors, identity, okf, repository
from oakagent.memory import decisions

NYGARD = (
    "# 7. Post only with proof\n\n## Status\n\nAccepted\n\n## Context\n\nWhy.\n\n"
    "## Decision\n\nA finding is posted only with proof.\n\n"
    "Proof is a failing test or a cited line.\n\n## Consequences\n\nFewer comments.\n"
)
MADR = (
    "---\nstatus: accepted\n---\n# Use YAML front matter\n\n"
    "## Decision Outcome\n\nChosen option: YAML.\n"
)


def test_a_nygard_record_gives_its_title_status_and_decision_lines():
    r = decisions.parse("docs/adr/0007-proof.md", NYGARD)
    assert (r.number, r.title, r.status) == (7, "Post only with proof", "stable")
    assert (
        r.decision
        == "A finding is posted only with proof.\n\nProof is a failing test or a cited line."
    )
    assert (r.first, r.last) == (13, 15)


def test_a_madr_record_reads_its_front_matter_status():
    assert decisions.parse("docs/decisions/0002-yaml.md", MADR).status == "stable"


def test_front_matter_status_wins_over_a_status_heading():
    text = MADR.replace("# Use", "## Status\n\nRejected\n\n# Use")
    assert decisions.parse("adr/0002-yaml.md", text).status == "stable"


@pytest.mark.parametrize(
    "said,status",
    [
        ("Proposed", "draft"),
        ("Superseded by [ADR-0012](0012-x.md)", "deprecated"),
        ("Deprecated", "deprecated"),
        ("Rejected", None),
        ("APPROVED on 2026-01-02", "stable"),
    ],
)
def test_statuses_map_to_concept_statuses(said, status):
    assert decisions.parse("adr/0007-p.md", NYGARD.replace("Accepted", said)).status == status


def test_a_superseded_record_names_its_successor():
    text = NYGARD.replace("Accepted", "Superseded by [ADR-0012](0012-x.md)")
    assert decisions.parse("adr/0007-p.md", text).successor == "0012-x.md"


def test_crlf_and_a_bom_still_parse():
    r = decisions.parse("adr/0007-p.md", "﻿" + NYGARD.replace("\n", "\r\n"))
    assert r.status == "stable" and r.decision.startswith("A finding is posted")


@pytest.mark.parametrize(
    "text,reason",
    [
        (NYGARD.replace("Accepted", "Maybe"), "status"),
        (NYGARD.replace("## Decision", "## Choice"), "decision"),
    ],
)
def test_unreadable_records_are_refused_with_a_reason(text, reason):
    with pytest.raises(errors.ContractError, match=reason):
        decisions.parse("adr/0007-p.md", text)


@pytest.mark.parametrize(
    "path,expected",
    [
        ("docs/adr/0001-x.md", True),
        ("docs/adr/README.md", False),
        ("docs/adr/Index.md", False),
        ("docs/adr/template.md", False),
        ("docs/adr/0000-template.md", False),
    ],
)
def test_reserved_names_are_not_records(path, expected):
    assert decisions.is_record(path) is expected


def test_discovery_reads_the_base_commit_and_skips_reserved_names(tmp_path):
    work = vault.repo(
        tmp_path / "work",
        {
            "docs/adr/0007-proof.md": NYGARD,
            "docs/adr/README.md": "# ADRs\n",
            "docs/adr/0003-old.md": NYGARD.replace("Accepted", "Superseded by [x](0007-proof.md)"),
            "docs/adr/0009-bad.md": "# Nothing\n",
            "docs/adr/0010-no.md": NYGARD.replace("Accepted", "Rejected"),
            "src/adr/0001.md": NYGARD,
        },
    )
    (tmp_path / "remote/acme").mkdir(parents=True)
    vault.git(work, "clone", "-q", "--bare", str(work), str(tmp_path / "remote/acme/widget"))
    git = repository.Repository(
        tmp_path / "cache",
        "acme/widget",
        identity.Token("bot", ""),
        remote=f"file://{tmp_path / 'remote'}",
    )
    git.fetch()
    found = decisions.discover(git, vault.git(work, "rev-parse", "HEAD"), config.Decisions().paths)
    assert [r.path for r in found.records] == ["docs/adr/0003-old.md", "docs/adr/0007-proof.md"]
    assert [r.path for r in decisions.in_force(found)] == ["docs/adr/0007-proof.md"]
    assert found.warnings == (
        {"document": "docs/adr/0009-bad.md", "error": "no recognised status"},
    )


def test_a_concept_is_lenient_okf_with_its_source_at_the_base_and_footnoted_guidance():
    r = decisions.parse("docs/adr/0007-proof.md", NYGARD)
    text = decisions.concept(
        r, "https://github.com/acme/widget", "b" * 40, "2026-10-24T00:00:00+00:00"
    )
    values = okf.frontmatter(text)
    assert (values["type"], values["status"], values["title"]) == (
        "decision",
        "stable",
        "Post only with proof",
    )
    assert values["sources"][0]["resource"] == (
        "https://github.com/acme/widget/blob/" + "b" * 40 + "/docs/adr/0007-proof.md#L13-L15"
    )
    assert text.count("[^1]") >= 3


def test_the_default_paths_are_the_conventional_directories():
    assert config.Decisions().paths == (
        "docs/adr/*.md",
        "docs/adrs/*.md",
        "docs/decisions/*.md",
        "doc/adr/*.md",
        "adr/*.md",
        "decisions/*.md",
    )


@pytest.mark.parametrize(
    "said",
    ["**Accepted**", "- Accepted", "* Accepted", "Status: Accepted", "* Status: accepted"],
)
def test_a_decorated_status_line_still_reads(said):
    assert decisions.parse("adr/0007-p.md", NYGARD.replace("Accepted", said)).status == "stable"


def test_a_madr_2_status_bullet_reads_without_a_status_heading():
    text = (
        "# Use YAML\n\n* Status: superseded by [ADR-0005](0005-x.md)\n* Date: 2026-01-02\n\n"
        "## Decision Outcome\n\nChosen option: YAML.\n"
    )
    r = decisions.parse("docs/decisions/0002-yaml.md", text)
    assert (r.status, r.successor) == ("deprecated", "0005-x.md")


def origin(tmp_path, files):
    work = vault.repo(tmp_path / "work", files)
    (tmp_path / "remote/acme").mkdir(parents=True)
    vault.git(work, "clone", "-q", "--bare", str(work), str(tmp_path / "remote/acme/widget"))
    git = repository.Repository(
        tmp_path / "cache",
        "acme/widget",
        identity.Token("bot", ""),
        remote=f"file://{tmp_path / 'remote'}",
    )
    git.fetch()
    return git, vault.git(work, "rev-parse", "HEAD")


def test_a_record_starting_with_blank_lines_keeps_its_line_numbers(tmp_path):
    git, sha = origin(tmp_path, {"docs/adr/0007-proof.md": "\n\n" + NYGARD})
    [r] = decisions.discover(git, sha, config.Decisions().paths).records
    assert (r.first, r.last) == (15, 17)


def test_a_pattern_star_does_not_cross_a_folder(tmp_path):
    git, sha = origin(
        tmp_path, {"docs/adr/0007-proof.md": NYGARD, "docs/adr/archive/0001.md": NYGARD}
    )
    found = decisions.discover(git, sha, config.Decisions().paths)
    assert [r.path for r in found.records] == ["docs/adr/0007-proof.md"]


@pytest.mark.parametrize(
    ("line", "title"),
    [("# a b", "a b"), ("## a ##  ", "a"), ("# a#", "a"), ("#  ##", ""), ("# a # b", "a # b")],
)
def test_a_heading_is_read_without_its_marks(line: str, title: str) -> None:
    found = decisions.HEADING.match(line)
    assert found and found[2] == title


def test_a_heading_with_a_long_gap_is_read_at_once() -> None:
    began = time.process_time()
    assert decisions.HEADING.match("# a" + " " * 100_000 + "b")
    assert time.process_time() - began < 5

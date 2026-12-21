from importlib import resources
from pathlib import Path
from string import Template

import pytest

from oakagent import prompts
from oakagent.basis import errors
from oakagent.basis.prompts import Prompts
from oakagent.review import gate, recheck, reconcile, verify


def names(folder: str) -> list[str]:
    root = resources.files(prompts) / folder
    return sorted(p.name.removesuffix(".md") for p in root.iterdir() if p.name.endswith(".md"))


def test_bot_substituted() -> None:
    body = prompts.contract("comment-converse", bot="reviewer-bot")
    assert "reviewer-bot" in body
    assert "oakagent" not in body


def test_all_contracts_load() -> None:
    assert len(names("contracts")) == 35
    assert len(names("messages")) == 40
    for name in names("contracts"):
        assert "oakagent" not in prompts.contract(name, bot="reviewer-bot")
    for name in names("messages"):
        assert "oakagent" not in prompts.message(name, bot="reviewer-bot")


def test_rust_guidance_separate() -> None:
    assert "cargo test" not in prompts.contract("review-commit", bot="x")
    assert "crate" not in prompts.contract("review-commit", bot="x")
    assert "cargo test" in prompts.language("rust")
    assert "Never run a whole crate's or the workspace's tests." in prompts.language("rust")


def test_the_commit_sample_checks_doc_comments() -> None:
    assert "doc comment the commit adds or" in prompts.contract("review-commit", bot="x")


def test_unknown_placeholder_fails() -> None:
    with pytest.raises(KeyError):
        Template("$other").substitute(bot="x")


def test_digest_ignores_bot_and_order() -> None:
    assert prompts.digest(["review-fuzzy", "messages/review-fuzzy"]) == prompts.digest(
        ["messages/review-fuzzy", "review-fuzzy"]
    )
    assert prompts.digest(["review-fuzzy"]) != prompts.digest(["review-commit"])


def test_generation_names_exist() -> None:
    assert prompts.digest(prompts.GENERATION)


@pytest.fixture
def packaged():
    yield
    prompts.configure(None)


def test_an_override_replaces_a_contract(tmp_path: Path, packaged: None) -> None:
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts/review-curate.md").write_text("Curate as $bot.\n")
    before = prompts.digest(["review-curate"])
    prompts.configure(tmp_path)
    assert prompts.contract("review-curate", bot="b") == "Curate as b.\n"
    assert prompts.digest(["review-curate"]) != before
    assert prompts.contract("review-challenge", bot="b") != ""


def test_an_override_with_no_packaged_counterpart_fails(tmp_path: Path, packaged: None) -> None:
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts/review-curat.md").write_text("x\n")
    with pytest.raises(errors.ConfigError, match="review-curat"):
        prompts.configure(tmp_path)


def test_a_missing_override_directory_fails(tmp_path: Path, packaged: None) -> None:
    with pytest.raises(errors.ConfigError):
        prompts.configure(tmp_path / "absent")


def test_an_override_with_a_bad_placeholder_fails_at_load(tmp_path: Path, packaged: None) -> None:
    (tmp_path / "messages").mkdir()
    (tmp_path / "messages/reconcile.md").write_text("costs $5\n")
    with pytest.raises(errors.ConfigError, match=r"messages/reconcile\.md"):
        prompts.configure(tmp_path)


def test_prompts_still_load_from_oakagent() -> None:
    for name in names("contracts"):
        assert prompts.contract(name, bot="b")
    for name in names("messages"):
        assert prompts.message(name, bot="b")
    assert prompts.languages() == names("languages")


def test_the_loader_reads_any_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = tmp_path / "texts"
    for folder in ("contracts", "messages", "languages"):
        (package / folder).mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "contracts/greet.md").write_text("Hello from $bot.\n")
    monkeypatch.syspath_prepend(tmp_path)
    loader = Prompts("texts")
    assert loader.contract("greet", bot="b") == "Hello from b.\n"
    assert loader.names() == ["greet"]
    assert loader.digest(["greet"]) != prompts.digest(["review-curate"])


def test_the_verifier_contract_names_every_grounds() -> None:
    body = prompts.contract("review-verify", bot="x")
    message = prompts.message("review-verify", bot="x")
    listed = [line.split("`")[1] for line in body.splitlines() if line.startswith("- `")]
    values = [grounds.value for grounds in gate.Grounds]
    assert listed == values
    assert "grounds one of " + ", ".join(values) + "." in message
    assert "`consequence`" in body and "`team_notes`" in body


KEYWORDS = {
    "type",
    "properties",
    "required",
    "items",
    "additionalProperties",
    "enum",
    "const",
    "minItems",
    "maxItems",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "description",
    "x-aliases",
    "x-ids",
}


def keywords(schema: object) -> set[str]:
    if not isinstance(schema, dict):
        return set()
    found = set(schema)
    for name in ("items", "additionalProperties"):
        found |= keywords(schema.get(name))
    for item in schema.get("properties", {}).values():
        found |= keywords(item)
    return found


def test_every_contract_has_a_schema_the_harness_reads_whole() -> None:
    for name in names("contracts"):
        assert keywords(prompts.schema(name)) <= KEYWORDS, name
    assert prompts.schema("review-challenge") == prompts.schema("review-curate")


def test_the_curator_and_challenger_name_every_code_the_schema_allows() -> None:
    allowed = prompts.schema("review-curate")["properties"]["suppressed"]["items"]
    assert allowed["properties"]["code"]["enum"] == list(reconcile.CODES)
    assert set(reconcile.CODES) >= recheck.SAID
    for name in ("review-curate", "review-challenge"):
        body = prompts.contract(name, bot="x")
        listed = [line.split("`")[1] for line in body.splitlines() if line.startswith("- `")]
        assert listed == list(reconcile.CODES), name
    dismissals = prompts.schema("review-verify")["properties"]["verdicts"]["items"]
    assert dismissals["properties"]["code"]["enum"] == list(verify.DISMISSALS)

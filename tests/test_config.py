import ast
import dataclasses
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from oakagent import config, prompts
from oakagent.basis import config as coreconfig
from oakagent.basis import errors, text
from oakagent.basis.privacy import Visibility

MINIMAL = {
    "identity": {"login": "reviewer-bot"},
    "github": {"owner": "acme"},
    "models": {"review": "test/model-a", "verify": "test/model-b"},
}
EVERY_CORE_KEY = {
    "identity": {"login": "reviewer-bot"},
    "github": {"owner": "acme", "api": "https://github.example.com/api/v3"},
    "models": {
        "review": "r",
        "verify": "v",
        "crosscheck": "c",
        "crosscheck_reasoning": "low",
        "crosscheck_fallback": "none",
        "crosscheck_fallback_model": "f",
        "names": {"r": "R"},
        "stages": {"review-curate": "x/y"},
    },
    "agents": {
        "runtime": "opencode",
        "binary": "/bin/oc",
        "provider": {
            "id": "p",
            "npm": "n",
            "base_url": "http://localhost:1/v1",
            "api_key_env": "K",
            "options": {"a": [1]},
        },
        "tool_paths": ["~/bin"],
        "retries": 0,
        "timeout_secs": 10,
        "decision_timeout_secs": 5,
        "hang_secs": 3,
        "context_windows": {"x/y": 9},
        "temperatures": {"o/m": None, "o/n": 1},
    },
    "sandbox": {
        "hidden": ["/h"],
        "private_egress": ["registry.example"],
    },
    "limits": {
        "max_process_mb": 1,
        "max_agent_mb": 2,
        "max_stage_mb": 3,
        "shed_below_memory_pct": 4,
        "min_free_gb": 5,
        "min_free_memory_pct": 6,
        "nix_gc_below_gb": 7,
        "nix_gc_target_gb": 8,
        "max_session_requests": 9,
        "keep_closed_days": 10,
        "keep_runs_per_pr": 11,
    },
    "crosscheck": {
        "timeout_secs": 1,
        "codex_auth_file": "/a",
        "claude_token_file": "/t",
        "claude_hosts": ["claude.example:8443"],
    },
}


@pytest.mark.parametrize(
    ("raw", "parsed", "behavior"),
    [
        (
            json.loads(Path("config.example.json").read_text()),
            "904f02e591b35457b6c3f21f09899a18d9396492cd812c086ef2a370e3fc9b8d",
            "e3a19110f912a6751e890f071acc14e11fafb75904174cc4e0bcb6f4219de863",
        ),
        (
            MINIMAL,
            "a9ff8bbc0e6215222a4c0b74ed70d0aea67d0affba3ca008bd0c00b04d583416",
            "7056f205bfb8b7f731a3205be8bb1b0a945e90961edf479551ac591027865790",
        ),
        (
            EVERY_CORE_KEY,
            "4845bcb2ab13780ddf183d7def8b42d88887576b03b15790a1c0d5d0c9da0b0d",
            "fbac8dc6e36ad6cefcad72e045341265e2f962bd68b59d402e3835bf43db1741",
        ),
    ],
)
def test_every_existing_key_still_parses(raw, parsed, behavior):
    settings = config.parse(raw)
    agents = settings.agents
    moved = (settings.identity, agents, agents.provider, settings.sandbox, settings.limits)
    assert {type(section).__module__ for section in (*moved, settings.crosscheck)} == {
        coreconfig.__name__
    }
    assert isinstance(settings.models, coreconfig.Models)
    # Pinned before the core sections moved: every field left, default and value is as it was.
    # `api_key_file` and `identity.previous_logins` came later and keep their defaults here, so the
    # pin leaves them out.
    plain = config._plain(settings)
    assert plain["identity"].pop("previous_logins") == []
    assert plain["agents"]["provider"].pop("api_key_file") is None
    assert plain.pop("egress") == {"allow": list(coreconfig.HOSTS), "stages": {}}
    assert plain["github"].pop("vouch_file") == ".github/VOUCHED"
    # COLLABORATOR left the trusted associations later; the key is outside the recipe.
    assert plain["github"]["review_associations"] == ["OWNER", "MEMBER"]
    plain["github"]["review_associations"] = ["OWNER", "MEMBER", "COLLABORATOR"]
    # `followup.per_tick` left later, with the limit it set; the key is outside the recipe. It sat
    # first in its section.
    assert "per_tick" not in plain["followup"]
    plain["followup"] = {"per_tick": 3} | plain["followup"]
    # The Capsem backend came later; its keys keep their defaults here.
    capsem = {
        key: plain["sandbox"].pop(key)
        for key in (
            "capsem_image",
            "capsem_router",
            "capsem_router_port",
            "capsem_home",
            "capsem_registry_ca",
            "capsem_provided",
        )
    }
    assert capsem == {
        "capsem_image": "",
        "capsem_router": "/run/boxrouter/ctl.sock",
        "capsem_router_port": 80,
        "capsem_home": "",
        "capsem_registry_ca": "",
        "capsem_provided": [],
    }
    vm = {key: plain["sandbox"].pop(key) for key in ("vm_memory_mb", "vm_cpus", "vm_disk_mb")}
    assert vm == {
        "vm_memory_mb": 2048,
        "vm_cpus": 2,
        "vm_disk_mb": 8192,
    }
    # The conversations' experiments came later, off by default.
    experiments = {
        key: plain["conversations"].pop(key)
        for key in ("experiments", "max_experiments", "experiment_secs")
    }
    assert experiments == {"experiments": "off", "max_experiments": 2, "experiment_secs": 300}
    # The bound on replies to a deferred finding came later.
    assert plain["followup"].pop("max_rounds") == 2
    # Resolving what the head or a maintainer settled, and reading outside the ACK, came later.
    assert (plain["followup"].pop("resolve_settled"), plain["followup"].pop("sweep")) == ("off", 0)
    # The Codex login's default moved into the home later.
    login = plain["crosscheck"]["codex_auth_file"]
    plain["crosscheck"]["codex_auth_file"] = {"codex/auth.json": "~/.codex/auth.json"}.get(
        login, login
    )
    # The hosts a Codex check reached left later, when its login moved behind the key proxy.
    login = plain["crosscheck"]
    plain["crosscheck"] = {key: login[key] for key in list(login)[:3]} | {
        "codex_hosts": ["codex.example"]
        if "crosscheck" in raw
        else ["chatgpt.com", "auth.openai.com", "api.openai.com"],
        "claude_hosts": login["claude_hosts"],
    }
    # The build cache left later; its keys sat before the last one of their section.
    repos = plain["runners"].pop("repos")
    assert not any("build_cache" in key for key in plain["runners"])
    plain["runners"] |= {"build_cache": "", "build_cache_size": "20G", "repos": repos}
    # The ACK loop came later, off by default and outside the recipe.
    assert plain.pop("ackloop") == {"run": "off", "check_secs": 900, "post_notes": False}
    # The Discussion the bot opens came later, recorded by default and outside the recipe.
    opening = plain.pop("opening")
    assert opening == {"run": "dry", "repo": "", "category": "General"}
    # The web as a source of chat answers came later, off by default and outside the recipe.
    assert plain["chat"].pop("web") is False
    # The conversations answered during the reviews came later, outside the recipe.
    assert plain["tick"].pop("converse_secs") == 300
    # The guard's keys came later too, and are the only part of the recipe that changed.
    behaved = settings.behavior()
    for shown in (plain, behaved):
        # Private corpora became opt-in later, which changed the recipe of every config that
        # leaves `review.private_references` out.
        assert shown["review"]["private_references"] is False
        shown["review"]["private_references"] = True
        # One limit on a review's findings replaced two, which doubled the default of a config
        # that leaves `review.max_findings_per_review` out.
        asked = "max_findings_per_review" in (raw.get("review") or {})
        if not asked and "max_findings_per_review" in shown["review"]:
            assert shown["review"]["max_findings_per_review"] == 10
            shown["review"]["max_findings_per_review"] = 5
        assert shown["review"].pop("entry_points") == list(config.ENTRY_POINTS)
        assert shown["review"].pop("hidden_code_exclude") == list(config.HIDDEN_CODE_EXCLUDE)
    assert text.digest(plain) == parsed
    assert text.digest(behaved) == behavior


@pytest.mark.parametrize(
    "section", ["identity", "agents", "models", "sandbox", "limits", "crosscheck"]
)
def test_an_unknown_key_is_still_an_error(section):
    raw = {**EVERY_CORE_KEY, section: {**EVERY_CORE_KEY[section], "bogus": 1}}
    with pytest.raises(errors.ConfigError, match=rf"unknown key: {section}\.bogus"):
        config.parse(raw)
    with pytest.raises(errors.ConfigError, match=r"unknown key: agents\.provider\.bogus"):
        config.parse({**MINIMAL, "agents": {"provider": {"bogus": 1}}})


@pytest.mark.parametrize(("section", "key"), [("ack", "window"), ("typos", "enabled")])
def test_a_pre_release_key_is_unknown(section, key):
    with pytest.raises(errors.ConfigError, match=rf"unknown key: {section}\.{key}$"):
        config.parse({**MINIMAL, section: {key: True}})


def test_core_sections_import_nothing_from_the_reviewer():
    imported = []
    for node in ast.walk(ast.parse(Path(coreconfig.__file__).read_text())):
        if isinstance(node, ast.Import):
            imported += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert not node.level
            imported += [f"{node.module}.{alias.name}" for alias in node.names]
    outside = [n for n in imported if n.split(".")[0] not in sys.stdlib_module_names]
    assert outside == ["oakagent.basis.egress", "oakagent.basis.envfile", "oakagent.basis.errors"]


def test_stage_settings_take_the_sections_a_stage_reads():
    settings = config.parse(EVERY_CORE_KEY)
    stage = config.stage_settings(settings)
    assert (stage.agents, stage.sandbox, stage.limits, stage.login) == (
        settings.agents,
        settings.sandbox,
        settings.limits,
        "reviewer-bot",
    )


@pytest.mark.parametrize(
    "stage", [*(n for n in prompts.names() if "/" not in n), "review-other", "chat"]
)
def test_each_stage_gets_the_model_temperature_and_timeout_it_got_before(stage):
    deciding = {
        "review-curate",
        "review-challenge",
        "review-verify",
        "review-rewrite",
        "review-crosscheck",
        "review-recheck",
        "review-defer",
        *(
            f"comment-{c}{v}"
            for c in ("description", "decisions", "commits", "converse", "chat")
            for v in ("", "-verify")
        ),
        "comment-converse-blind",
    }
    settings = config.parse(
        {
            **EVERY_CORE_KEY,
            "models": {
                **EVERY_CORE_KEY["models"],
                "stages": {"review-curate": "x/y", "review-fuzzy": "x/z"},
            },
        }
    )
    models = settings.models
    verifying = stage in ("review-verify", "review-fuzzy")
    model = models.stages.get(stage, models.verify if verifying else models.review)
    limit = float(settings.agents.timeout_secs)
    if stage in deciding:
        limit = min(limit, settings.agents.decision_timeout_secs)
    temperature = 0.8 if stage == "review-commit" else 0
    stage_settings = config.stage_settings(settings)
    chosen = (
        stage_settings.model_for(stage),
        stage_settings.temperature_for(stage),
        stage_settings.timeout_for(stage),
    )
    assert chosen == (model, temperature, limit)
    assert [type(value) for value in chosen] == [str, type(temperature), type(limit)]
    assert stage_settings.unchanged == ("repo", "context", "instructions")


def test_unknown_key_named():
    with pytest.raises(errors.ConfigError, match=r"review\.sampels"):
        config.parse({**MINIMAL, "review": {"sampels": 3}})


def test_missing_login():
    raw = {**MINIMAL, "identity": {}}
    with pytest.raises(errors.ConfigError, match=r"missing key: identity\.login"):
        config.parse(raw)


def test_missing_section_names_required_key():
    raw = {k: v for k, v in MINIMAL.items() if k != "models"}
    with pytest.raises(errors.ConfigError, match=r"models\.review"):
        config.parse(raw)


def test_defaults_match_source():
    parsed = config.parse(MINIMAL)
    assert parsed.review.samples == 2
    assert parsed.tick.max_posts == 5
    assert (parsed.ack.run, parsed.ack.quiet_hours, parsed.ack.per_day) == (
        config.Running.OFF,
        12,
        3,
    )
    assert parsed.typos.max_lines == 350
    assert parsed.github.review_associations == ("OWNER", "MEMBER")
    assert parsed.mode is config.Mode.DRY


def test_example_parses():
    config.load(Path("config.example.json"))


def test_dry_env(monkeypatch):
    monkeypatch.setenv("OAKAGENT_DRY_RUN", "1")
    assert config.parse({**MINIMAL, "mode": "live"}).mode is config.Mode.DRY


def test_live_without_env(monkeypatch):
    monkeypatch.delenv("OAKAGENT_DRY_RUN", raising=False)
    assert config.parse({**MINIMAL, "mode": "live"}).mode is config.Mode.LIVE


def test_lists_become_tuples():
    raw = {**MINIMAL, "github": {"owner": "acme", "skip_authors": ["alice", "bob"]}}
    assert config.parse(raw).github.skip_authors == ("alice", "bob")


def test_wrong_type_rejected():
    with pytest.raises(errors.ConfigError, match=r"review\.samples"):
        config.parse({**MINIMAL, "review": {"samples": True}})


def test_every_operational_key_names_a_setting_its_section_does_not_already_cover():
    settings = config.parse(MINIMAL)
    sections = {f.name for f in dataclasses.fields(settings)}
    for key in config.OPERATIONAL_KEYS:
        section, _, name = key.partition(".")
        assert section in sections, key
        if name:
            assert section not in config.OPERATIONAL_KEYS, key
            assert name in {f.name for f in dataclasses.fields(getattr(settings, section))}, key


def test_recipe_reviews_a_day_are_not_negative():
    assert config.parse(MINIMAL).tick.max_recipe_reviews_per_day == 0
    with pytest.raises(errors.ConfigError, match=r"tick\.max_recipe_reviews_per_day"):
        config.parse({**MINIMAL, "tick": {"max_recipe_reviews_per_day": -1}})


@pytest.mark.parametrize(
    "url", ["https://models.example.com/v1", "http://localhost:11434/v1", "http://[::1]:8080/v1"]
)
def test_a_provider_url_is_https_or_loopback(url: str):
    raw = {**MINIMAL, "agents": {"provider": {"base_url": url}}}
    assert config.parse(raw).agents.provider.base_url == url


@pytest.mark.parametrize("url", ["http://models.example.com/v1", "models.example.com/v1"])
def test_a_provider_url_off_loopback_needs_https(url: str):
    raw = {**MINIMAL, "agents": {"provider": {"base_url": url}}}
    with pytest.raises(errors.ConfigError, match=r"agents\.provider\.base_url must be"):
        config.parse(raw)


def test_free_form_mappings_not_key_checked():
    raw = {
        **MINIMAL,
        "models": {**MINIMAL["models"], "names": {"test/model-a": "A"}},
        "agents": {"provider": {"options": {"anything": [1]}}},
        "corpora": {"style": {**CORPUS, "repos": ["acme/docs"]}},
    }
    parsed = config.parse(raw)
    assert parsed.agents.provider.options == {"anything": [1]}
    assert parsed.corpora["style"].repos == ("acme/docs",)
    with pytest.raises(errors.ConfigError, match=r"corpora\.style\.bogus"):
        config.parse({**MINIMAL, "corpora": {"style": {**CORPUS, "bogus": 1}}})


def test_behavior_excludes_operational():
    result = config.parse(MINIMAL).behavior()
    assert result["review"]["samples"] == 2
    assert "agent_concurrency" not in result["review"]
    assert result["models"]["review"] == "test/model-a"
    assert result["github"] == {"org": "acme", "context_repos": []}
    assert not {"tick", "limits", "agents", "sandbox", "mode"} & result.keys()


@pytest.mark.parametrize(
    "change",
    [{"crosscheck": "c"}, {"crosscheck_fallback_model": "f"}, {"crosscheck_fallback": "none"}],
)
def test_every_checker_is_part_of_the_recipe(change):
    models = MINIMAL["models"]
    changed = config.parse({**MINIMAL, "models": {**models, **change}}).behavior()
    assert changed != config.parse(MINIMAL).behavior()


def test_load_reports_bad_json(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{")
    with pytest.raises(errors.ConfigError):
        config.load(path)


def test_the_footer_says_automated_unless_configured():
    assert config.parse(MINIMAL).signature.footer == "oakagent · automated"
    own = config.parse({**MINIMAL, "signature": {"footer": "acme reviewer"}})
    assert own.signature.footer == "acme reviewer"
    assert "signature" not in own.behavior()
    with pytest.raises(errors.ConfigError, match=r"signature\.footer"):
        config.parse({**MINIMAL, "signature": {"footer": 3}})


def test_ask_keeps_its_keys():
    kept = config.parse({**MINIMAL, "ask": {"people": {"carol": ["carol"]}, "per_week": 2}})
    assert (kept.ask.people, kept.ask.per_week) == ({"carol": ["carol"]}, 2)


CORPUS = {
    "source": "~/notes",
    "description": "the team's notes",
    "stages": ["review-curate"],
    "repos": ["acme/*"],
}


def test_a_corpus_is_private_and_enabled_unless_said_otherwise():
    parsed = config.parse({**MINIMAL, "corpora": {"notes": CORPUS}}).corpora["notes"]
    assert (parsed.public, parsed.enabled, parsed.skill, parsed.when_files) == (
        False,
        True,
        None,
        (),
    )
    assert parsed.stages == ("review-curate",)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"stages": ["review-nothing"]}, "names no stage that reads corpora: review-nothing"),
        ({"stages": ["messages/reconcile"]}, "reads corpora: messages/reconcile"),
        ({"stages": ["comment-typos"]}, "names no stage that reads corpora: comment-typos"),
        ({"stages": ["review-rewrite"]}, "names no stage that reads corpora: review-rewrite"),
        ({"stages": ["followup-threads"]}, "a private corpus cannot reach followup-threads"),
        ({"stages": ["review-commit"]}, "a private corpus cannot reach review-commit"),
        ({"stages": []}, "name at least one stage, or leave stages out"),
        ({"description": ""}, r"corpora\.notes\.description"),
    ],
)
def test_a_corpus_definition_is_checked_when_parsed(change, message):
    with pytest.raises(errors.ConfigError, match=message):
        config.parse({**MINIMAL, "corpora": {"notes": {**CORPUS, **change}}})


@pytest.mark.parametrize("stage", ["followup-threads", "review-commit", "review-fuzzy"])
def test_a_public_corpus_may_reach_any_stage_that_reads_corpora(stage):
    public = {**CORPUS, "public": True, "stages": [stage]}
    parsed = config.parse({**MINIMAL, "corpora": {"notes": public}})
    assert parsed.corpora["notes"].stages == (stage,)


def test_a_private_corpus_without_stages_spares_the_verifier_its_web_research():
    bare = {k: v for k, v in CORPUS.items() if k != "stages"}
    parsed = config.parse({**MINIMAL, "corpora": {"notes": bare}}).corpora["notes"]
    assert parsed.stages == ("review-curate", "review-challenge")
    assert parsed.public is False


def test_a_public_corpus_without_stages_goes_to_the_guarded_review_stages():
    bare = {k: v for k, v in CORPUS.items() if k != "stages"} | {"public": True}
    parsed = config.parse({**MINIMAL, "corpora": {"notes": bare}}).corpora["notes"]
    assert parsed.stages == ("review-curate", "review-challenge", "review-verify")


def test_corpus_definitions_are_review_behavior():
    with_notes = config.parse({**MINIMAL, "corpora": {"notes": CORPUS}}).behavior()
    assert with_notes["corpora"]["notes"]["description"] == "the team's notes"
    assert with_notes != config.parse(MINIMAL).behavior()


def test_private_references_are_read_only_when_turned_on():
    assert config.parse(MINIMAL).review.private_references is False
    on = config.parse({**MINIMAL, "review": {"private_references": True}})
    assert on.review.private_references is True


def test_corpus_access_follows_private_references():
    assert config.parse(MINIMAL).review.reads is Visibility.PUBLIC
    on = config.parse({**MINIMAL, "review": {"private_references": True}})
    assert on.review.reads is Visibility.PRIVATE
    assert on.behavior() != config.parse(MINIMAL).behavior()


def test_development_pull_requests_are_listed_under_metrics():
    assert config.parse(MINIMAL).metrics.exclude_prs == ()
    listed = config.parse({**MINIMAL, "metrics": {"exclude_prs": ["acme/widget#2"]}})
    assert listed.metrics.exclude_prs == ("acme/widget#2",)
    assert listed.behavior() == config.parse(MINIMAL).behavior()


def test_a_context_window_is_at_least_one_token():
    with pytest.raises(errors.ConfigError, match=r"agents\.context_windows"):
        config.parse({**MINIMAL, "agents": {"context_windows": {"x/y": 0}}})


def test_stage_model_names_a_contract():
    raw = {**MINIMAL, "models": {**MINIMAL["models"], "stages": {"review-curat": "x/y"}}}
    with pytest.raises(errors.ConfigError, match=r"models\.stages.*review-curat"):
        config.parse(raw)


def test_stage_model_rejects_a_message_name():
    raw = {**MINIMAL, "models": {**MINIMAL["models"], "stages": {"messages/reconcile": "x/y"}}}
    with pytest.raises(errors.ConfigError, match=r"models\.stages"):
        config.parse(raw)


def test_stage_models_are_part_of_the_recipe():
    raw = {**MINIMAL, "models": {**MINIMAL["models"], "stages": {"review-curate": "x/y"}}}
    assert config.parse(raw).behavior() != config.parse(MINIMAL).behavior()


def test_findings_per_review_at_least_one():
    with pytest.raises(errors.ConfigError, match=r"review\.max_findings_per_review"):
        config.parse({**MINIMAL, "review": {"max_findings_per_review": 0}})


def test_commits_per_pr_at_least_one():
    with pytest.raises(errors.ConfigError, match=r"review\.max_commits_per_pr"):
        config.parse({**MINIMAL, "review": {"max_commits_per_pr": 0}})


def test_findings_per_review_leaves_the_recipe_alone():
    raw = {**MINIMAL, "review": {"max_findings_per_review": 3}}
    assert config.parse(raw).behavior() == config.parse(MINIMAL).behavior()


def test_a_review_posts_at_most_ten_findings():
    with pytest.raises(errors.ConfigError, match=r"review\.max_findings_per_review.*10"):
        config.parse({**MINIMAL, "review": {"max_findings_per_review": 11}})


def test_the_curator_keeps_every_finding_that_holds():
    assert "Select every useful, actionable finding" in prompts.contract("review-curate", bot="b")


def test_updated_within_days_is_operational():
    bounded = config.parse({**MINIMAL, "github": {"owner": "acme", "updated_within_days": 7}})
    assert bounded.behavior() == config.parse(MINIMAL).behavior()
    with pytest.raises(errors.ConfigError, match=r"github\.updated_within_days"):
        config.parse({**MINIMAL, "github": {"owner": "acme", "updated_within_days": 0}})


def test_owner_is_an_org_or_a_user():
    owned = config.parse({**MINIMAL, "github": {"owner": "alice"}})
    assert owned.github.owner == "alice"
    assert config.parse(MINIMAL).github.owner == "acme"
    with pytest.raises(errors.ConfigError, match=r"github\.owner, or github\.repos"):
        config.parse({**MINIMAL, "github": {}})


def test_an_empty_owner_and_a_tick_without_an_interval_are_refused():
    with pytest.raises(errors.ConfigError, match=r"github\.owner must name"):
        config.parse({**MINIMAL, "github": {"owner": " "}})
    for interval in (0, -5):
        with pytest.raises(errors.ConfigError, match=r"tick\.interval_secs must be positive"):
            config.parse({**MINIMAL, "tick": {"interval_secs": interval}})


def test_renaming_org_to_owner_keeps_the_recipe():
    renamed = config.parse({**MINIMAL, "github": {"owner": "acme"}})
    assert renamed.behavior() == config.parse(MINIMAL).behavior()
    assert renamed.behavior() != config.parse({**MINIMAL, "github": {"owner": "bob"}}).behavior()


def test_repos_narrow_the_owner_or_name_repositories_anywhere():
    narrowed = config.parse({**MINIMAL, "github": {"owner": "acme", "repos": ["acme/widget"]}})
    assert narrowed.behavior() == config.parse(MINIMAL).behavior()
    listed = config.parse({**MINIMAL, "github": {"repos": ["alice/a", "bob/b"]}})
    assert listed.github.owner is None
    assert listed.github.repos == ("alice/a", "bob/b")
    with pytest.raises(errors.ConfigError, match="another owner: bob/b"):
        config.parse({**MINIMAL, "github": {"owner": "acme", "repos": ["bob/b"]}})
    with pytest.raises(errors.ConfigError, match="owner/name"):
        config.parse({**MINIMAL, "github": {"repos": ["widget"]}})


def test_the_session_request_cap_is_operational():
    capped = config.parse({**MINIMAL, "limits": {"max_session_requests": 10}})
    assert capped.behavior() == config.parse(MINIMAL).behavior()
    with pytest.raises(errors.ConfigError, match=r"limits\.max_session_requests"):
        config.parse({**MINIMAL, "limits": {"max_session_requests": 0}})


@pytest.mark.parametrize(
    ("key", "value", "refused"),
    [("keep_closed_days", 0, False), ("keep_closed_days", 6, True), ("keep_runs_per_pr", 0, True)],
)
def test_what_upkeep_keeps_is_operational(key, value, refused):
    raw = {**MINIMAL, "limits": {key: value}}
    if refused:
        with pytest.raises(errors.ConfigError, match=rf"limits\.{key}"):
            config.parse(raw)
    else:
        assert config.parse(raw).behavior() == config.parse(MINIMAL).behavior()


def test_decisions_are_off_by_default_with_the_usual_record_folders():
    settings = config.parse(MINIMAL)
    assert (settings.decisions.run, settings.decisions.per_tick) == (config.Running.OFF, 3)
    assert "docs/adr/*.md" in settings.decisions.paths


def test_the_outcome_reader_is_off_by_default_and_outside_the_behavior():
    settings = config.parse(MINIMAL)
    assert (settings.outcomes.run, settings.outcomes.per_tick) == (config.Running.OFF, 10)
    on = config.parse({**MINIMAL, "outcomes": {"run": "live", "per_tick": 4}})
    assert (on.outcomes.run, on.outcomes.per_tick) == (config.Running.LIVE, 4)
    assert on.behavior() == settings.behavior()
    with pytest.raises(errors.ConfigError, match=r"outcomes\.run"):
        config.parse({**MINIMAL, "outcomes": {"run": "maybe"}})
    with pytest.raises(errors.ConfigError, match=r"outcomes\.per_tick"):
        config.parse({**MINIMAL, "outcomes": {"per_tick": 0}})


def test_decision_paths_can_be_replaced():
    settings = config.parse(
        {**MINIMAL, "decisions": {"run": "dry", "paths": ["architecture/*.md"]}}
    )
    assert settings.decisions.paths == ("architecture/*.md",)


def test_an_unknown_decisions_key_is_an_error():
    with pytest.raises(errors.ConfigError):
        config.parse({**MINIMAL, "decisions": {"folders": []}})


@pytest.mark.parametrize(
    "entry",
    [
        *("*.crates.io", "https://github.com", "", "github.com:0", "github.com:99999", "a b"),
        *("github.com:0443", "0x7f000001", "registry..example", "gith\u212aub.com", "a@b.example"),
    ],
)
def test_a_private_egress_entry_is_a_host_name_and_an_optional_port(entry: str) -> None:
    with pytest.raises(errors.ConfigError, match=r"sandbox\.private_egress"):
        config.parse({**MINIMAL, "sandbox": {"private_egress": [entry]}})
    with pytest.raises(errors.ConfigError, match=r"crosscheck\.claude_hosts"):
        config.parse({**MINIMAL, "crosscheck": {"claude_hosts": [entry]}})
    allowed = config.parse({**MINIMAL, "sandbox": {"private_egress": ["github.com:8443"]}})
    assert allowed.sandbox.private_egress == ("github.com:8443",)


@pytest.mark.parametrize(
    "entry", ["93.184.216.34", "93.184.216.34:443", "[::1]", "::1", "10.0.0.5"]
)
def test_an_allowlist_names_hosts_never_addresses(entry: str) -> None:
    with pytest.raises(errors.ConfigError, match=r"sandbox\.private_egress.*not an address"):
        config.parse({**MINIMAL, "sandbox": {"private_egress": [entry]}})
    with pytest.raises(errors.ConfigError, match=r"crosscheck\.claude_hosts"):
        config.parse({**MINIMAL, "crosscheck": {"claude_hosts": [entry]}})


TEAM = {**CORPUS, "public": True, "stages": ["review-verify"]}


@pytest.mark.parametrize(
    "corpora",
    [
        {},
        {"notes": TEAM},
        {"team": {**TEAM, "stages": ["review-verify", "review-curate"]}},
        {"team": {**TEAM, "stages": None}},
    ],
)
def test_the_team_corpus_names_a_corpus_only_the_verifier_reads(corpora):
    with pytest.raises(errors.ConfigError, match=r"review\.team_corpus"):
        config.parse({**MINIMAL, "corpora": corpora, "review": {"team_corpus": "team"}})


def test_a_team_corpus_read_by_the_verifier_alone_is_accepted():
    raw = {**MINIMAL, "corpora": {"team": TEAM}, "review": {"team_corpus": "team"}}
    assert config.parse(raw).review.team_corpus == "team"


def test_coverage_is_off_by_default_and_outside_the_behavior():
    settings = config.parse(MINIMAL)
    review = settings.review
    assert (
        review.coverage,
        review.coverage_chunk_files,
        review.coverage_chunks,
        review.coverage_max_findings_per_pr,
    ) == (False, 10, 1, None)
    assert "coverage" not in settings.behavior()["review"]


def test_a_chunk_holds_at_least_one_file():
    with pytest.raises(errors.ConfigError, match=r"review\.coverage_chunk_files"):
        config.parse({**MINIMAL, "review": {"coverage_chunk_files": 0}})
    with pytest.raises(errors.ConfigError, match=r"review\.coverage_chunks"):
        config.parse({**MINIMAL, "review": {"coverage_chunks": 0}})
    with pytest.raises(errors.ConfigError, match=r"review\.coverage_max_findings_per_pr"):
        config.parse({**MINIMAL, "review": {"coverage_max_findings_per_pr": 21}})


CHAT = {
    "run": "live",
    "per_tick": 5,
    "per_person_day": 20,
    "max_age_days": 3,
    "sources": ["acme/docs"],
    "categories": ["Q&A"],
    "modes": {"deep": {"model": "test/model-c", "runtime": "other"}, "plain": {"model": "m"}},
    "verify_mode": "plain",
}
ALTERNATE = {"provider": {"id": "other"}, "alternates": {"other": {"id": "other"}}}


def test_chat_is_off_by_default():
    settings = config.parse(MINIMAL)
    assert settings.chat.run is config.Running.OFF
    assert settings.chat.web is False
    assert config.stage_settings(settings).browsing == frozenset()
    assert settings.agents.alternates == {}


def test_chat_parses_every_key():
    chat = config.parse({**MINIMAL, "agents": ALTERNATE, "chat": CHAT}).chat
    assert chat.run is config.Running.LIVE
    assert chat.sources == ("acme/docs",)
    assert chat.modes["deep"] == config.ChatMode("test/model-c", "other")
    assert chat.modes["plain"].runtime is None
    assert chat.verify_mode == "plain"


def test_the_web_opens_to_the_chat_stages_alone():
    settings = config.parse({**MINIMAL, "chat": {"web": True}})
    assert config.stage_settings(settings).browsing == {"comment-chat", "comment-chat-verify"}


def test_a_mode_names_an_alternate_runtime():
    raw = {**MINIMAL, "chat": {"modes": {"deep": {"model": "m", "runtime": "other"}}}}
    with pytest.raises(errors.ConfigError, match=r"agents\.alternates"):
        config.parse(raw)


@pytest.mark.parametrize("name", ["Deep", "1a", "a_b", "", "a" * 32])
def test_a_mode_key_is_a_lowercase_word(name):
    with pytest.raises(errors.ConfigError, match=r"chat\.modes"):
        config.parse({**MINIMAL, "chat": {"modes": {name: {"model": "m"}}}})


def test_the_verify_mode_names_a_mode():
    with pytest.raises(errors.ConfigError, match=r"chat\.verify_mode"):
        config.parse({**MINIMAL, "chat": {"verify_mode": "nope"}})


def test_the_verify_mode_runs_on_another_model_than_the_writer():
    chat = {"modes": {"same": {"model": "test/model-a"}}, "verify_mode": "same"}
    with pytest.raises(errors.ConfigError, match=r"chat\.verify_mode.*comment-chat"):
        config.parse({**MINIMAL, "chat": chat})
    models = MINIMAL["models"] | {"stages": {"comment-chat": "test/model-c"}}
    chat = {"modes": {"v": {"model": "test/model-c"}}, "verify_mode": "v"}
    with pytest.raises(errors.ConfigError, match=r"chat\.verify_mode.*comment-chat"):
        config.parse({**MINIMAL, "models": models, "chat": chat})


def test_a_mode_runs_on_another_model_than_the_default_verifier():
    models = MINIMAL["models"] | {"stages": {"comment-chat-verify": "test/model-d"}}
    chat = {"modes": {"deep": {"model": "test/model-d"}}}
    with pytest.raises(errors.ConfigError, match=r"chat\.modes\.deep.*comment-chat-verify"):
        config.parse({**MINIMAL, "models": models, "chat": chat})


def test_turning_chat_on_changes_no_recipe():
    full = {**MINIMAL, "agents": ALTERNATE, "chat": CHAT}
    assert text.digest(config.parse(full).behavior()) == text.digest(
        config.parse(MINIMAL).behavior()
    )


def test_an_opening_is_recorded_by_default_and_changes_no_recipe():
    assert config.parse(MINIMAL).opening == config.Opening(config.Running.DRY, "", "General")
    opening = {"run": "live", "repo": "acme/widget", "category": "Stories"}
    settings = config.parse({**MINIMAL, "opening": opening})
    assert settings.opening == config.Opening(config.Running.LIVE, "acme/widget", "Stories")
    assert text.digest(settings.behavior()) == text.digest(config.parse(MINIMAL).behavior())
    with pytest.raises(errors.ConfigError, match=r"opening\.repo is owner/name"):
        config.parse({**MINIMAL, "opening": {"repo": "widget"}})


def checking(*checkers: dict[str, Any], **models: Any) -> dict[str, Any]:
    given = {**MINIMAL["models"], "checkers": list(checkers), **models}
    return {**MINIMAL, "agents": ALTERNATE, "models": given}


def test_checkers_name_a_runtime_and_a_model():
    raw = checking({"runtime": "codex"}, {"runtime": "other", "model": "o/m"}, {"model": "test/c"})
    settings = config.parse(raw)
    assert settings.models.checkers == (
        config.Checker("codex"),
        config.Checker("other", "o/m"),
        config.Checker(None, "test/c"),
    )
    assert settings.behavior()["models"]["checkers"][1] == {"runtime": "other", "model": "o/m"}
    assert config.parse(MINIMAL).models.checkers is None


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (checking({"runtime": "elsewhere", "model": "x"}), r"checkers\[0\]\.runtime"),
        (checking({"model": "x"}, {"runtime": "other"}), r"checkers\[1\] needs a model"),
        (checking({"model": "test/model-b"}), "other than review-verify's"),
        (checking({"runtime": "claude"}, crosscheck="x"), "replaces models.crosscheck"),
        (
            checking({"runtime": "claude"}, crosscheck_fallback_model="x"),
            "replaces models.crosscheck",
        ),
    ],
)
def test_a_checker_that_cannot_be_independent_is_refused(raw, error):
    with pytest.raises(errors.ConfigError, match=error):
        config.parse(raw)


def test_a_codex_check_takes_no_temperature():
    tempered = {**ALTERNATE, "temperatures": {"gpt-x": 0.2}}
    crossed = {**MINIMAL["models"], "crosscheck": "gpt-x"}
    with pytest.raises(errors.ConfigError, match="gpt-x, which a Codex check runs"):
        config.parse({**MINIMAL, "agents": tempered, "models": crossed})
    routed = checking({"runtime": "codex", "model": "gpt-x"})
    with pytest.raises(errors.ConfigError, match="gpt-x"):
        config.parse({**routed, "agents": tempered})
    judged = {"judges": [{"model": "gpt-x", "runtime": "codex"}]}
    with pytest.raises(errors.ConfigError, match="gpt-x"):
        config.parse({**MINIMAL, "agents": tempered, "fix": judged})
    refused = {**ALTERNATE, "temperatures": {"gpt-x": None}}
    config.parse({**MINIMAL, "agents": refused, "models": crossed})
    config.parse({**MINIMAL, "agents": tempered})


def test_a_private_stage_hears_the_bot_and_trusted_people_only() -> None:
    github = config.parse(
        {**MINIMAL, "github": {"owner": "acme", "trusted_authors": ["bob"]}}
    ).github
    said = [("bot", None), ("bob", None), ("eve", "MEMBER"), ("mallory", "NONE"), (None, None)]
    assert github.kept(said, "bot", lambda who: who) == (said[:3], 2)


def test_author_lists_match_a_login_in_any_case() -> None:
    github = config.parse(
        {
            **MINIMAL,
            "github": {
                "owner": "acme",
                "trusted_authors": ["Bob", "reviewer-bot"],
                "skip_authors": ["Eve"],
                "no_post_authors": ["mallory"],
            },
        }
    ).github
    assert github.trusts_login("bob", None)
    assert "eve" in github.skip_authors
    assert "Mallory" in github.no_post_authors
    assert "BOB" in github.trusted_authors.without("Reviewer-Bot")
    assert "reviewer-bot" not in github.trusted_authors.without("Reviewer-Bot")


SECTIONS = [f.name for f in dataclasses.fields(config.Config) if dataclasses.is_dataclass(f.type)]


@given(st.sampled_from(SECTIONS), st.from_regex(r"[a-z][a-z_]{0,15}", fullmatch=True))
def test_a_key_no_section_defines_is_refused_by_name(section, key):
    known = {f.name for f in dataclasses.fields(getattr(config.parse(MINIMAL), section))}
    if key in known:
        return
    with pytest.raises(errors.ConfigError, match=rf"unknown key: {section}\.{key}\b"):
        config.parse({**MINIMAL, section: {**MINIMAL.get(section, {}), key: 1}})


def keyed(**provider: Any) -> config.Config:
    return config.parse(
        {**MINIMAL, "agents": {"provider": {"api_key_env": "ACME_KEY", **provider}}}
    )


def test_the_model_key_comes_from_the_file_unless_the_variable_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "model-key").write_text("from-file\n")
    monkeypatch.delenv("ACME_KEY", raising=False)
    settings = config.rooted(keyed(api_key_file="model-key"), tmp_path)
    assert settings.agents.provider.api_key_file == str(tmp_path / "model-key")
    assert settings.agents.provider.key() == "from-file"
    monkeypatch.setenv("ACME_KEY", "from-env")
    assert settings.agents.provider.key() == "from-env"


def test_an_absolute_key_file_stays_where_it_is(tmp_path: Path) -> None:
    given = str(tmp_path / "elsewhere" / "key")
    assert (
        config.rooted(keyed(api_key_file=given), tmp_path / "home").agents.provider.api_key_file
        == given
    )


@pytest.mark.parametrize("content", [None, ""])
def test_a_configured_key_file_that_holds_no_key_names_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    monkeypatch.delenv("ACME_KEY", raising=False)
    if content is not None:
        (tmp_path / "model-key").write_text(content)
    provider = config.rooted(keyed(api_key_file="model-key"), tmp_path).agents.provider
    with pytest.raises(errors.ConfigError, match=str(tmp_path / "model-key")):
        provider.key()


def test_without_a_variable_or_a_file_the_key_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ACME_KEY", raising=False)
    with pytest.raises(errors.ProviderError, match="set ACME_KEY"):
        keyed().agents.provider.key()


def test_a_home_s_key_file_is_read_from_the_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oakagent.runtimes import daemon

    monkeypatch.delenv("ACME_KEY", raising=False)
    raw = {
        **MINIMAL,
        "agents": {"provider": {"api_key_env": "ACME_KEY", "api_key_file": "model-key"}},
    }
    (tmp_path / "config.json").write_text(json.dumps(raw))
    (tmp_path / "model-key").write_text("from-home\n")
    assert daemon.load(tmp_path).agents.provider.key() == "from-home"


def test_the_key_file_changes_no_recipe(tmp_path: Path) -> None:
    from oakagent.review import generate, pipeline
    from oakagent.runtimes import configured

    raw = json.loads(Path("config.example.json").read_text())
    filed = json.loads(json.dumps(raw))
    filed["agents"]["provider"]["api_key_file"] = "model-key"
    plain, keyfile = config.parse(raw), config.parse(filed)
    for recipe in (config.Config.behavior, generate.recipe, pipeline.reviewed_behavior):
        assert text.digest(recipe(plain)) == text.digest(recipe(keyfile))
    (tmp_path / "config.json").write_text(json.dumps(raw))
    changed = configured.assign(
        tmp_path, "agents.provider.api_key_file", "model-key", recipe_ok=False
    )
    assert changed["recipe_changes"] is False


def test_config_set_refuses_live_mode_until_an_image_is_named(tmp_path: Path) -> None:
    from oakagent.runtimes import configured

    path = tmp_path / "config.json"
    path.write_text(json.dumps(MINIMAL | {"mode": "dry"}))
    held = path.read_bytes()
    with pytest.raises(errors.ConfigError, match=r"live mode needs sandbox\.capsem_image"):
        configured.assign(tmp_path, "mode", "live", recipe_ok=False)
    assert path.read_bytes() == held
    configured.assign(tmp_path, "sandbox.capsem_image", "oak", recipe_ok=False)
    configured.assign(tmp_path, "mode", "live", recipe_ok=False)
    assert config.load(path).mode is config.Mode.LIVE


def test_relative_login_files_are_read_from_the_home(tmp_path: Path) -> None:
    raw = {**MINIMAL, "crosscheck": {"codex_auth_file": "codex.json", "claude_token_file": "ct"}}
    held = config.rooted(config.parse(raw), tmp_path).crosscheck
    assert (held.codex_auth_file, held.claude_token_file) == (
        str(tmp_path / "codex.json"),
        str(tmp_path / "ct"),
    )
    default = config.rooted(config.parse(MINIMAL), tmp_path).crosscheck
    # The default is a login of oakagent's own, never the operator's personal one.
    assert default.codex_auth_file == str(tmp_path / "codex" / "auth.json")
    assert default.claude_token_file is None


def test_the_repositories_reviewed_are_the_ones_named_or_all_of_the_owner() -> None:
    owned = config.Github(owner="Acme")
    assert owned.covers("acme/widget") and not owned.covers("acme-labs/widget")
    named = config.Github(repos=("acme/widget", "other/tool"))
    assert named.covers("Other/Tool") and not named.covers("acme/gadget")


@pytest.mark.parametrize(
    ("key", "least"),
    [
        *((f"tick.{k}", 1) for k in ("max_prs", "max_posts", "max_findings", "review_concurrency")),
        *((f"tick.{k}", 1) for k in ("run_timeout_secs", "review_cap_secs")),
        ("tick.after_reviews_secs", 0),
        *((f"limits.{k}", 1) for k in ("max_process_mb", "max_agent_mb", "max_stage_mb")),
        *((f"limits.{k}", 0) for k in ("min_free_gb", "nix_gc_below_gb")),
        *((f"limits.{k}", 0) for k in ("shed_below_memory_pct", "min_free_memory_pct")),
        *((f"review.{k}", 1) for k in ("samples", "agent_concurrency", "coverage_chunks")),
        ("review.gap_rounds", 0),
        *((f"agents.{k}", 1) for k in ("timeout_secs", "decision_timeout_secs")),
        ("agents.hang_secs", 0),
        ("sandbox.capsem_router_port", 1),
        ("crosscheck.timeout_secs", 1),
        *((f"runners.{k}", 1) for k in ("cargo_jobs", "proof_secs")),
        *((f"{k}.per_tick", 1) for k in ("ack", "typos", "docs", "description")),
        *((f"{k}.per_tick", 1) for k in ("commit_messages", "decisions", "conversations", "chat")),
        ("ack.quiet_hours", 0),
        ("typos.max_lines", 1),
        *((f"docs.{k}", 1) for k in ("max_blocks", "max_items")),
        ("conversations.max_age_days", 1),
        *((f"conversations.{k}", 0) for k in ("per_week", "fresh_hours")),
        *((f"chat.{k}", 1) for k in ("per_person_day", "max_age_days")),
        ("ask.per_week", 0),
    ],
)
def test_a_number_that_means_nothing_is_refused(key: str, least: int):
    section, name = key.split(".")

    def given(value: int) -> dict:
        return {**MINIMAL, section: {**MINIMAL.get(section, {}), name: value}}

    config.parse(given(least))
    for value in (least - 1, -5):
        with pytest.raises(errors.ConfigError, match=rf"{section}\.{name}"):
            config.parse(given(value))


@pytest.mark.parametrize(
    ("limits", "said"),
    [
        ({"shed_below_memory_pct": 100}, "shed_below_memory_pct"),
        ({"min_free_memory_pct": 250}, "min_free_memory_pct"),
        ({"nix_gc_below_gb": 40}, "nix_gc_target_gb"),
    ],
)
def test_a_limit_nothing_could_meet_is_refused(limits: dict, said: str):
    with pytest.raises(errors.ConfigError, match=rf"limits\.{said}"):
        config.parse({**MINIMAL, "limits": limits})
    config.parse({**MINIMAL, "limits": {"nix_gc_below_gb": 40, "nix_gc_target_gb": 40}})


@pytest.mark.parametrize("value", ["NaN", "Infinity"])
def test_a_number_that_is_not_finite_is_refused(value: str):
    with pytest.raises(errors.ConfigError, match=r"fix\.retry_hours"):
        config.parse({**MINIMAL, "fix": {"retry_hours": json.loads(value)}})

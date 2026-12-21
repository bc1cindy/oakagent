import json
import time
from pathlib import Path

import pytest

import stages
from oakagent import config, signature


def settings(**sections: object) -> config.Config:
    return config.parse({**stages.MINIMAL, **sections})


def test_a_model_is_named_by_the_config_or_not_at_all() -> None:
    models = {**stages.MINIMAL["models"], "names": {"test/model-a": "model-a-2026"}}
    named = signature.names(settings(models=models))
    assert named == {"test/model-a": "model-a-2026"}
    assert named.get("test/model-b") is None
    assert signature.names(settings()) == {}


def test_a_check_names_the_model_its_own_log_reports(tmp_path: Path) -> None:
    codex = tmp_path / "codex.log"
    codex.write_text("Codex v1\n--------\nmodel: test/model-b\nprovider: test\n")
    assert signature.checker("codex", codex, "test/model-a") == "test/model-b"
    claude = tmp_path / "claude.log"
    usage = {"test/model-small": {"outputTokens": 40}, "test/model-b": {"outputTokens": 900}}
    claude.write_text(json.dumps({"result": "{}", "modelUsage": usage}) + "\n")
    assert signature.checker("claude", claude, "test/model-a") == "test/model-b"


def test_a_check_that_ran_is_named_even_when_its_log_is_silent_or_broken(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing.log"
    assert signature.checker("codex", missing, "test/model-a") == "test/model-a"
    broken = tmp_path / "claude.log"
    broken.write_text('{"modelUsage": [1, 2]}\n')
    assert signature.checker("claude", broken, "test/model-b") == "test/model-b"
    assert signature.checker("codex", missing, None) == "codex"
    for line in ("{not json", '{"modelUsage": {"m": 3}}', "[1]"):
        broken.write_text(line + "\n")
        assert signature.checker("claude", broken, "test/model-b") == "test/model-b"


def test_a_footer_says_it_is_automated_and_names_no_model() -> None:
    plain = settings()
    assert signature.footer(config=plain) == "<sub><code>oakagent · automated</code></sub>"
    assert (
        signature.footer("", "abc1234", config=plain)
        == "<sub><code>oakagent · automated · abc1234</code></sub>"
    )
    own = settings(signature={"footer": "acme reviewer"})
    assert (
        signature.footer("abc1234", config=own) == "<sub><code>acme reviewer · abc1234</code></sub>"
    )


def test_a_check_reports_each_models_tokens_once(tmp_path: Path) -> None:
    codex = tmp_path / "codex.log"
    codex.write_text("model: test/model-b\n...\ntokens used\n30.633\n{}\n")
    assert signature.used("codex", codex, "test/model-a") == {
        "test/model-b": {"total_tokens": 30633}
    }
    claude = tmp_path / "claude.log"
    counts = {
        "inputTokens": 8,
        "cacheReadInputTokens": 80269,
        "cacheCreationInputTokens": 41686,
        "outputTokens": 5157,
        "thinkingTokens": 1882,
        "costUSD": 0.33,
    }
    claude.write_text("noise\n" + json.dumps({"result": "{}", "modelUsage": {"m": counts}}) + "\n")
    assert signature.used("claude", claude, None) == {
        "m": {
            "input_tokens": 8,
            "cache_read_tokens": 80269,
            "cache_write_tokens": 41686,
            "output_tokens": 3275,
            "reasoning_tokens": 1882,
        }
    }
    codex.write_text("ERROR: You've hit your usage limit.\n")
    assert signature.used("codex", codex, "test/model-a") == {}
    assert signature.used("claude", tmp_path / "missing.log", None) == {}


@pytest.mark.parametrize("space", [" ", "\n", "\u202f"])
def test_blank_output_after_the_token_line_is_read_at_once(tmp_path: Path, space: str) -> None:
    codex = tmp_path / "codex.log"
    codex.write_text("tokens used\n" + space * 200_000 + "x\n")
    began = time.process_time()
    assert signature.used("codex", codex, "test/model-a") == {}
    assert time.process_time() - began < 5

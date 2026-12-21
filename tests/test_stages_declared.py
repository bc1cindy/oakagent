import pytest

from oakagent import config, prompts
from oakagent.prompts import stages
from oakagent.prompts.stages import Recipe, Stage


def test_every_prompt_belongs_to_a_declared_stage_and_every_stage_has_one() -> None:
    shipped = prompts.names()
    assert [name for name in shipped if stages.of(name) is None] == []
    assert [s.name for s in stages.declared() if not set(s.prompts()) & set(shipped)] == []


def test_a_stage_that_declares_nothing_changes_no_review_and_reads_nothing() -> None:
    plain = Stage("comment-new")
    assert plain.recipe is Recipe.NONE
    assert not (
        plain.decides or plain.verifies or plain.reads or plain.guarded or plain.private_by_default
    )


def test_only_a_guarded_stage_that_reads_receives_a_private_corpus() -> None:
    with pytest.raises(ValueError, match="guarded"):
        Stage("x", private_by_default=True)
    with pytest.raises(ValueError, match="reads"):
        Stage("x", guarded=True)


def test_a_stage_is_declared_once() -> None:
    with pytest.raises(ValueError, match="twice"):
        stages.declare(Stage("review-commit"))


def test_a_corpus_lists_the_guarded_stages_in_the_order_declared() -> None:
    # The order is part of the reviewed behaviour, and so of the recipe.
    assert config.GUARDED == ("review-curate", "review-challenge", "review-verify")
    assert config.PRIVATE_DEFAULT == ("review-curate", "review-challenge")

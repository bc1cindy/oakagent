"""The parts of the review's recipe, pinned for `config.example.json`.

A recipe that moves makes every open pull request due for review again. A change that means to
move one says so by updating its digest here; a change that only reorganizes the code leaves all
three as they are.
"""

import json
from pathlib import Path

import pytest

from oakagent import config, prompts
from oakagent.basis import text
from oakagent.review import generate, pipeline


@pytest.fixture(scope="module")
def settings() -> config.Config:
    return config.parse(json.loads(Path("config.example.json").read_text()))


def test_the_generators_recipe_is_unchanged(settings: config.Config) -> None:
    """The settings, prompts and version a commit's samples are cached under."""
    assert text.digest(generate.recipe(settings)) == (
        "bc9482657781ed15cc0d534c0cd86673a4c16c87cc9dd6cd9130ca586a62f2a6"
    )


def test_the_reviewed_behaviour_is_unchanged(settings: config.Config) -> None:
    """The settings a published review reads. A new operational key belongs in
    `config.OPERATIONAL_KEYS`, which keeps it out of this digest."""
    assert text.digest(pipeline.reviewed_behavior(settings)) == (
        "ab537de8b6ec2cba9b8588db86ecac6cad9b865bcb47bf3cf078f3a5e08b3953"
    )


def test_the_reviewed_prompts_are_unchanged() -> None:
    """The contracts and messages of the stages a published review runs."""
    assert prompts.digest(pipeline.reviewed_prompts()) == (
        "75bccbb63dd16def7ca0e03593f64c13553a25dc0bde30511790d072eef80be3"
    )

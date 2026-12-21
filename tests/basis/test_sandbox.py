import pytest

from oakagent import config
from oakagent.basis import errors
from oakagent.basis.sandbox import capsem

MINIMAL = {
    "identity": {"login": "reviewer-bot"},
    "github": {"owner": "acme"},
    "models": {"review": "test/model-a", "verify": "test/model-b"},
}


def test_no_session_runs_without_an_image():
    with pytest.raises(errors.ConfigError, match=r"set sandbox\.capsem_image"):
        capsem.options(config.parse(MINIMAL).sandbox)
    named = {"capsem_image": "oak", "vm_cpus": 4}
    chosen = capsem.options(config.parse({**MINIMAL, "sandbox": named}).sandbox)
    assert (chosen.image, chosen.cpus) == ("oak", 4)


def test_a_vm_has_a_least_memory():
    with pytest.raises(errors.ConfigError, match="vm_memory_mb"):
        config.parse({**MINIMAL, "sandbox": {"vm_memory_mb": 64}})


def test_the_vm_settings_are_outside_the_recipe():
    chosen = config.parse({**MINIMAL, "sandbox": {"capsem_image": "oak"}})
    assert config.parse(MINIMAL).behavior() == chosen.behavior()

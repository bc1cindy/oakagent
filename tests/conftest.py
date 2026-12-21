import shutil

import pytest

FREE = 100 * 1024**3


@pytest.fixture(autouse=True)
def roomy_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Gives every test a disk with room. The free space of the machine that runs the tests is
    no part of what they check, and under `limits.min_free_gb` a tick reviews nothing."""
    real = shutil.disk_usage

    def usage(path: object) -> object:
        found = real(path)  # type: ignore[arg-type]
        return type(found)(found.total, found.used, FREE)

    monkeypatch.setattr(shutil, "disk_usage", usage)

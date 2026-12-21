import hashlib
import unicodedata
from pathlib import Path

import pytest

from oakagent.basis import corpora, store
from oakagent.basis.config import Corpus
from oakagent.memory import privacy
from oakagent.memory.privacy import Private

SECRET = "the team decided the relay must drop fragments older than one epoch always\n"


def corpus(tmp_path: Path, text: str = SECRET) -> Path:
    path = tmp_path / "minutes.md"
    path.write_text(text)
    return path


def test_private_reference_text_is_detected_however_it_is_wrapped(tmp_path):
    private = Private([corpus(tmp_path)])
    leaked = "Per the plan, the relay must drop fragments older than one epoch always here."
    assert private.leaks(leaked)
    assert private.leaks("> The relay MUST drop\n> fragments older than *one* epoch, always.")
    assert private.leaks("`the relay must drop fragments older than one epoch always`")


def test_unrelated_and_short_text_does_not_leak(tmp_path):
    private = Private([corpus(tmp_path)])
    assert not private.leaks("The relay must drop fragments older than one epoch.")
    assert not private.leaks("Flag a public function that returns a Result without Errors docs.")
    assert not private.leaks("")


@pytest.mark.parametrize(
    ("held", "other"),
    [
        (
            "команда решила что узел должен отбрасывать фрагменты старше одной эпохи всегда",
            "команда решила иначе и узел хранит все фрагменты до конца следующей эпохи",
        ),
        (
            "a decisão é não aceitar código sem revisão até a próxima versão estável",
            "a decisão é aceitar código com revisão até a próxima versão estável",
        ),
        ("团队决定中继必须丢弃超过一个周期的片段", "团队决定保留全部片段直到下一个周期结束"),
        ("ทีมตัดสินใจทิ้งข้อมูลเก่าเสมอ", "ทีมเก็บข้อมูลทั้งหมด"),
    ],
)
def test_private_text_in_any_script_is_detected(tmp_path, held, other):
    private = Private([corpus(tmp_path, held)])
    assert private.leaks(f"Per the plan: {held}.")
    assert private.leaks(unicodedata.normalize("NFD", held.upper()))
    assert not private.leaks(other)


def test_every_corpus_file_counts(tmp_path):
    other = tmp_path / "decisions.md"
    other.write_text("we agreed that every bridge call is retried twice before it is reported\n")
    private = Private([corpus(tmp_path), other])
    assert private.leaks("every bridge call is retried twice before it is reported as failed")
    assert private.leaks(
        "the team decided the relay must drop fragments older than one epoch always"
    )
    assert not Private([]).leaks(SECRET)


def test_undecodable_bytes_are_replaced_not_fatal(tmp_path):
    path = tmp_path / "raw.md"
    path.write_bytes(b"\xff\xfe " + SECRET.encode())
    assert Private([path]).leaks(SECRET)


def test_fingerprints_are_cached_by_content(tmp_path):
    cache = store.Disk(tmp_path / "state").root / "references"
    path = corpus(tmp_path)
    first = Private([path], cache)
    files = sorted(cache.iterdir())
    assert len(files) == 1
    assert files[0].name.endswith(f".words{privacy.SPAN}")
    stamp = files[0].stat().st_mtime_ns
    second = Private([path], cache)
    assert sorted(cache.iterdir()) == files
    assert files[0].stat().st_mtime_ns == stamp
    assert list(first.values) == list(second.values)
    assert second.leaks(SECRET)
    path.write_text("a different corpus entirely, with enough words to make several ten word runs")
    third = Private([path], cache)
    assert len(list(cache.iterdir())) == 2
    assert not third.leaks(SECRET)
    assert not list(cache.glob("*.tmp"))


def test_a_cached_copy_is_used_instead_of_the_file_text(tmp_path):
    cache = tmp_path / "cache"
    path = corpus(tmp_path)
    Private([path], cache)
    (stored,) = cache.iterdir()
    stored.write_bytes(b"")
    assert not Private([path], cache).leaks(SECRET)


def test_a_torn_cached_copy_is_made_again(tmp_path):
    cache = tmp_path / "cache"
    path = corpus(tmp_path)
    Private([path], cache)
    (stored,) = cache.iterdir()
    stored.write_bytes(stored.read_bytes()[:-3])
    assert Private([path], cache).leaks(SECRET)
    assert len(stored.read_bytes()) % 8 == 0


def test_a_cached_copy_is_written_under_a_name_of_its_own(tmp_path):
    cache = tmp_path / "cache"
    path = corpus(tmp_path)
    name = hashlib.sha256(path.read_bytes()).hexdigest()
    (cache / f"{name}.tmp").mkdir(parents=True)
    assert Private([path], cache).leaks(SECRET)
    assert (cache / f"{name}.words{privacy.SPAN}").is_file()


def test_the_guard_reads_only_the_private_corpora(tmp_path):
    shared, kept = tmp_path / "standard", tmp_path / "minutes"
    for root, text in (
        (shared, "every public frame carries a checksum of its own payload bytes"),
        (kept, SECRET),
    ):
        root.mkdir()
        (root / "a.md").write_text(text)
    declared = {
        name: Corpus(
            source=str(root),
            description=name,
            stages=("review-curate",),
            repos=("*",),
            public=public,
        )
        for name, root, public in (("standard", shared, True), ("minutes", kept, False))
    }
    pinned = corpora.freeze(tmp_path / "pinned", corpora.catalog(declared))
    guard = privacy.guard(pinned.manifest(), tmp_path / "cache")
    assert guard and guard.leaks(SECRET)
    assert not guard.leaks("every public frame carries a checksum of its own payload bytes")
    assert privacy.guard({}, tmp_path / "cache") is None

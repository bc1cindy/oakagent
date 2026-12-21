"""Detection of private corpus text copied into public output, however it is wrapped or
quoted."""

import hashlib
import re
import unicodedata
from array import array
from bisect import bisect_left
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import corpora, disk

SPAN = 10
# The scripts written without spaces between words: Thai, Lao, Burmese, Khmer, kana and Chinese
# characters. Each of their characters counts as a word.
UNSPACED = (
    "\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff"
    "\uf900-\ufaff\U00020000-\U0003ffff"
)
WORD = re.compile(rf"[{UNSPACED}]|[^\W_{UNSPACED}]+")


def shingles(text: str, span: int = SPAN) -> Iterator[int]:
    """Yields a 64-bit hash of every run of `span` consecutive words, lowercased. Punctuation,
    markup and line breaks do not change the words, so rewrapping or quoting a copied run keeps its
    hashes."""
    words = WORD.findall(unicodedata.normalize("NFKC", text).casefold())
    for i in range(len(words) - span + 1):
        digest = hashlib.blake2b(" ".join(words[i : i + span]).encode(), digest_size=8).digest()
        yield int.from_bytes(digest, "big")


class Private:
    """Sorted fingerprints of every word run in the private corpora, cached per file content."""

    def __init__(self, paths: Iterable[Path | str], cache: Path | None = None) -> None:
        values = array("Q")
        for path in paths:
            data = Path(path).read_bytes()
            name = hashlib.sha256(data).hexdigest() + f".words{SPAN}"
            stored = cache / name if cache else None
            part = array("Q")
            kept = stored.read_bytes() if stored and stored.is_file() else None
            if kept is not None and len(kept) % part.itemsize == 0:
                part.frombytes(kept)
            else:
                part = array("Q", sorted(set(shingles(data.decode(errors="replace")))))
                if stored:
                    disk.replace(stored, part.tobytes())
            values.extend(part)
        self.values = array("Q", sorted(values))

    def leaks(self, text: str) -> bool:
        """Returns whether `text` holds any `SPAN`-word run of the private corpora."""
        for value in shingles(text):
            i = bisect_left(self.values, value)
            if i < len(self.values) and self.values[i] == value:
                return True
        return False


def guard(manifest: Mapping[str, Any], cache: Path) -> Private | None:
    """Returns a detector over the private corpora of a pinned manifest, or None when it has none.
    Public corpora may be quoted, so they are left out."""
    paths = corpora.private_files(manifest)
    return Private(paths, cache) if paths else None

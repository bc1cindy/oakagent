from oakagent.basis import text


def test_digest_stable():
    assert text.digest({"b": 1, "a": 2}) == text.digest({"a": 2, "b": 1})


def test_jaccard():
    assert text.jaccard({"a", "b"}, {"b", "c"}) == 1 / 3


def test_similar_uses_identifiers():
    a = "`widget.run` leaks the handle on error"
    b = "The handle leaks on error in `widget.run`"
    assert text.similar(a, b)
    assert not text.similar(a, "Unrelated remark about `docs.build` ordering")

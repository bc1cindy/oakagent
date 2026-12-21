from oakagent.feedback import interpretations

BASE = dict(
    line_changed=False,
    thread_resolved=False,
    resolved_by_heard=False,
    objected=False,
    agreed=False,
    replied=False,
    file_changed_after=False,
    merged=False,
    final=False,
)


def s(**kw: bool | None) -> interpretations.Signals:
    return BASE | kw


def test_an_objection_outranks_a_changed_line() -> None:
    signals = s(objected=True, replied=True, line_changed=True)
    assert interpretations.read(signals).outcome == "pushback"


def test_a_changed_line_alone_needs_a_reading() -> None:
    r = interpretations.read(s(line_changed=True, merged=True, final=True))
    assert (r.outcome, r.needs_reading) == ("no-signal", True)


def test_a_silently_resolved_thread_needs_a_reading() -> None:
    r = interpretations.read(s(thread_resolved=True))
    assert (r.outcome, r.needs_reading) == ("no-signal", True)


def test_a_thread_resolved_by_someone_heard_is_resolved_unless_they_said_something() -> None:
    r = interpretations.read(s(thread_resolved=True, resolved_by_heard=True))
    assert (r.outcome, r.needs_reading) == ("resolved", False)
    r = interpretations.read(s(thread_resolved=True, resolved_by_heard=True, replied=True))
    assert (r.outcome, r.needs_reading) == ("no-signal", True)


def test_agreement_is_ack_and_silence_at_merge_is_ignored() -> None:
    assert interpretations.read(s(agreed=True, replied=True)).outcome == "ack"
    assert interpretations.read(s(merged=True, final=True)).outcome == "ignored"


def test_closed_without_merging_says_nothing() -> None:
    assert interpretations.read(s(final=True, agreed=True)).outcome == "no-signal"


def test_interpretations_are_pure() -> None:
    signals = s(line_changed=True)
    interpretations.read(signals)
    assert signals == s(line_changed=True)


def test_mixed_reactions_need_a_reading() -> None:
    r = interpretations.read(s(objected=True, agreed=True))
    assert (r.outcome, r.needs_reading) == ("no-signal", True)

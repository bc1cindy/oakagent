//! The audit chain checked against logs Python wrote and against every kind of tampering.

use oakdash_core::audit::{AuditState, Rotated, RotationLink};
use oakdash_core::chain::{Link, Rotation, canonical, digest, verify};
use oakdash_core::{Chain, ChainHash, Error};
use proptest::prelude::*;
use serde::Deserialize;
use serde_json::{Map, Value, json};

/// Python's own check of the same log, as `audit --json` prints it.
#[derive(Deserialize)]
struct Check {
    records: usize,
    head: ChainHash,
    broken_at: Option<usize>,
    state: Option<AuditState>,
    pending: Option<u64>,
    rotated: Option<Rotated>,
}

fn check(text: &str) -> Check {
    serde_json::from_str(text).unwrap()
}

const PYTHON_LOG: &str = include_str!("fixtures/synthetic/audit.jsonl");
const PYTHON_CHECK: &str = include_str!("fixtures/synthetic/audit.json");

#[test]
fn a_log_python_wrote_hashes_to_the_head_python_found() {
    let python = check(PYTHON_CHECK);
    let chain = verify(PYTHON_LOG, None).unwrap();
    assert_eq!((chain.records, chain.head), (python.records, python.head));
}

const ROTATED_LOG: &str = include_str!("fixtures/synthetic/audit_rotated.jsonl");

#[test]
fn a_rotated_log_carries_on_from_the_pin_that_ends_at_its_link() {
    let python = check(include_str!("fixtures/synthetic/audit_rotated.json"));
    let before = verify(PYTHON_LOG, None).unwrap();
    assert_eq!(
        (python.state, python.pending),
        (Some(AuditState::Intact), Some(0))
    );
    let rotated = python.rotated.unwrap();
    assert_eq!(rotated.link, Some(RotationLink::Kept));
    assert_eq!(
        (rotated.records, &rotated.head),
        (before.records, &before.head)
    );
    let chain = verify(ROTATED_LOG, Some(&before)).unwrap();
    assert_eq!((chain.records, &chain.head), (python.records, &python.head));
    assert_eq!(
        chain.rotated,
        Some(Rotation {
            records: 6,
            head: before.head.clone(),
            link: Link::Pinned
        })
    );
    let again = verify(ROTATED_LOG, Some(&chain)).unwrap();
    assert_eq!(again.rotated.unwrap().link, Link::Pinned);
}

#[test]
fn a_rotated_log_read_first_starts_at_its_link() {
    let chain = verify(ROTATED_LOG, None).unwrap();
    assert_eq!(chain.records, 9);
    assert_eq!(chain.rotated.unwrap().link, Link::First);
    let earlier = Chain::new(4, ChainHash::genesis());
    let unseen = verify(ROTATED_LOG, Some(&earlier)).unwrap();
    assert_eq!(unseen.rotated.unwrap().link, Link::Unseen);
}

#[test]
fn a_link_that_does_not_follow_the_pin_is_broken() {
    let before = verify(PYTHON_LOG, None).unwrap();
    let forged = include_str!("fixtures/synthetic/audit_forged_link.jsonl");
    assert_eq!(
        verify(forged, Some(&before)),
        Err(Error::ChainBroken { line: 1 })
    );
    let past = Chain::new(8, ChainHash::genesis());
    assert_eq!(
        verify(ROTATED_LOG, Some(&past)),
        Err(Error::ChainRewritten { records: 8 })
    );
}

#[test]
fn a_log_python_found_broken_breaks_at_the_same_line() {
    let python = check(include_str!("fixtures/synthetic/audit_broken.json"));
    let found = verify(include_str!("fixtures/synthetic/audit_broken.jsonl"), None);
    assert_eq!(python.broken_at, Some(3));
    assert_eq!(found, Err(Error::ChainBroken { line: 3 }));
}

const TORN_LOG: &str = include_str!("fixtures/synthetic/audit_torn.jsonl");

#[test]
fn a_log_python_closed_after_a_torn_line_hashes_to_the_head_python_found() {
    let python = check(include_str!("fixtures/synthetic/audit_torn.json"));
    assert_eq!(python.state, Some(AuditState::Unverified));
    let chain = verify(TORN_LOG, None).unwrap();
    assert_eq!((chain.records, chain.head), (python.records, python.head));
    assert_eq!((chain.torn, chain.open), (vec![3], false));
}

#[test]
fn a_last_line_cut_short_waits_for_the_append_that_closes_it() {
    let lines: Vec<&str> = TORN_LOG.lines().collect();
    let open = lines[..3].join("\n");
    let chain = verify(&open, None).unwrap();
    assert_eq!((chain.torn, chain.open), (vec![3], true));
    assert_eq!(
        verify(&format!("{open}\n"), None),
        Err(Error::ChainBroken { line: 3 })
    );
}

#[test]
fn a_torn_line_closed_by_a_record_without_torn_is_broken() {
    let lines: Vec<&str> = TORN_LOG.lines().collect();
    let skipped = [&lines[..3], &lines[4..]].concat().join("\n");
    assert_eq!(verify(&skipped, None), Err(Error::ChainBroken { line: 3 }));
}

#[test]
fn a_pinned_record_replaced_by_a_torn_line_fails_its_pin() {
    let lines: Vec<&str> = TORN_LOG.lines().collect();
    let pin = Chain::new(3, ChainHash::try_from("7".repeat(64)).unwrap());
    let open = lines[..3].join("\n");
    for log in [open.as_str(), TORN_LOG] {
        assert_eq!(
            verify(log, Some(&pin)),
            Err(Error::ChainRewritten { records: 3 })
        );
    }
}

#[test]
fn a_log_without_the_link_its_pin_saw_fails_the_pin() {
    let pin = verify(ROTATED_LOG, None).unwrap();
    for log in ["", PYTHON_LOG, TORN_LOG] {
        assert_eq!(
            verify(log, Some(&pin)),
            Err(Error::ChainRewritten { records: 9 })
        );
    }
}

#[test]
fn any_edited_line_of_a_python_log_is_found() {
    let lines: Vec<&str> = PYTHON_LOG.lines().collect();
    for (index, line) in lines.iter().enumerate() {
        let mut edited = lines.clone();
        let changed = line.replacen("\"at\":\"2", "\"at\":\"3", 1);
        edited[index] = &changed;
        assert_eq!(
            verify(&edited.join("\n"), None),
            Err(Error::ChainBroken { line: index + 1 })
        );
    }
}

/// Returns `records` chained as oakagent appends them, one line each.
fn sealed(records: &[Map<String, Value>]) -> Vec<String> {
    let mut prev = ChainHash::genesis();
    records
        .iter()
        .map(|record| {
            let mut body = record.clone();
            body.insert("prev".into(), json!(prev.as_str()));
            let hash = digest(&Value::Object(body.clone()));
            body.insert("hash".into(), json!(hash.as_str()));
            prev = hash;
            canonical(&Value::Object(body))
        })
        .collect()
}

fn records() -> impl Strategy<Value = Vec<Map<String, Value>>> {
    let record = (
        "[A-Z]{3,6}",
        "/repos/[a-z]{1,8}/[a-z]{1,8}/issues/[0-9]{1,4}",
        any::<bool>(),
    )
        .prop_map(|(method, path, sent)| {
            let outcome = if sent { "sent" } else { "failed: HTTP 422" };
            let record = json!({"method": method, "path": path, "outcome": outcome});
            record.as_object().cloned().unwrap()
        });
    proptest::collection::vec(record, 2..8)
}

fn log(lines: &[String]) -> String {
    lines
        .iter()
        .flat_map(|line| [line.as_str(), "\n"])
        .collect()
}

proptest! {
    #[test]
    fn an_untouched_log_is_intact(records in records()) {
        let lines = sealed(&records);
        let chain = verify(&log(&lines), None).unwrap();
        prop_assert_eq!(chain.records, lines.len());
    }

    #[test]
    fn a_changed_record_is_found(records in records(), pick: prop::sample::Index) {
        let mut lines = sealed(&records);
        let at = pick.index(lines.len());
        lines[at] = lines[at].replacen("\"method\":\"", "\"method\":\"X", 1);
        prop_assert_eq!(verify(&log(&lines), None), Err(Error::ChainBroken { line: at + 1 }));
    }

    #[test]
    fn a_removed_record_is_found(records in records(), pick: prop::sample::Index) {
        let mut lines = sealed(&records);
        let pin = verify(&log(&lines), None).unwrap();
        let at = pick.index(lines.len());
        lines.remove(at);
        let found = verify(&log(&lines), Some(&pin));
        if at == lines.len() {
            prop_assert_eq!(found, Err(Error::ChainRewritten { records: pin.records }));
        } else {
            prop_assert_eq!(found, Err(Error::ChainBroken { line: at + 1 }));
        }
    }

    #[test]
    fn reordered_records_are_found(records in records(), a: prop::sample::Index, b: prop::sample::Index) {
        let mut lines = sealed(&records);
        // The second index is drawn from the other lines, so no case is thrown away.
        let first = a.index(lines.len());
        let second = (first + 1 + b.index(lines.len() - 1)) % lines.len();
        lines.swap(first, second);
        let line = first.min(second) + 1;
        prop_assert_eq!(verify(&log(&lines), None), Err(Error::ChainBroken { line }));
    }

    #[test]
    fn a_log_rehashed_after_a_change_fails_its_pin(records in records(), pick: prop::sample::Index) {
        let pin = verify(&log(&sealed(&records)), None).unwrap();
        let mut changed = records.clone();
        let at = pick.index(changed.len());
        changed[at].insert("outcome".into(), json!("forged"));
        let rewritten = log(&sealed(&changed));
        prop_assert!(verify(&rewritten, None).is_ok());
        prop_assert_eq!(
            verify(&rewritten, Some(&pin)),
            Err(Error::ChainRewritten { records: pin.records })
        );
    }

    #[test]
    fn a_log_that_grew_past_its_pin_is_intact(records in records(), pick: prop::sample::Index) {
        let lines = sealed(&records);
        let kept = pick.index(lines.len()) + 1;
        let pin: Chain = verify(&log(&lines[..kept]), None).unwrap();
        prop_assert_eq!(verify(&log(&lines), Some(&pin)).unwrap().records, lines.len());
    }
}

//! The contract types read against outputs oakagent printed.
//!
//! `fixtures/sample` holds a `status` and a `fixes` in the shape a busy home prints, every value
//! made up; `fixtures/synthetic` holds outputs of a home built with oakagent's own writers.

use std::fmt::Debug;
use std::fs;
use std::path::PathBuf;

use oakdash_core::audit::{AuditLog, AuditState, RotationLink};
use oakdash_core::chain::verify;
use oakdash_core::events::ReviewOutcome;
use oakdash_core::fixes::LiveState;
use oakdash_core::mentions::FixState;
use oakdash_core::status::{Health, TickLock};
use oakdash_core::{
    Accepted, Comments, Config, Contract, Error, EventKind, Events, Fixes, Flows, History, Logs,
    Mentions, Operation, PrNumber, Pull, Rejudged, Reviews, RunFlow, Runs, Status, parse,
};
use proptest::prelude::*;
use serde::Serialize;
use serde_json::{Map, Value};

macro_rules! fixture {
    ($path:literal) => {
        include_str!(concat!("fixtures/", $path))
    };
}

const STATUS: &str = fixture!("sample/status.json");
const FIXES: &str = fixture!("sample/fixes.json");
const UNHEALTHY: &str = fixture!("synthetic/status.json");
const RUNNING_TICK: &str = fixture!("synthetic/status_running.json");
const RUNNING: &str = fixture!("synthetic/fixes.json");
const EVENTS: &str = fixture!("synthetic/events.json");
const EVENTS_SINCE: &str = fixture!("synthetic/events_since.json");
const EVENTS_REVIEW: &str = fixture!("synthetic/events_review.json");
const LOGS: &str = fixture!("synthetic/logs.json");
const MENTIONS: &str = fixture!("synthetic/mentions.json");
const REVIEWS: &str = fixture!("synthetic/reviews.json");
const REVIEWS_EXECUTION: &str = fixture!("synthetic/reviews_execution.json");
const PULL: &str = fixture!("synthetic/pull.json");
const CONFIG: &str = fixture!("synthetic/config.json");
const COMMENTS: &str = fixture!("synthetic/comments.json");
const IDENTITY: &str = fixture!("synthetic/identity.json");
const RUNS: &str = fixture!("synthetic/runs.json");
const RUN: &str = fixture!("synthetic/run.json");
const FLOWS: &str = fixture!("synthetic/flows.json");
const HISTORY: &str = fixture!("synthetic/history.json");
const OPERATION: &str = fixture!("synthetic/operation.json");
const REJUDGED: &str = fixture!("synthetic/rejudged.json");
const IDENTITY_REFUSED: &str = fixture!("synthetic/identity_refused.json");

#[test]
fn snapshots() {
    insta::assert_debug_snapshot!("sample_status", parse::<Status>(STATUS).unwrap());
    insta::assert_debug_snapshot!("sample_fixes", parse::<Fixes>(FIXES).unwrap());
    insta::assert_debug_snapshot!("unhealthy_status", parse::<Status>(UNHEALTHY).unwrap());
    insta::assert_debug_snapshot!("running_fixes", parse::<Fixes>(RUNNING).unwrap());
    insta::assert_debug_snapshot!("events", parse::<Events>(EVENTS).unwrap());
    insta::assert_debug_snapshot!("events_since", parse::<Events>(EVENTS_SINCE).unwrap());
    insta::assert_debug_snapshot!("logs", parse::<Logs>(LOGS).unwrap());
    insta::assert_debug_snapshot!("mentions", parse::<Mentions>(MENTIONS).unwrap());
    insta::assert_debug_snapshot!("reviews", parse::<Reviews>(REVIEWS).unwrap());
    insta::assert_debug_snapshot!("pull", parse::<Pull>(PULL).unwrap());
    insta::assert_debug_snapshot!("comments", parse::<Comments>(COMMENTS).unwrap());
}

#[test]
fn an_accepted_identity_names_its_head_and_a_pull_request_without_a_hold_is_refused() {
    let found: Accepted = parse(IDENTITY).unwrap();
    assert_eq!(found.pr, "acme/widget#7");
    assert!(found.head.is_some_and(|head| head.starts_with("c3d4e5f")));
    assert_eq!(found.accepted.len(), 1);
    assert!(matches!(
        parse::<Accepted>(IDENTITY_REFUSED),
        Err(Error::Refused(said)) if said.ends_with("has no identity hold to accept")
    ));
}

#[test]
fn config_reads_every_section_oakagent_printed() {
    let config: Config = parse(CONFIG).unwrap();
    assert_eq!(config.config["mode"], Value::from("dry"));
    let printed: Value = serde_json::from_str(CONFIG).unwrap();
    assert_eq!(Value::Object(config.config), printed["config"]);
}

#[test]
fn optional_fields_may_be_absent() {
    let bare = r#"{"schema_version": 1, "healthy": true, "free_gb": 9.5,
        "min_free_gb": 5, "stale_after_secs": 600}"#;
    let status: Status = parse(bare).unwrap();
    assert_eq!(status.last_tick, None);
    let run = r#"{"schema_version": 1, "fixes": [{"run": "0a", "state": "running"}]}"#;
    let older = &parse::<Fixes>(run).unwrap().fixes[0];
    assert_eq!((&older.live, &older.stage), (&None, &None));
    let older = r#"{"schema_version": 1, "queue": [{"repo": "acme/widget", "number": 1}]}"#;
    let reviews = parse::<Reviews>(older).unwrap();
    assert_eq!((reviews.open, reviews.ack_waits), (None, None));
}

#[test]
fn a_running_fix_names_its_last_stage_and_an_ended_one_none() {
    let found = parse::<Fixes>(RUNNING).unwrap();
    let stages: Vec<_> = found.fixes.iter().map(|run| run.stage.as_deref()).collect();
    assert_eq!(stages, [Some("fix-request-check-2"), None]);
}

#[test]
fn a_mention_carries_its_fix_only_when_it_asks_for_one() {
    let found = parse::<Mentions>(MENTIONS).unwrap();
    let states: Vec<_> = found
        .mentions
        .iter()
        .map(|mention| mention.fix.as_ref().map(|fix| fix.state.clone()))
        .collect();
    assert_eq!(
        states,
        [
            Some(FixState::Running),
            Some(FixState::Decided("would open a draft PR".into())),
            Some(FixState::Untrusted),
            None
        ]
    );
    let opened = found.mentions[1].fix.as_ref().unwrap();
    assert_eq!(opened.live, Some(LiveState::Done));
    assert!(
        opened
            .pr_url
            .as_deref()
            .is_some_and(|url| url.ends_with("/15"))
    );
    let waiting = r#"{"schema_version": 1, "mentions": [{"repo": "acme/widget", "number": 2,
        "fix": {"state": "waiting", "rounds": 0}}]}"#;
    let waiting = parse::<Mentions>(waiting).unwrap();
    let fix = waiting.mentions[0].fix.as_ref().unwrap();
    assert_eq!(
        (&fix.state, fix.live, &fix.pr_url),
        (&FixState::Waiting, None, &None)
    );
    assert!(!waiting.mentions[0].read);
}

#[test]
fn a_running_tick_carries_its_heartbeat_and_its_problems() {
    let status = parse::<Status>(RUNNING_TICK).unwrap();
    let TickLock::Held {
        since: Some(_),
        heartbeat: Some(beat),
    } = &status.lock
    else {
        panic!("{:?}", status.lock);
    };
    assert_eq!(beat.as_str(), "2026-11-25T09:58:00+00:00");
    assert!(matches!(
        &status.health,
        Health::Unhealthy(problems) if problems[0].starts_with("the running tick's heartbeat stopped")
    ));
    let idle = parse::<Status>(UNHEALTHY).unwrap();
    assert_eq!(idle.lock, TickLock::Free);
}

#[test]
fn the_review_and_signal_events_read_with_their_fields() {
    let page = parse::<Events>(EVENTS_REVIEW).unwrap();
    let kinds: Vec<&EventKind> = page.events.iter().map(|event| &event.kind).collect();
    assert!(matches!(
        kinds[1],
        EventKind::ReviewStarted { repo, number: PrNumber(12), head: Some(head) }
            if repo == "acme/widget" && head == "1111111aaaa"
    ));
    assert!(
        matches!(kinds[3], EventKind::SlotWaiting(attempt) if attempt.stage == "review-curate")
    );
    assert!(matches!(
        kinds[4],
        EventKind::StageEnded { secs, queued_secs: Some(queued), .. } if (*secs - 240.0).abs() < 1e-9 && (*queued - 58.0).abs() < 1e-9
    ));
    assert!(matches!(
        kinds[4],
        EventKind::StageEnded { phases, .. }
            if phases.keys().map(String::as_str).collect::<Vec<_>>() == ["create", "teardown", "upload"]
                && (phases["upload"] - 2.5).abs() < 1e-9
    ));
    assert!(matches!(
        kinds[5],
        EventKind::LockHeld {
            number: Some(PrNumber(3)),
            ..
        }
    ));
    assert!(matches!(
        kinds[6],
        EventKind::MemoryShed { width: Some(1), .. }
    ));
    assert!(matches!(
        kinds[7],
        EventKind::BudgetHit {
            stage: Some(_),
            repo: None,
            ..
        }
    ));
    assert!(matches!(
        kinds[9],
        EventKind::DiskFloor { free_gb: Some(_) }
    ));
    assert!(matches!(
        kinds[10],
        EventKind::ReviewEnded {
            outcome: ReviewOutcome::Deferred,
            ..
        }
    ));
    assert!(matches!(
        kinds[12],
        EventKind::ReviewEnded {
            outcome: ReviewOutcome::Unknown,
            ..
        }
    ));
    let older = parse::<Events>(EVENTS).unwrap();
    assert!(older.events.iter().all(|event| !matches!(
        event.kind,
        EventKind::StageEnded {
            queued_secs: Some(_),
            ..
        }
    )));
    assert!(older.events.iter().all(|event| !matches!(
        &event.kind,
        EventKind::StageEnded { phases, .. } if !phases.is_empty()
    )));
}

#[test]
fn a_run_names_where_each_finding_came_from_and_where_it_ended() {
    let runs = parse::<Runs>(RUNS).unwrap();
    assert_eq!(runs.runs[0].run, "runs/acme-widget-pr5/r2");
    assert!(runs.runs[1].failed);
    let run = parse::<RunFlow>(RUN).unwrap();
    let ids: Vec<&str> = run.flow.iter().map(|f| f.id.as_str()).collect();
    assert_eq!(ids, ["f1", "f2", "f4", "g1"]);
    assert_eq!(run.flow[0].samples, [1, 2]);
    assert_eq!(
        run.flow[0].reached.last().map(String::as_str),
        Some("final")
    );
    let dropped = run.flow[1].dropped.as_ref().unwrap();
    assert_eq!(
        (dropped.step.as_str(), dropped.cause.as_deref()),
        ("crosscheck", Some("refuted"))
    );
    assert_eq!(run.flow[2].dropped.as_ref().unwrap().cause, None);
    let reworded = run.flow[0].reworded.as_ref().unwrap();
    assert_eq!(reworded.at.as_deref(), Some("crosscheck"));
    assert_eq!(reworded.rechecked, ["verify", "crosscheck"]);
    assert_eq!(run.flow[1].reworded, None);
    assert_eq!(
        (run.flow[3].from.as_str(), run.flow[3].posted),
        ("guard", true)
    );
    let older = r#"{"schema_version": 1, "run": "runs/x/r1", "chain": []}"#;
    assert_eq!(parse::<RunFlow>(older).unwrap().flow, []);
    let steps: Vec<&str> = run.chain.iter().map(|link| link.step.as_str()).collect();
    assert_eq!(steps, ["samples", "curator", "final"]);
    assert_eq!(run.flow[0].outcome.as_deref(), Some("resolved"));
    assert_eq!(run.flow[1].outcome, None);
}

#[test]
fn the_rejudged_sample_counts_each_step_s_verdicts() {
    let rejudged = parse::<Rejudged>(REJUDGED).unwrap();
    assert_eq!(rejudged.seed, Some(1));
    let curator = &rejudged.steps[0];
    assert_eq!(
        (
            curator.step.as_str(),
            curator.sampled,
            curator.judged,
            curator.confirmed,
            curator.open
        ),
        ("curator", 15, 12, 3, 1)
    );
    assert_eq!(rejudged.level, Some(0.9));
    assert_eq!(curator.interval, Some([0.061, 0.549]));
    assert_eq!(rejudged.steps[1].interval, None);
    let bare = r#"{"schema_version": 1}"#;
    assert_eq!(parse::<Rejudged>(bare).unwrap().steps, []);
}

#[test]
fn the_operation_counts_each_stage_hour_and_day() {
    let operation = parse::<Operation>(OPERATION).unwrap();
    assert_eq!(operation.window_days, 7);
    assert_eq!(
        operation.oldest.as_deref(),
        Some("2026-12-01T00:00:00+00:00")
    );
    let commit = &operation.stages[0];
    assert_eq!(
        (commit.stage.as_str(), commit.attempts),
        ("review-commit", 5)
    );
    assert_eq!(commit.outcomes.get("failed"), Some(&1));
    assert_eq!(
        commit.ok_secs.map(|secs| (secs.p50, secs.p90)),
        Some((200, 300))
    );
    assert_eq!(operation.stages[1].ok_secs, None);
    assert_eq!(
        (commit.billed, commit.tokens.map(|each| each.p90)),
        (400, Some(300))
    );
    assert_eq!(
        (operation.stages[1].billed, operation.stages[1].tokens),
        (0, None)
    );
    assert_eq!(operation.hours[0].busy_secs, 4200);
    assert_eq!(
        (operation.hours[0].most, operation.hours[0].waiting),
        (2, 1)
    );
    assert_eq!(operation.days[0].outcomes.get("posted"), Some(&1));
    let bare = r#"{"schema_version": 1}"#;
    assert_eq!(parse::<Operation>(bare).unwrap().stages, []);
}

#[test]
fn the_history_counts_each_week_and_dates_each_recipe() {
    let history = parse::<History>(HISTORY).unwrap();
    assert_eq!(history.repos, ["acme/gadget", "acme/widget"]);
    let weeks: Vec<(&str, u32)> = history
        .weeks
        .iter()
        .map(|week| (week.week.as_str(), week.posted))
        .collect();
    assert_eq!(
        weeks,
        [("2026-11-09", 2), ("2026-11-16", 0), ("2026-11-23", 1)]
    );
    assert_eq!(history.weeks[0].outcomes.get("pushback"), Some(&1));
    assert_eq!(history.recipes[1].since, "2026-11-18T00:00:00+00:00");
    assert_eq!(history.stale_days, 14);
    assert!(history.weeks.last().is_some_and(|week| week.young));
    assert!(!history.weeks[0].young);
    let area = &history.areas[0];
    assert_eq!(
        (area.repo.as_str(), area.area.as_str()),
        ("acme/widget", "crates/net")
    );
    assert_eq!(area.outcomes.get("resolved"), Some(&1));
    let bare = r#"{"schema_version": 1}"#;
    assert_eq!(parse::<History>(bare).unwrap().weeks, []);
}

#[test]
fn the_flows_sum_each_step_with_its_drops_and_each_outcome() {
    let flows = parse::<Flows>(FLOWS).unwrap();
    assert_eq!((flows.runs, flows.repos.len()), (2, 2));
    assert_eq!(flows.order, ["samples", "curator", "final"]);
    let curator = &flows.steps[1];
    assert_eq!((curator.step.as_str(), curator.reached), ("curator", 6));
    let duplicate = &curator.dropped[0];
    assert_eq!(
        (duplicate.cause.as_str(), duplicate.count),
        ("duplicate", 1)
    );
    assert_eq!(duplicate.examples[0].id, "r3-2");
    assert_eq!(flows.posted.count, 5);
    let resolved = &flows.posted.outcomes[1];
    assert_eq!((resolved.outcome.as_str(), resolved.count), ("resolved", 1));
    assert_eq!(resolved.examples[0].title, None);
    let newer = &flows.recipes[1];
    assert_eq!(
        (newer.recipe.as_str(), newer.runs, newer.posted),
        ("222222222222", 1, 2)
    );
    assert_eq!(newer.reached.get("final"), Some(&2));
    assert_eq!(newer.dropped_at.get("curator"), Some(&1));
    assert!(flows.recipes[0].dropped_at.is_empty());
    let bare = r#"{"schema_version": 1}"#;
    assert_eq!(parse::<Flows>(bare).unwrap().posted.count, 0);
}

/// Asserts that oakagent printed every field `read` holds, so a field renamed there does not pass
/// for one left at its default here.
fn printed_in(read: &Value, printed: &Value, place: &str) {
    match (read, printed) {
        (Value::Object(read), Value::Object(printed)) => {
            for (key, value) in read {
                let place = format!("{place}.{key}");
                let found = printed.get(key);
                printed_in(value, found.unwrap_or_else(|| panic!("no {place}")), &place);
            }
        }
        (Value::Array(read), Value::Array(printed)) => {
            for (read, printed) in read.iter().zip(printed) {
                printed_in(read, printed, place);
            }
        }
        _ => {}
    }
}

/// Asserts that `text`, printed by the command `name`, holds what its type reads.
fn holds<T: Contract + Serialize>(name: &str, text: &str) {
    let read = parse::<T>(text).unwrap_or_else(|error| panic!("{name}: {error}"));
    let read = serde_json::to_value(read).unwrap();
    // The home has one of everything but a problem and a head given up on.
    for (field, value) in read.as_object().unwrap() {
        let quiet = ["problems", "exhausted"].contains(&field.as_str());
        assert!(
            quiet || *value != serde_json::json!([]),
            "no {name}.{field}"
        );
    }
    printed_in(&read, &serde_json::from_str(text).unwrap(), name);
}

/// Reads what the commands print on a small home: `tests/test_dashboard.py` writes it to the
/// folder `OAKDASH_CONTRACT` names. Does nothing without one.
#[test]
fn every_command_prints_what_its_type_reads() {
    let Some(folder) = std::env::var_os("OAKDASH_CONTRACT").map(PathBuf::from) else {
        return;
    };
    let text = |name: &str| fs::read_to_string(folder.join(format!("{name}.json"))).unwrap();
    holds::<Status>("status", &text("status"));
    holds::<Fixes>("fixes", &text("fixes"));
    holds::<Reviews>("reviews", &text("reviews"));
    holds::<Mentions>("mentions", &text("mentions"));
    holds::<Events>("events", &text("events"));
    holds::<Logs>("logs", &text("logs"));
    holds::<Pull>("pr", &text("pr"));
    holds::<Comments>("comments", &text("comments"));
    holds::<Runs>("runs", &text("runs"));
    holds::<RunFlow>("run", &text("run"));
    holds::<Flows>("flows", &text("flows"));
    holds::<History>("history", &text("history"));
    holds::<Operation>("operation", &text("operation"));
    holds::<Rejudged>("rejudge", &text("rejudge"));
    holds::<Accepted>("identity", &text("identity"));
    assert!(!parse::<Config>(&text("config")).unwrap().config.is_empty());
    assert!(matches!(
        parse::<Accepted>(&text("refusal")),
        Err(Error::Refused(_))
    ));

    let audit = text("audit");
    let read: AuditLog = parse(&audit).unwrap();
    let printed: Value = serde_json::from_str(&audit).unwrap();
    let chain = verify(&read.log, None).unwrap();
    assert_eq!(printed["records"], chain.records);
    assert_eq!(printed["head"], chain.head.as_str());
    assert_eq!(printed["torn"], serde_json::json!(chain.torn));
    assert_eq!(read.state, Some(AuditState::Intact));
    assert_eq!(read.pending, Some(0));
    assert_eq!(read.rotated.unwrap().link, Some(RotationLink::Kept));
    assert!(printed.get("broken_at").is_some());
    assert!(printed.get("unreadable").is_some());

    // Logs as writes, kills and full disks leave them.
    for seed in 0..40 {
        let audit = text(&format!("audit-{seed}"));
        let read: AuditLog = parse(&audit).unwrap();
        let printed: Value = serde_json::from_str(&audit).unwrap();
        let chain = verify(&read.log, None).unwrap_or_else(|error| panic!("{seed}: {error}"));
        assert_eq!(printed["records"], chain.records, "{seed}");
        assert_eq!(printed["head"], chain.head.as_str(), "{seed}");
        assert_eq!(printed["torn"], serde_json::json!(chain.torn), "{seed}");
    }
}

/// Fields whose keys are data, not names: a key added there is an entry, not an unknown field.
const MAPS: [&str; 12] = [
    "reached",
    "dropped_at",
    "scores",
    "counts",
    "verdicts",
    "tokens",
    "by_reason",
    "skipped_by",
    "models",
    "party",
    "phases",
    "outcomes",
];

/// Adds `extra` to every object in `value` outside the maps, under keys no reader knows.
fn widen(value: &mut Value, extra: &Map<String, Value>) {
    match value {
        Value::Object(map) => {
            for (key, item) in map.iter_mut() {
                if !MAPS.contains(&key.as_str()) {
                    widen(item, extra);
                }
            }
            map.extend(extra.iter().map(|(k, v)| (format!("x-{k}"), v.clone())));
        }
        Value::Array(items) => items.iter_mut().for_each(|item| widen(item, extra)),
        _ => {}
    }
}

fn same_when_widened<T: Contract + PartialEq + Debug>(text: &str, extra: &Map<String, Value>) {
    let mut wide: Value = serde_json::from_str(text).unwrap();
    widen(&mut wide, extra);
    assert_eq!(
        parse::<T>(&wide.to_string()).unwrap(),
        parse::<T>(text).unwrap()
    );
}

fn json() -> impl Strategy<Value = Value> {
    let leaf = prop_oneof![
        Just(Value::Null),
        any::<bool>().prop_map(Value::from),
        any::<i64>().prop_map(Value::from),
        (-1e9..1e9f64).prop_map(Value::from),
        ".{0,8}".prop_map(Value::from),
    ];
    leaf.prop_recursive(2, 8, 3, |inner| {
        prop_oneof![
            prop::collection::vec(inner.clone(), 0..3).prop_map(Value::Array),
            prop::collection::btree_map("[a-z]{1,4}", inner, 0..3)
                .prop_map(|map| Value::Object(map.into_iter().collect())),
        ]
    })
}

proptest! {
    #[test]
    fn unknown_fields_are_ignored(extra in prop::collection::btree_map("[a-z_]{1,6}", json(), 1..3)) {
        let extra: Map<String, Value> = extra.into_iter().collect();
        same_when_widened::<Status>(STATUS, &extra);
        same_when_widened::<Status>(UNHEALTHY, &extra);
        same_when_widened::<Fixes>(FIXES, &extra);
        same_when_widened::<Fixes>(RUNNING, &extra);
        same_when_widened::<Events>(EVENTS, &extra);
        same_when_widened::<Logs>(LOGS, &extra);
        same_when_widened::<Mentions>(MENTIONS, &extra);
        same_when_widened::<Reviews>(REVIEWS, &extra);
        same_when_widened::<Reviews>(REVIEWS_EXECUTION, &extra);
        same_when_widened::<Pull>(PULL, &extra);
        same_when_widened::<Comments>(COMMENTS, &extra);
        same_when_widened::<Runs>(RUNS, &extra);
        same_when_widened::<RunFlow>(RUN, &extra);
        same_when_widened::<Flows>(FLOWS, &extra);
        same_when_widened::<History>(HISTORY, &extra);
        same_when_widened::<Operation>(OPERATION, &extra);
        same_when_widened::<Rejudged>(REJUDGED, &extra);
    }
}

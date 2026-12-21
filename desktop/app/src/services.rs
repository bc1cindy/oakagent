//! Each service's recent work, read from the stage attempts that ended: how many, and on which
//! pull requests.

use std::collections::{BTreeMap, BTreeSet};

use oakdash_core::events::{Event, EventKind};

use crate::active::number;
use crate::format::span;
use crate::rows::place;

/// How far back the attempts counted reach.
pub const WINDOW_SECS: f64 = 3600.0;

/// The services, in the order the page lists them.
pub const SERVICES: [&str; 10] = [
    "review",
    "description",
    "commits",
    "decisions",
    "typos",
    "docs",
    "conversations",
    "chat",
    "follow-up",
    "fix",
];

/// Returns the service `stage` belongs to, read off its name; `other` for one of none.
pub fn service(stage: &str) -> &'static str {
    // The first prefix that matches wins, so `comment-chat` is not a conversation.
    const PREFIXES: [(&str, &str); 10] = [
        ("review-", "review"),
        ("comment-description", "description"),
        ("comment-commits", "commits"),
        ("comment-decisions", "decisions"),
        ("comment-typos", "typos"),
        ("comment-docs", "docs"),
        ("comment-chat", "chat"),
        ("comment-", "conversations"),
        ("followup-", "follow-up"),
        ("fix-", "fix"),
    ];
    PREFIXES
        .iter()
        .find(|(prefix, _)| stage.starts_with(prefix))
        .map_or("other", |(_, service)| service)
}

/// One service's recent work.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Did {
    /// The stage attempts that ended.
    pub attempts: usize,
    /// The places they worked on, such as `widget#12`.
    pub places: BTreeSet<String>,
}

/// Returns each service's work in the `WINDOW_SECS` before `now`. A service that did nothing
/// is absent.
pub fn lately<'a>(
    events: impl Iterator<Item = &'a Event>,
    now: f64,
) -> BTreeMap<&'static str, Did> {
    let mut found: BTreeMap<&'static str, Did> = BTreeMap::new();
    for event in events {
        let EventKind::StageEnded { attempt, .. } = &event.kind else {
            continue;
        };
        if event.at.seconds().is_none_or(|at| now - at > WINDOW_SECS) {
            continue;
        }
        let did = found.entry(service(&attempt.stage)).or_default();
        did.attempts += 1;
        if let Some(repo) = attempt.repo.as_deref() {
            let pull = attempt.run.as_deref().and_then(number);
            did.places.insert(place(Some(repo), pull));
        }
    }
    found
}

/// The phases of a sandbox session, in the order a session runs them.
const PHASES: [&str; 3] = ["create", "upload", "teardown"];

/// Returns the median seconds each phase of `PHASES` took over the stage attempts that ended in
/// the `WINDOW_SECS` before `now`, in that order, and how many attempts said their phases. A
/// phase no attempt said is left out.
pub fn sandbox<'a>(
    events: impl Iterator<Item = &'a Event>,
    now: f64,
) -> (Vec<(&'static str, f64)>, usize) {
    let mut said: BTreeMap<&str, Vec<f64>> = BTreeMap::new();
    let mut sessions = 0;
    for event in events {
        let EventKind::StageEnded { phases, .. } = &event.kind else {
            continue;
        };
        if phases.is_empty() || event.at.seconds().is_none_or(|at| now - at > WINDOW_SECS) {
            continue;
        }
        sessions += 1;
        for name in PHASES {
            if let Some(secs) = phases.get(name) {
                said.entry(name).or_default().push(*secs);
            }
        }
    }
    let medians = PHASES
        .into_iter()
        .filter_map(|name| Some((name, median(said.get_mut(name)?))))
        .collect();
    (medians, sessions)
}

/// Returns the median of `values`, which is not empty: the mean of the middle two for an even
/// count.
fn median(values: &mut [f64]) -> f64 {
    values.sort_by(f64::total_cmp);
    let middle = values.len() / 2;
    if values.len().is_multiple_of(2) {
        f64::midpoint(values[middle - 1], values[middle])
    } else {
        values[middle]
    }
}

/// Returns `medians` as one line, such as `create 41 s · upload 2 s · teardown 19 s`.
pub fn phase_line(medians: &[(&str, f64)]) -> String {
    medians
        .iter()
        .map(|(name, secs)| format!("{name} {}", span(*secs)))
        .collect::<Vec<_>>()
        .join(" · ")
}

#[cfg(test)]
mod tests {
    use super::*;
    use oakdash_core::events::{Attempt, StageOutcome};
    use oakdash_core::{Cursor, Timestamp};

    #[test]
    fn a_stage_belongs_to_the_service_its_name_starts_with() {
        assert_eq!(service("review-verify"), "review");
        assert_eq!(service("comment-description-verify"), "description");
        assert_eq!(service("comment-chat-verify"), "chat");
        assert_eq!(service("comment-converse-blind"), "conversations");
        assert_eq!(service("followup-threads"), "follow-up");
        assert_eq!(service("fix-judge"), "fix");
        assert_eq!(service("unheard-of"), "other");
    }

    fn ended(at: &str, phases: &[(&str, f64)]) -> Event {
        Event {
            seq: Cursor(1),
            at: Timestamp::new(format!("2026-12-01T10:{at}:00+00:00")),
            kind: EventKind::StageEnded {
                attempt: Attempt {
                    stage: "review-verify".to_owned(),
                    model: None,
                    repo: None,
                    attempt: 1,
                    run: None,
                },
                outcome: StageOutcome::Ok,
                secs: 1.0,
                queued_secs: None,
                phases: phases
                    .iter()
                    .map(|(name, secs)| ((*name).to_owned(), *secs))
                    .collect(),
            },
        }
    }

    #[test]
    fn each_phase_reads_as_its_median_over_the_hours_sessions() {
        let events = [
            ended("00", &[("create", 100.0)]),
            ended("50", &[("create", 4.0), ("upload", 1.0)]),
            ended("55", &[("create", 8.0), ("upload", 3.0), ("teardown", 2.0)]),
            ended("56", &[]),
        ];
        let now = Timestamp::new("2026-12-01T11:10:00+00:00".to_owned())
            .seconds()
            .unwrap();
        let (medians, sessions) = sandbox(events.iter(), now);
        assert_eq!(sessions, 2);
        let read: Vec<(&str, f64)> = medians.iter().map(|(n, s)| (*n, *s)).collect();
        assert_eq!(read, [("create", 6.0), ("upload", 2.0), ("teardown", 2.0)]);
    }

    #[test]
    fn the_phases_read_in_the_order_a_session_runs_them() {
        let medians = vec![("create", 41.0), ("upload", 2.0), ("teardown", 19.0)];
        assert_eq!(
            phase_line(&medians),
            "create 41 s · upload 2 s · teardown 19 s"
        );
    }

    #[test]
    fn every_service_named_is_one_the_page_lists() {
        for stage in [
            "review-x",
            "comment-typos",
            "comment-docs",
            "comment-commits",
            "fix-x",
        ] {
            assert!(SERVICES.contains(&service(stage)), "{stage}");
        }
    }
}

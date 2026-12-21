//! The stage attempts in flight, read from the events. Each began and has not ended, and a
//! review, a fix, a conversation or the chat may run it.

use oakdash_core::events::Attempt;
use oakdash_core::{Event, EventKind, PrNumber, Timestamp};

/// An attempt older than this with no end is taken as killed, since no stage runs that long.
pub const STALE_SECS: f64 = 3.0 * 3600.0;

/// One stage attempt running.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Active<'a> {
    /// The job the stage belongs to: `review`, `fix`, `reply` or `chat`, else the stage itself.
    pub kind: &'a str,
    /// The stage, such as `fix-judge`.
    pub stage: &'a str,
    /// The repository, when the attempt names one.
    pub repo: Option<&'a str>,
    /// The pull request or issue, when the attempt's folder names one.
    pub number: Option<PrNumber>,
    /// When it began.
    pub began: &'a Timestamp,
    folder: &'a str,
}

/// Returns the job `stage` belongs to, named by the prefix its family of stages shares.
pub fn kind(stage: &str) -> &str {
    match stage.split_once('-').map_or(stage, |(head, _)| head) {
        "review" => "review",
        "fix" => "fix",
        "comment" => "reply",
        "chat" => "chat",
        _ => stage,
    }
}

/// Returns the number in an attempt's folder, as `runs/<repo>-pr12/...` or
/// `runs/fix/<repo>-pr12/...` names it.
pub fn number(folder: &str) -> Option<PrNumber> {
    let named = folder
        .split('/')
        .find_map(|part| part.rsplit_once("-pr").map(|(_, n)| n))?;
    (!named.is_empty() && named.bytes().all(|b| b.is_ascii_digit()))
        .then(|| named.parse().ok().map(PrNumber))?
}

/// Reads `events`, oldest first, into the attempts still running as of `now`, the oldest first.
///
/// A tick's start or end drops the review attempts, since only a tick reviews and a killed tick
/// ends none. An attempt that began more than [`STALE_SECS`] before `now` is dropped too.
pub fn active<'a>(events: impl IntoIterator<Item = &'a Event>, now: f64) -> Vec<Active<'a>> {
    let mut found: Vec<Active<'a>> = Vec::new();
    for event in events {
        match &event.kind {
            EventKind::TickStarted | EventKind::TickEnded { .. } => {
                found.retain(|active| active.kind != "review");
            }
            EventKind::StageStarted(attempt) => {
                let Some(folder) = attempt.run.as_deref() else {
                    continue;
                };
                if found.iter().all(|active| active.folder != folder) {
                    found.push(started(attempt, folder, &event.at));
                }
            }
            EventKind::StageEnded { attempt, .. } => {
                found.retain(|active| Some(active.folder) != attempt.run.as_deref());
            }
            _ => {}
        }
    }
    found.retain(|active| {
        active
            .began
            .seconds()
            .is_some_and(|at| now - at < STALE_SECS)
    });
    found
}

/// One job in flight: a review, a fix, a reply or the chat on one place, with all its attempts.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Job<'a> {
    /// The job, as [`kind`] names it.
    pub kind: &'a str,
    /// The repository, when its attempts name one.
    pub repo: Option<&'a str>,
    /// The pull request or issue, when its attempts' folders name one.
    pub number: Option<PrNumber>,
    /// When its oldest attempt still running began.
    pub began: &'a Timestamp,
    /// The stage of its newest attempt.
    pub stage: &'a str,
    /// How many of its attempts run at once; a review verifies its findings in parallel.
    pub attempts: usize,
}

/// Returns `found` as one job per kind and place, in the order each first began, so a review
/// running several stages at once is one line.
pub fn jobs<'a>(found: &[Active<'a>]) -> Vec<Job<'a>> {
    let mut jobs: Vec<Job<'a>> = Vec::new();
    for active in found {
        let same = |job: &&mut Job<'a>| {
            (job.kind, job.repo, job.number) == (active.kind, active.repo, active.number)
        };
        match jobs.iter_mut().find(same) {
            Some(job) => {
                job.stage = active.stage;
                job.attempts += 1;
            }
            None => jobs.push(Job {
                kind: active.kind,
                repo: active.repo,
                number: active.number,
                began: active.began,
                stage: active.stage,
                attempts: 1,
            }),
        }
    }
    jobs
}

fn started<'a>(attempt: &'a Attempt, folder: &'a str, at: &'a Timestamp) -> Active<'a> {
    Active {
        kind: kind(&attempt.stage),
        stage: &attempt.stage,
        repo: attempt.repo.as_deref(),
        number: number(folder),
        began: at,
        folder,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeMap;

    use oakdash_core::Cursor;
    use oakdash_core::events::StageOutcome;

    fn at(seconds: &str) -> Timestamp {
        Timestamp::new(format!("2026-12-01T10:00:{seconds}+00:00"))
    }

    fn attempt(stage: &str, run: &str) -> Attempt {
        Attempt {
            stage: stage.to_owned(),
            model: None,
            repo: Some("acme/widget".to_owned()),
            attempt: 1,
            run: Some(run.to_owned()),
        }
    }

    fn event(seq: u64, kind: EventKind) -> Event {
        Event {
            seq: Cursor(seq),
            at: at("00"),
            kind,
        }
    }

    #[test]
    fn an_attempt_runs_from_its_start_to_its_end() {
        let fix = attempt(
            "fix-judge",
            "runs/fix/acme-widget-pr7/r/stages/fix-judge-1/attempt-1",
        );
        let reply = attempt("comment-converse", "state/conversations/c/stages/a");
        let events = [
            event(1, EventKind::StageStarted(fix.clone())),
            event(2, EventKind::StageStarted(reply.clone())),
            event(
                3,
                EventKind::StageEnded {
                    attempt: reply,
                    outcome: StageOutcome::Ok,
                    secs: 1.0,
                    queued_secs: None,
                    phases: BTreeMap::new(),
                },
            ),
        ];
        let now = at("30").seconds().unwrap();
        let found = active(&events, now);
        assert_eq!(found.len(), 1);
        assert_eq!((found[0].kind, found[0].number), ("fix", Some(PrNumber(7))));
    }

    #[test]
    fn a_tick_boundary_drops_reviews_and_age_drops_any() {
        let review = attempt("review-verify", "runs/acme-widget-pr3/r/stages/v/attempt-1");
        let chat = attempt("chat-answer", "chat/x/attempt-1");
        let events = [
            event(1, EventKind::StageStarted(review)),
            event(2, EventKind::StageStarted(chat)),
            event(3, EventKind::TickStarted),
        ];
        let now = at("30").seconds().unwrap();
        let kinds: Vec<_> = active(&events, now).iter().map(|a| a.kind).collect();
        assert_eq!(kinds, ["chat"]);
        assert_eq!(active(&events, now + STALE_SECS).len(), 0);
    }

    #[test]
    fn a_review_running_stages_at_once_is_one_job() {
        let one = attempt(
            "review-verify",
            "runs/acme-widget-pr3/r/stages/v-1/attempt-1",
        );
        let two = attempt(
            "review-verify",
            "runs/acme-widget-pr3/r/stages/v-2/attempt-1",
        );
        let fix = attempt("fix-judge", "runs/fix/acme-widget-pr3/r/stages/j/attempt-1");
        let events = [
            event(1, EventKind::StageStarted(one)),
            event(2, EventKind::StageStarted(two)),
            event(3, EventKind::StageStarted(fix)),
        ];
        let found = jobs(&active(&events, at("30").seconds().unwrap()));
        let seen: Vec<_> = found.iter().map(|job| (job.kind, job.attempts)).collect();
        assert_eq!(seen, [("review", 2), ("fix", 1)]);
    }

    #[test]
    fn each_family_of_stages_names_what_runs_it() {
        assert_eq!(kind("review-curate"), "review");
        assert_eq!(kind("fix-request-check"), "fix");
        assert_eq!(kind("comment-converse"), "reply");
        assert_eq!(kind("triage"), "triage");
    }
}

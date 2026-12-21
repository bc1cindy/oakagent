//! The review queue: every open pull request the last tick listed that is not reviewed at its
//! head, with a short reason, and the listing's age once it is old enough to doubt.

use oakdash_core::reviews::{Open, QueueReason, Queued};

use crate::clock;
use crate::format::span;
use crate::rows::{Line, place};
use crate::style::Tone;

/// How old a listing may be before its age is shown: the tick records the queue every two
/// minutes, so an older one is stale.
const LISTED_FRESH: f64 = 5.0 * 60.0;

/// Returns the queued pull requests that need a review, in the queue's order. A reason this
/// reader does not know, or none from an older oakagent, counts as needing one.
pub fn needing(queue: &[Queued]) -> Vec<&Queued> {
    queue
        .iter()
        .filter(|queued| queued.reason != Some(QueueReason::Reviewed))
        .collect()
}

/// Returns how long ago the tick listed the open pull requests, as of `now`, once that is over
/// [`LISTED_FRESH`]; `None` while it is fresh or unknown.
pub fn listed_ago(open: Option<&Open>, now: f64) -> Option<String> {
    let at = open?.at.as_ref()?.seconds()?;
    let age = now - at;
    (age > LISTED_FRESH).then(|| format!("listed {} ago", span(age)))
}

/// Returns why `queued` waits, in a word or two, a backoff with its retry in local time,
/// `offset` seconds from UTC.
pub fn reason(queued: &Queued, offset: i64) -> (String, Tone) {
    let said = match queued.reason {
        None | Some(QueueReason::Other) => "other",
        Some(QueueReason::New) => "new",
        Some(QueueReason::NewHead) => "new head",
        Some(QueueReason::Due) => "due",
        Some(QueueReason::Reviewed) => "reviewed",
        Some(QueueReason::PendingPost) => "to post",
        Some(QueueReason::Backoff) => {
            let said = queued.retry_after.as_ref().map_or_else(
                || "backoff".to_owned(),
                |at| format!("retry {}", clock::hour_minute(at, offset)),
            );
            return (said, Tone::Busy);
        }
        Some(QueueReason::Exhausted) => "failed often",
        Some(QueueReason::Cut) => "cut",
        Some(QueueReason::CoverageOwed) => "parts left",
        Some(QueueReason::Budget) => "budget",
        Some(QueueReason::RecipeCap) => "recipe cap",
        Some(QueueReason::Settling) => "settling",
        Some(QueueReason::Unknown) => "no head yet",
    };
    let tone = match queued.reason {
        Some(QueueReason::Exhausted) => Tone::Bad,
        Some(QueueReason::Cut | QueueReason::CoverageOwed | QueueReason::Budget) => Tone::Busy,
        Some(
            QueueReason::New | QueueReason::NewHead | QueueReason::Due | QueueReason::PendingPost,
        ) => Tone::Dry,
        _ => Tone::Quiet,
    };
    (said.to_owned(), tone)
}

/// Returns `queued` as a line: its place, its reason and its author, opening its page with
/// `open`.
pub fn line<M>(queued: &Queued, offset: i64, open: Option<M>) -> Line<M> {
    let (what, tone) = reason(queued, offset);
    let mut aside = queued.author.clone().unwrap_or_default();
    if queued.draft {
        aside.push_str(" · draft");
    }
    Line {
        tone: Some(tone),
        aside,
        open,
        ..Line::new(place(queued.repo.as_deref(), queued.number), what)
    }
}

#[cfg(test)]
mod tests {
    use oakdash_core::Timestamp;

    use super::*;

    fn queued(reason: Option<&str>) -> Queued {
        let reason = reason.map_or(serde_json::Value::Null, Into::into);
        serde_json::from_value(serde_json::json!({
            "repo": "acme/widget", "number": 1, "author": "alice", "reason": reason,
            "retry_after": "2026-11-30T14:05:00+00:00"
        }))
        .unwrap()
    }

    #[test]
    fn every_item_not_reviewed_needs_a_review_in_the_queue_s_order() {
        let queue: Vec<Queued> = [
            Some("new"),
            Some("reviewed"),
            Some("backoff"),
            None,
            Some("moon-phase"),
            Some("settling"),
        ]
        .into_iter()
        .map(queued)
        .collect();
        let found: Vec<String> = needing(&queue)
            .into_iter()
            .map(|q| reason(q, 3600).0)
            .collect();
        assert_eq!(found, ["new", "retry 15:05", "other", "other", "settling"]);
    }

    #[test]
    fn a_listing_shows_its_age_only_once_stale() {
        let at = Timestamp::new("2026-11-30T12:00:00+00:00".into());
        let then = at.seconds().unwrap();
        let open = Open { at: Some(at) };
        assert_eq!(listed_ago(Some(&open), then + 240.0), None);
        assert_eq!(
            listed_ago(Some(&open), then + 720.0).as_deref(),
            Some("listed 12 min ago")
        );
        assert_eq!(listed_ago(Some(&Open::default()), then), None);
    }
}

//! The reviews that ended lately, each with how it ended: clean with its ACK or the reasons the
//! ACK waits, the findings it posted, or a failure.

use oakdash_core::reviews::{Review, ReviewStatus};

use crate::style::Tone;

/// How far back the reviews shown reach.
pub const WINDOW_SECS: f64 = 24.0 * 3600.0;

/// Returns the reviews that ended in the last `WINDOW_SECS` before `now`, the latest first.
pub fn recent(reviews: &[Review], now: f64) -> Vec<&Review> {
    let mut found: Vec<(f64, &Review)> = reviews
        .iter()
        .filter_map(|review| {
            let at = review.reviewed_at.as_ref()?.seconds()?;
            (now - at <= WINDOW_SECS).then_some((at, review))
        })
        .collect();
    found.sort_by(|a, b| b.0.total_cmp(&a.0));
    found.into_iter().map(|(_, review)| review).collect()
}

/// Returns how `review` ended as a line says it, with its tone. A clean review names its ACK
/// when one was posted at its head, else the first reason of the party the ACK waits on first.
pub fn outcome(review: &Review, short: impl Fn(&str) -> String) -> (String, Tone) {
    let at_head = |head: Option<&String>| head.is_some() && head == review.head.as_ref();
    match review.status {
        Some(ReviewStatus::Clean) => {
            let acked = review
                .ack
                .as_ref()
                .is_some_and(|ack| ack.posted && at_head(ack.head.as_ref()));
            let waits = review
                .ack_wait
                .as_ref()
                .filter(|wait| at_head(wait.head.as_ref()))
                .and(crate::ack_waits::waiting(review))
                .and_then(|(_, why)| why.first().copied());
            match (acked, waits) {
                (true, _) => ("clean · ACK".to_owned(), Tone::Good),
                (false, Some(reason)) => (format!("clean · {}", short(reason)), Tone::Busy),
                (false, None) => ("clean".to_owned(), Tone::Good),
            }
        }
        Some(ReviewStatus::Published) => match review.posted {
            Some(1) => ("1 finding".to_owned(), Tone::Busy),
            Some(count) => (format!("{count} findings"), Tone::Busy),
            None => ("findings posted".to_owned(), Tone::Busy),
        },
        Some(ReviewStatus::Covered) => ("already said".to_owned(), Tone::Quiet),
        Some(ReviewStatus::Pending) => ("waiting to post".to_owned(), Tone::Busy),
        Some(ReviewStatus::Failed) => ("failed".to_owned(), Tone::Bad),
        Some(ReviewStatus::Outdated) => ("outdated".to_owned(), Tone::Quiet),
        Some(ReviewStatus::Unknown) | None => ("-".to_owned(), Tone::Quiet),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn review(status: &str, extra: &serde_json::Value) -> Review {
        let mut value = serde_json::json!({
            "repo": "acme/widget", "number": 7, "head": "h1", "status": status,
            "reviewed_at": "2026-11-01T10:00:00+00:00",
        });
        value
            .as_object_mut()
            .expect("an object")
            .extend(extra.as_object().expect("an object").clone());
        serde_json::from_value(value).expect("a review")
    }

    fn said(review: &Review) -> String {
        outcome(review, str::to_uppercase).0
    }

    #[test]
    fn a_review_says_how_it_ended() {
        let acked = serde_json::json!({"ack": {"kind": "ACK", "head": "h1", "posted": true}});
        assert_eq!(said(&review("clean", &acked)), "clean · ACK");
        let earlier = serde_json::json!({
            "ack": {"kind": "ACK", "head": "h0", "posted": true},
            "ack_wait": {"head": "h1", "reasons": ["head not quiet yet"]},
        });
        assert_eq!(
            said(&review("clean", &earlier)),
            "clean · HEAD NOT QUIET YET"
        );
        assert_eq!(said(&review("clean", &serde_json::json!({}))), "clean");
        assert_eq!(
            said(&review("published", &serde_json::json!({"posted": 3}))),
            "3 findings"
        );
        assert_eq!(said(&review("failed", &serde_json::json!({}))), "failed");
    }

    #[test]
    fn only_the_last_day_shows_the_latest_first() {
        let old = review(
            "clean",
            &serde_json::json!({"reviewed_at": "2026-10-01T10:00:00+00:00"}),
        );
        let late = review(
            "failed",
            &serde_json::json!({"reviewed_at": "2026-11-01T12:00:00+00:00"}),
        );
        let early = review("clean", &serde_json::json!({}));
        let now = late
            .reviewed_at
            .as_ref()
            .and_then(oakdash_core::Timestamp::seconds)
            .expect("a time")
            + 60.0;
        let all = [old, early, late];
        let found = recent(&all, now);
        assert_eq!(found.len(), 2);
        assert_eq!(found[0].status, Some(ReviewStatus::Failed));
    }
}

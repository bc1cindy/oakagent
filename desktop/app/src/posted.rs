//! oakagent's recent writes to GitHub, read from its `github-write` events: the reviews, replies,
//! comments and pull requests that people see, and every write that failed.

use oakdash_core::events::{Event, EventKind, WriteOutcome};
use oakdash_core::{PrNumber, Timestamp};

/// How far back the writes shown reach.
pub const WINDOW_SECS: f64 = 24.0 * 3600.0;

/// One write as a line shows it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Post<'a> {
    /// The repository, `owner/name`.
    pub repo: &'a str,
    /// The pull request or issue, unknown for a write that names none.
    pub number: Option<PrNumber>,
    /// The kind of write, such as `reply`.
    pub what: &'static str,
    /// Whether GitHub refused it.
    pub failed: bool,
    /// When it was written.
    pub at: &'a Timestamp,
}

/// Returns the writes of the last `WINDOW_SECS` before `now`, the newest first. A reaction, an
/// edit or a thread update is left out unless it failed, since nobody reads those as a post.
pub fn posts<'a>(events: impl Iterator<Item = &'a Event>, now: f64) -> Vec<Post<'a>> {
    let mut found: Vec<Post<'a>> = events
        .filter(|event| event.at.seconds().is_some_and(|at| now - at <= WINDOW_SECS))
        .filter_map(|event| {
            let EventKind::GithubWrite {
                method,
                path,
                outcome,
                ..
            } = &event.kind
            else {
                return None;
            };
            let failed = *outcome == WriteOutcome::Failed;
            let (repo, number, what) = described(method, path)?;
            (failed || what.is_some()).then(|| Post {
                repo,
                number,
                what: what.unwrap_or("write"),
                failed,
                at: &event.at,
            })
        })
        .collect();
    found.reverse();
    found
}

/// Returns the repository, number and kind a write's `path` names; the kind is `None` for a
/// write nobody reads as a post. `None` for a path outside a repository.
fn described<'a>(
    method: &str,
    path: &'a str,
) -> Option<(&'a str, Option<PrNumber>, Option<&'static str>)> {
    let rest = path.strip_prefix("/repos/")?;
    let mut parts = rest.splitn(3, '/');
    let (owner, name) = (parts.next()?, parts.next()?);
    let repo = &rest[..owner.len() + 1 + name.len()];
    let tail = parts.next().unwrap_or("");
    let segments: Vec<&str> = tail.split('/').collect();
    let number = segments.get(1).and_then(|n| n.parse().ok()).map(PrNumber);
    let what = match (method, segments.as_slice()) {
        (_, [.., "reactions"] | [.., "reactions", _]) => None,
        ("POST", ["pulls"]) => Some("PR opened"),
        ("POST", ["pulls", _, "reviews"]) => Some("review"),
        ("POST", ["pulls", _, "comments", _, "replies"]) => Some("reply"),
        ("POST", ["issues", _, "comments"]) => Some("comment"),
        _ => None,
    };
    Some((repo, number, what))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn write(at: &str, method: &str, path: &str, outcome: WriteOutcome) -> Event {
        serde_json::from_value(serde_json::json!({
            "seq": 1, "at": at, "kind": "github-write", "method": method, "path": path,
            "outcome": match outcome { WriteOutcome::Failed => "failed", _ => "sent" },
            "record": "a".repeat(64),
        }))
        .expect("an event")
    }

    #[test]
    fn the_writes_people_read_show_the_newest_first() {
        let events = [
            write(
                "2026-11-01T10:00:00+00:00",
                "POST",
                "/repos/acme/widget/pulls/7/reviews",
                WriteOutcome::Sent,
            ),
            write(
                "2026-11-01T11:00:00+00:00",
                "POST",
                "/repos/acme/widget/issues/7/comments/9/reactions",
                WriteOutcome::Sent,
            ),
            write(
                "2026-11-01T12:00:00+00:00",
                "POST",
                "/repos/acme/widget/pulls/8/comments/5/replies",
                WriteOutcome::Sent,
            ),
            write(
                "2026-11-01T13:00:00+00:00",
                "PATCH",
                "/repos/acme/widget/issues/comments/5",
                WriteOutcome::Failed,
            ),
            write(
                "2026-11-01T14:00:00+00:00",
                "POST",
                "/repos/acme/widget/pulls",
                WriteOutcome::Sent,
            ),
        ];
        let now = events[4].at.seconds().expect("a time") + 60.0;
        let found = posts(events.iter(), now);
        let said: Vec<_> = found.iter().map(|p| (p.what, p.number, p.failed)).collect();
        assert_eq!(
            said,
            [
                ("PR opened", None, false),
                ("write", None, true),
                ("reply", Some(PrNumber(8)), false),
                ("review", Some(PrNumber(7)), false),
            ]
        );
        assert!(found.iter().all(|p| p.repo == "acme/widget"));
        assert!(posts(events.iter(), now + WINDOW_SECS).len() < found.len());
    }
}

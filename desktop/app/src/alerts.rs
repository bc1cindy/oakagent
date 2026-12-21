//! The header's alerts: a short word for each problem present, with its detail for a tooltip, and
//! nothing at all while every reading holds and the home is well.

use oakdash_core::audit::AuditState;
use oakdash_core::{Error, EventKind, Logs, Timestamp};

use crate::format::{kept, now, stale};
use crate::model::Dashboard;
use crate::style::Tone;

/// One problem: a word or two in `tone`, and the detail behind it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Alert {
    /// The header's text for it.
    pub said: String,
    /// Its tone: bad for a problem that stops work or breaks trust, busy for one worth a look.
    pub tone: Tone,
    /// The detail a tooltip shows.
    pub detail: String,
}

impl Alert {
    fn new(said: impl Into<String>, tone: Tone, detail: impl Into<String>) -> Self {
        Self {
            said: said.into(),
            tone,
            detail: detail.into(),
        }
    }
}

/// Returns whether `error` says the audit log is broken, not that it could not be read.
pub const fn broken(error: &Error) -> bool {
    matches!(
        error,
        Error::ChainBroken { .. } | Error::ChainRewritten { .. } | Error::LinkUnchecked { .. }
    )
}

/// Returns the alerts for `dashboard`, the gravest kinds first. `mentions` never alerts: an
/// oakagent older than the command fails it on every reading.
pub fn alerts(dashboard: &Dashboard) -> Vec<Alert> {
    let mut found = Vec::new();
    found.extend(audit(dashboard));
    if let Some(waiting @ 1..) = dashboard.audit.latest().and_then(|chain| chain.pending) {
        found.push(Alert::new(
            "audit behind",
            Tone::Busy,
            format!("{waiting} GitHub writes wait to be added to the log"),
        ));
    }
    if let Some(why) = &dashboard.pin_unread {
        found.push(Alert::new(
            "audit pin unread",
            Tone::Bad,
            format!("the checks since this launch trust their first reading of the log: {why}"),
        ));
    }
    if let Some(why) = &dashboard.pin_unkept {
        found.push(Alert::new(
            "audit pin not kept",
            Tone::Busy,
            format!("the next launch would trust its first reading of the log: {why}"),
        ));
    }
    if let Some(status) = dashboard.status.latest()
        && status.free_gb < status.min_free_gb
    {
        found.push(Alert::new(
            format!("disk {:.0} GB", status.free_gb),
            Tone::Bad,
            format!("ticks stop below {:.0} GB", status.min_free_gb),
        ));
    }
    found.extend(failed(dashboard));
    let signals = dashboard.feed.open_tick().unwrap_or_default();
    if let Some(detail) = signals.iter().rev().find_map(|event| match &event.kind {
        EventKind::BudgetHit { stage, repo, .. } => {
            Some(stage.clone().or_else(|| repo.clone()).unwrap_or_default())
        }
        _ => None,
    }) {
        found.push(Alert::new("budget reached", Tone::Busy, detail));
    }
    if let Some(width) = signals.iter().rev().find_map(|event| match event.kind {
        EventKind::MemoryShed { width, .. } => Some(width),
        _ => None,
    }) {
        let detail = width.map_or_else(String::new, |w| format!("{w} at a time"));
        found.push(Alert::new("memory shed", Tone::Busy, detail));
    }
    if let Some(logs) = dashboard.logs.latest() {
        let errors = log_errors(logs, now());
        if let Some(last) = errors.last() {
            found.push(Alert::new(
                format!("{} log errors", errors.len()),
                Tone::Busy,
                *last,
            ));
        }
    }
    found
}

/// Returns the audit check's alert: a break, which stays until a check finds the log whole, or
/// what oakagent could not verify, a line cut short or the part moved aside.
fn audit(dashboard: &Dashboard) -> Option<Alert> {
    if let Some(error) = dashboard.audit.error().filter(|error| broken(error)) {
        let detail = match &dashboard.audit_unread {
            Some(unread) => format!("{error}; last check failed: {unread}"),
            None => error.to_string(),
        };
        return Some(Alert::new("audit broken", Tone::Bad, detail));
    }
    let chain = dashboard.audit.latest()?;
    if chain.reported != Some(AuditState::Unverified) {
        return None;
    }
    let detail = if !chain.torn.is_empty() {
        let lines: Vec<String> = chain.torn.iter().map(usize::to_string).collect();
        format!(
            "line {} was cut short, as by a crash, and nothing can check the record it held",
            lines.join(", ")
        )
    } else if let Some(unreadable @ 1..) = chain.unreadable {
        format!(
            "{unreadable} of the writes that wait for the log were cut short, as by a full disk"
        )
    } else {
        "the part moved aside is gone or holds a line cut short, so it was not all checked".into()
    };
    Some(Alert::new("audit unverified", Tone::Busy, detail))
}

/// Returns one alert naming every reading that failed, with each error as its detail.
fn failed(dashboard: &Dashboard) -> Option<Alert> {
    let feed = dashboard.feed.error.as_ref().map(|error| {
        let held = dashboard.feed.events().next().is_some();
        kept(error, held)
    });
    let unread = dashboard
        .audit
        .error()
        .filter(|error| !broken(error))
        .map(|error| kept(error, dashboard.audit.latest().is_some()));
    let errors: Vec<(&str, String)> = [
        ("status", stale(&dashboard.status)),
        ("reviews", stale(&dashboard.reviews)),
        ("fixes", stale(&dashboard.fixes)),
        ("events", feed),
        ("logs", stale(&dashboard.logs)),
        ("audit", unread),
    ]
    .into_iter()
    .filter_map(|(named, said)| Some((named, said?)))
    .collect();
    if errors.is_empty() {
        return None;
    }
    let names: Vec<&str> = errors.iter().map(|(named, _)| *named).collect();
    let detail: Vec<String> = errors
        .iter()
        .map(|(named, said)| format!("{named}: {said}"))
        .collect();
    Some(Alert::new(
        format!("{} failed", names.join(", ")),
        Tone::Bad,
        detail.join("\n"),
    ))
}

/// How long a logged error stays an alert.
const LOG_ERROR_SECS: f64 = 86_400.0;

/// Returns the log lines that read as errors and were logged less than a day before `now`, oldest
/// first. oakagent starts each of its lines with the time; a line without one, such as a tool's
/// own error, is as old as the dated line before it, and counts when no line before it is dated.
fn log_errors(logs: &Logs, now: f64) -> Vec<&str> {
    let mut found = Vec::new();
    for file in &logs.files {
        let mut at = None;
        for line in &file.lines {
            if let Some(time) = line
                .split_once(' ')
                .and_then(|(first, _)| Timestamp::new(first.into()).seconds())
            {
                at = Some(time);
            }
            let lower = line.to_lowercase();
            let error = ["error", "traceback", "exception"]
                .iter()
                .any(|word| lower.contains(word));
            if error && at.is_none_or(|time| now - time < LOG_ERROR_SECS) {
                found.push(line.as_str());
            }
        }
    }
    found
}

#[cfg(test)]
mod tests {
    use oakdash_core::chain::verify;
    use oakdash_core::{Chain, ChainHash, Pinning, Update};

    use super::*;

    fn said(dashboard: &Dashboard) -> Vec<String> {
        alerts(dashboard)
            .into_iter()
            .map(|alert| alert.said)
            .collect()
    }

    fn logs(lines: &[&str]) -> Logs {
        serde_json::from_value(serde_json::json!({
            "schema_version": 1,
            "files": [{"name": "fix.log", "lines": lines}],
        }))
        .unwrap()
    }

    #[test]
    fn an_error_logged_over_a_day_ago_is_left_out() {
        let at = |text: &str| Timestamp::new(text.into()).seconds().unwrap();
        let now = at("2026-12-21T12:00:00Z");
        let found = logs(&[
            "2026-12-19T10:00:00Z [oakagent] error: run deadline exceeded",
            "error: failed to push some refs",
            "2026-12-21T11:00:00Z [oakagent] fix held",
            "error: failed to push some refs",
            "2026-12-21T11:30:00Z [oakagent] error: no token",
        ]);
        assert_eq!(
            log_errors(&found, now),
            [
                "error: failed to push some refs",
                "2026-12-21T11:30:00Z [oakagent] error: no token"
            ]
        );
    }

    #[test]
    fn an_error_before_any_dated_line_counts() {
        let found = logs(&["error: no token"]);
        assert_eq!(log_errors(&found, 0.0), ["error: no token"]);
    }

    #[test]
    fn a_home_in_order_has_no_alert() {
        let mut dashboard = Dashboard::default();
        dashboard.apply(Update::Status(Ok(Box::new(
            serde_json::from_str(
                r#"{"schema_version": 1, "healthy": true, "free_gb": 90, "min_free_gb": 10,
                    "stale_after_secs": 600}"#,
            )
            .unwrap(),
        ))));
        dashboard.apply(Update::Mentions(Err(Error::Unreachable(
            "exit 2: invalid choice: 'mentions'".into(),
        ))));
        assert_eq!(said(&dashboard), Vec::<String>::new());
    }

    #[test]
    fn each_problem_is_one_short_alert() {
        let mut dashboard = Dashboard::default();
        dashboard.apply(Update::Status(Ok(Box::new(
            serde_json::from_str(
                r#"{"schema_version": 1, "healthy": false, "free_gb": 4, "min_free_gb": 10,
                    "stale_after_secs": 600}"#,
            )
            .unwrap(),
        ))));
        dashboard.apply(Update::Events(Ok(serde_json::from_str(
            r#"{"schema_version": 1, "next": 3, "events": [
                {"seq": 1, "at": "2026-11-30T10:00:00+00:00", "kind": "tick-started"},
                {"seq": 2, "at": "2026-11-30T10:01:00+00:00", "kind": "budget-hit",
                 "stage": "review-curate"},
                {"seq": 3, "at": "2026-11-30T10:02:00+00:00", "kind": "memory-shed",
                 "free_pct": 4.0, "width": 1}]}"#,
        )
        .unwrap())));
        dashboard.apply(Update::Reviews(Err(Error::Unreachable("down".into()))));
        dashboard.apply(Update::Fixes(Err(Error::Malformed("not json".into()))));
        dashboard.apply(Update::Audit(Err(Error::ChainBroken { line: 3 })));
        dashboard.apply(Update::Logs(Ok(serde_json::from_str(
            r#"{"schema_version": 1, "files": [{"name": "tick.log", "lines":
                ["ok", "ERROR: no token", "Traceback (most recent call last):"]}]}"#,
        )
        .unwrap())));
        assert_eq!(
            said(&dashboard),
            [
                "audit broken",
                "disk 4 GB",
                "reviews, fixes failed",
                "budget reached",
                "memory shed",
                "2 log errors"
            ]
        );
        let failed = &alerts(&dashboard)[2];
        assert!(
            failed
                .detail
                .starts_with("reviews: oakagent could not be reached: down")
        );
    }

    #[test]
    fn an_unverified_chain_is_amber_and_an_unread_check_a_failed_reading() {
        let mut dashboard = Dashboard::default();
        let chain = Chain {
            reported: Some(AuditState::Unverified),
            ..Chain::new(4, ChainHash::genesis())
        };
        dashboard.apply(Update::Audit(Ok(chain)));
        let found = alerts(&dashboard);
        assert_eq!(
            (found[0].said.as_str(), found[0].tone),
            ("audit unverified", Tone::Busy)
        );
        dashboard.apply(Update::Audit(Err(Error::Unreachable("down".into()))));
        assert_eq!(said(&dashboard), ["audit unverified", "audit failed"]);
    }

    #[test]
    fn a_torn_log_is_explained_as_torn() {
        let log = include_str!("../../core/tests/fixtures/synthetic/audit_torn.jsonl");
        let mut dashboard = Dashboard::default();
        let chain = Chain {
            reported: Some(AuditState::Unverified),
            ..verify(log, None).unwrap()
        };
        dashboard.apply(Update::Audit(Ok(chain)));
        let found = &alerts(&dashboard)[0];
        assert_eq!(found.said, "audit unverified");
        assert!(
            found.detail.starts_with("line 3 was cut short"),
            "{found:?}"
        );
    }

    #[test]
    fn an_unreadable_pending_write_is_explained_as_cut_short() {
        let mut dashboard = Dashboard::default();
        let chain = Chain {
            reported: Some(AuditState::Unverified),
            pending: Some(2),
            unreadable: Some(1),
            ..Chain::new(4, ChainHash::genesis())
        };
        dashboard.apply(Update::Audit(Ok(chain)));
        assert_eq!(said(&dashboard), ["audit unverified", "audit behind"]);
        assert!(alerts(&dashboard)[0].detail.starts_with("1 of the writes"));
    }

    #[test]
    fn writes_the_log_could_not_take_are_said() {
        let mut dashboard = Dashboard::default();
        let chain = |pending| Chain {
            pending: Some(pending),
            ..Chain::new(4, ChainHash::genesis())
        };
        dashboard.apply(Update::Audit(Ok(chain(0))));
        assert_eq!(said(&dashboard), Vec::<String>::new());
        dashboard.apply(Update::Audit(Ok(chain(2))));
        assert_eq!(said(&dashboard), ["audit behind"]);
        assert!(alerts(&dashboard)[0].detail.starts_with("2 GitHub writes"));
    }

    #[test]
    fn a_pin_not_read_stays_said_and_a_pin_not_kept_until_one_is() {
        let mut dashboard = Dashboard::default();
        dashboard.apply(Update::Pin(Pinning::Unread("not a pin".into())));
        dashboard.apply(Update::Pin(Pinning::Unkept("read-only".into())));
        assert_eq!(said(&dashboard), ["audit pin unread", "audit pin not kept"]);
        dashboard.apply(Update::Pin(Pinning::Kept));
        assert_eq!(said(&dashboard), ["audit pin unread"]);
    }

    #[test]
    fn only_a_broken_chain_reads_as_broken() {
        assert!(broken(&Error::ChainBroken { line: 3 }));
        assert!(broken(&Error::LinkUnchecked { records: 6 }));
        assert!(!broken(&Error::Unreachable("timed out after 60 s".into())));
    }
}

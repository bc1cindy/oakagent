//! The tick's line: how long the tick has run and the reviews it took, or when the last one ended.

use iced::Element;
use iced::widget::text;
use oakdash_core::EventKind;
use oakdash_core::status::{LastTick, TickLock};

use crate::clock;
use crate::format::{now, span};
use crate::model::Dashboard;
use crate::style::{self, Role};

/// Returns the tick's line, once the status is read.
pub fn line<'a, M: 'a>(dashboard: &'a Dashboard) -> Option<Element<'a, M>> {
    let status = dashboard.status.latest()?;
    let taken = dashboard.feed.open_tick().map(|events| {
        events
            .iter()
            .filter(|event| matches!(event.kind, EventKind::ReviewStarted { .. }))
            .count()
    });
    let (said, busy) = said(
        &status.lock,
        status.last_tick.as_ref(),
        (taken, dashboard.review_cap()),
        now(),
        clock::offset(),
    );
    let role = if busy { Role::Text } else { Role::Faint };
    Some(text(said).size(13).color(style::role(role)).into())
}

/// Returns the tick's line as of `now`, its times shown `offset` seconds from UTC, and whether a
/// tick runs: how long it has run with the reviews it took of `taken.1`, its `tick.max_prs`; or
/// idle, with when the last tick ended.
pub fn said(
    lock: &TickLock,
    last: Option<&LastTick>,
    taken: (Option<usize>, Option<u64>),
    now: f64,
    offset: i64,
) -> (String, bool) {
    let said = match lock {
        TickLock::Held { since, .. } => {
            let ran = since
                .as_ref()
                .and_then(oakdash_core::Timestamp::seconds)
                .map_or_else(String::new, |at| format!(" {}", span(now - at)));
            let reviews = match taken {
                (Some(taken), Some(cap)) => format!(" · {taken}/{cap} reviews"),
                (Some(taken), None) => format!(" · {taken} reviews"),
                (None, _) => String::new(),
            };
            format!("tick{ran}{reviews}")
        }
        TickLock::Free => {
            return (
                last.map_or_else(
                    || "idle".into(),
                    |last| {
                        format!(
                            "idle · last tick {}",
                            clock::hour_minute(&last.ended_at, offset)
                        )
                    },
                ),
                false,
            );
        }
    };
    (said, true)
}

#[cfg(test)]
mod tests {
    use oakdash_core::Timestamp;

    use super::*;

    #[test]
    fn a_running_tick_says_how_long_and_how_many_reviews() {
        let at = Timestamp::new("2026-11-30T13:00:00+00:00".into());
        let start = at.seconds().unwrap();
        let held = TickLock::Held {
            since: Some(at),
            heartbeat: None,
        };
        let tick = |taken| said(&held, None, taken, start + 9600.0, 0).0;
        assert_eq!(tick((Some(9), Some(15))), "tick 2h40 · 9/15 reviews");
        assert_eq!(tick((Some(2), None)), "tick 2h40 · 2 reviews");
        assert_eq!(tick((None, Some(15))), "tick 2h40");
    }

    #[test]
    fn an_idle_home_is_one_faint_line_with_its_last_tick() {
        let last: LastTick = serde_json::from_value(serde_json::json!({
            "started_at": "2026-11-30T17:04:38+00:00",
            "ended_at": "2026-11-30T18:08:55+00:00",
            "outcome": "ok"
        }))
        .unwrap();
        assert_eq!(
            said(&TickLock::Free, Some(&last), (None, None), 0.0, -3 * 3600),
            ("idle · last tick 15:08".into(), false)
        );
        assert_eq!(
            said(&TickLock::Free, None, (None, None), 0.0, 0),
            ("idle".into(), false)
        );
    }
}

//! The header: one line with the home's health, the reading's age and an alert for each problem
//! present.

use std::time::Duration;

use iced::widget::{Row, column, container, text, tooltip};
use iced::{Alignment, Element, Fill};
use oakdash_core::status::Health;

use crate::alerts::alerts;
use crate::format::minutes;
use crate::model::Dashboard;
use crate::style::{self, Role, Tone};
use crate::widgets::badge;

/// Returns the header line: a dot in the home's health with its problems under the pointer, the
/// reading's age, and the alerts.
pub fn header<'a, M: 'a>(dashboard: &'a Dashboard) -> Element<'a, M> {
    let mut line = Row::new().spacing(14).align_y(Alignment::Center);
    line = line.push(crate::brand::brand());
    match dashboard.status.latest() {
        None => line = line.push(said("reading…", Role::Faint)),
        Some(status) => {
            let (tone, problems) = match &status.health {
                Health::Healthy => (Tone::Good, Vec::new()),
                Health::Unhealthy(problems) => (Tone::Bad, problems.clone()),
            };
            let dot = text("●").size(12).color(style::color(tone));
            line = line.push(tipped(dot, problems.join("\n")));
        }
    }
    if let Some(at) = dashboard.read_at {
        let (ago, stale) = read_ago(at.elapsed(), crate::tasks::READ_EVERY);
        line = line.push(if stale {
            text(ago).size(13).color(style::color(Tone::Busy))
        } else {
            said(ago, Role::Faint)
        });
    }
    line = line.push(iced::widget::space::horizontal());
    for alert in alerts(dashboard) {
        line = line.push(tipped(badge(alert.said, alert.tone), alert.detail));
    }
    let top = container(line.wrap())
        .width(Fill)
        .padding([10.0, style::PADDING])
        .style(style::frame);
    let rule = container(text(""))
        .width(Fill)
        .height(1)
        .style(style::underline);
    column![top, rule].into()
}

/// Returns `said` as header text in `role`'s color.
fn said<'a>(said: impl text::IntoFragment<'a>, role: Role) -> iced::widget::Text<'a> {
    text(said).size(13).color(style::role(role))
}

/// Returns `content` with `detail` under the pointer, or alone when there is no detail.
fn tipped<'a, M: 'a>(content: impl Into<Element<'a, M>>, detail: String) -> Element<'a, M> {
    if detail.is_empty() {
        return content.into();
    }
    let tip = container(text(detail).size(12))
        .padding([4, 8])
        .max_width(480)
        .style(style::tip);
    tooltip(content, tip, tooltip::Position::Bottom).into()
}

/// Returns how long ago the last good reading was taken, and whether it is older than three of
/// the poller's rounds, `every` apart.
fn read_ago(age: Duration, every: Duration) -> (String, bool) {
    (
        format!("{} ago", minutes(age.as_secs_f64())),
        age > every * 3,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_reading_turns_stale_after_three_rounds() {
        let every = Duration::from_secs(5);
        let ago = |secs| read_ago(Duration::from_secs(secs), every);
        assert_eq!(ago(4), ("4 s ago".into(), false));
        assert_eq!(ago(16), ("16 s ago".into(), true));
        assert_eq!(ago(300).0, "5 min ago");
    }
}

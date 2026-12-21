//! The findings the review chain dropped, judged again by a blind judge: one line per step that
//! dropped them, then the control of posted findings whose authors acted on the comment.

use iced::Element;
use iced::widget::{Column, row, text};
use oakdash_core::Rejudged;

use crate::rates;
use crate::rows;
use crate::style::{self, Role};
use crate::widgets::empty;

/// One step's line.
#[derive(Debug, Clone, PartialEq)]
pub struct Line {
    /// The step, or `control`.
    pub step: String,
    /// How many were drawn.
    pub sampled: usize,
    /// How many the judge has read.
    pub judged: usize,
    /// How many of those it found real.
    pub confirmed: usize,
    /// How many of those it could not decide.
    pub open: usize,
    /// The interval of the share found real, over pull requests, as oakagent computed it.
    pub interval: Option<[f64; 2]>,
}

/// What a folder of `oakagent rejudge` holds.
#[derive(Debug, Clone, PartialEq)]
pub struct Table {
    /// Whether a sample was drawn in it.
    pub drawn: bool,
    /// The level of the lines' intervals, such as 0.9.
    pub level: Option<f64>,
    /// One line per step, in the sample's order.
    pub lines: Vec<Line>,
}

/// Returns `rejudged` as a table.
pub fn of_rejudged(rejudged: &Rejudged) -> Table {
    let count = |n: u32| usize::try_from(n).unwrap_or(usize::MAX);
    let lines = rejudged
        .steps
        .iter()
        .map(|step| Line {
            step: step.step.clone(),
            sampled: count(step.sampled),
            judged: count(step.judged),
            confirmed: count(step.confirmed),
            open: count(step.open),
            interval: step.interval,
        })
        .collect();
    Table {
        drawn: rejudged.since.is_some(),
        level: rejudged.level,
        lines,
    }
}

/// Returns why `table` has no line to show; `None` when it has one.
pub fn missing(table: &Table) -> Option<&'static str> {
    match table {
        Table { drawn: false, .. } => {
            Some("no sample yet: `oakagent rejudge DIR` draws one, and --judge has it judged")
        }
        Table { lines, .. } if lines.is_empty() => Some("the sample drawn holds no finding"),
        Table { .. } => None,
    }
}

/// Returns the share of `line`'s findings judged that the judge found real, with its interval, or
/// with its counts when oakagent gives none.
pub fn confirmed(line: &Line) -> String {
    match (line.interval, rates::share(line.confirmed, line.judged)) {
        (Some([low, high]), Some(share)) => {
            format!("{share:.0}% ({:.0}–{:.0})", low * 100.0, high * 100.0)
        }
        _ => rates::said(line.confirmed, line.judged),
    }
}

/// Returns the heading of the shares, with the level of their intervals.
pub fn heading(table: &Table) -> String {
    match table.level {
        Some(level) => format!("judged real ({:.0}% range)", level * 100.0),
        None => "judged real".to_owned(),
    }
}

/// The width of the step's column.
const NAME: f32 = 120.0;
/// The width of each column of counts.
const COUNT: f32 = 70.0;
/// The width of the column of shares.
const SHARE: f32 = 180.0;

/// Returns `table` drawn, or why it is empty: each step in its stage's color, the findings drawn,
/// judged and left open, and the share the judge found real with oakagent's interval.
pub fn view<'a, M: 'a>(table: &'a Table) -> Element<'a, M> {
    if let Some(why) = missing(table) {
        return empty(why);
    }
    let cell = rows::number;
    let (faint, dim) = (style::role(Role::Faint), style::role(Role::Dim));
    let mut shown = Column::new().spacing(3).push(
        row![
            text("dropped by").size(11).color(faint).width(NAME),
            cell("drawn".to_owned(), COUNT, faint),
            cell("judged".to_owned(), COUNT, faint),
            cell("open".to_owned(), COUNT, faint),
            cell(heading(table), SHARE, faint),
        ]
        .spacing(style::SPACING),
    );
    for line in &table.lines {
        shown = shown.push(
            row![
                text(line.step.as_str())
                    .size(12)
                    .font(style::MONO)
                    .color(style::step(&line.step))
                    .width(NAME),
                cell(line.sampled.to_string(), COUNT, dim),
                cell(line.judged.to_string(), COUNT, dim),
                cell(line.open.to_string(), COUNT, dim),
                cell(
                    confirmed(line),
                    SHARE,
                    style::role(rates::ink(line.judged, Role::Text))
                ),
            ]
            .spacing(style::SPACING),
        );
    }
    shown.into()
}

#[cfg(test)]
mod tests {
    use super::*;
    use oakdash_core::rejudged::Judged;

    #[test]
    fn a_step_s_findings_judged_real_are_counted_among_those_judged_not_drawn() {
        let rejudged = Rejudged {
            schema_version: 1,
            steps: vec![Judged {
                step: "curator".to_owned(),
                sampled: 15,
                judged: 7,
                confirmed: 3,
                open: 1,
                interval: Some([0.031, 0.902]),
            }],
            level: Some(0.9),
            ..Rejudged::default()
        };

        let table = of_rejudged(&rejudged);
        let lines = &table.lines;

        assert_eq!((lines[0].sampled, lines[0].judged), (15, 7));
        assert_eq!(confirmed(&lines[0]), "43% (3–90)");
        assert_eq!(heading(&table), "judged real (90% range)");
        let unsure = Line {
            interval: None,
            ..lines[0].clone()
        };
        assert_eq!(confirmed(&unsure), "43% (3/7)");
    }

    #[test]
    fn a_folder_without_a_sample_reads_apart_from_an_empty_sample() {
        let read = |text| missing(&of_rejudged(&oakdash_core::parse(text).unwrap()));
        let none = read(r#"{"schema_version": 1, "since": null, "steps": []}"#);
        assert!(none.is_some_and(|said| said.starts_with("no sample yet")));
        let since = r#"{"schema_version": 1, "since": "2026-11-20T00:00:00Z", "steps": []}"#;
        assert_eq!(read(since), Some("the sample drawn holds no finding"));
        let step = r#"{"schema_version": 1, "since": "2026-11-20T00:00:00Z",
            "steps": [{"step": "curator"}]}"#;
        assert_eq!(read(step), None);
    }
}

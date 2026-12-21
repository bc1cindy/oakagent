//! The page of how the agent's work ran over the last days: each stage's attempts split by how
//! they ended, with the times of those that worked, and each hour's load on the slots.

use std::time::Instant;

use iced::widget::canvas::{self, Frame, Geometry};
use iced::widget::{Column, Row, Space, container, row, text, tooltip};
use iced::{
    Alignment, Color, Element, Length, Point, Rectangle, Renderer, Size, Theme, alignment, mouse,
};
use oakdash_core::operation::{Hour, Spread, Stage};
use oakdash_core::{Error, Operation};

use crate::draw::{self, STRIP, Strip};
use crate::model::{Dashboard, Reading};
use crate::rows;
use crate::style::{self, Role, Tone};
use crate::summed::SPANS;
use crate::view::Sends;
use crate::weeks;
use crate::widgets::{bad, choice, empty};

/// The ways an attempt ends, in the order a stage's strip shows them.
pub const ENDS: [&str; 3] = ["ok", "failed", "cut"];

/// One stage's line.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Line {
    /// The stage's name.
    pub stage: String,
    /// How many attempts ended.
    pub attempts: usize,
    /// How many ended each way, in [`ENDS`], then any other.
    pub parts: Vec<(String, usize)>,
    /// The times of the attempts that ended `ok`.
    pub ok: Option<Spread>,
    /// The waits for a slot.
    pub queued: Option<Spread>,
    /// The tokens its attempts billed.
    pub billed: u64,
    /// The tokens each attempt billed.
    pub tokens: Option<Spread>,
}

/// Returns each stage's line, in the order given.
pub fn of_stages(stages: &[Stage]) -> Vec<Line> {
    let count = |n: u32| usize::try_from(n).unwrap_or(usize::MAX);
    stages
        .iter()
        .map(|stage| Line {
            stage: stage.stage.clone(),
            attempts: count(stage.attempts),
            parts: draw::ordered(&stage.outcomes, &ENDS),
            ok: stage.ok_secs,
            queued: stage.queued_secs,
            billed: stage.billed,
            tokens: stage.tokens,
        })
        .collect()
}

/// One hour's bar.
#[derive(Debug, Clone, PartialEq)]
pub struct Bar {
    /// The hours from the window's start.
    pub at: usize,
    /// The hour as `YYYY-MM-DD HH:00`, in UTC.
    pub label: String,
    /// How many stages ran on average in it: its stage seconds over an hour's.
    pub running: f32,
    /// The most stages that ran at once in it.
    pub most: u32,
    /// The waits for a slot that began in it.
    pub waiting: u32,
}

/// The hours of the window.
#[derive(Debug, Clone, PartialEq)]
pub struct Load {
    /// How many clock hours the window touches: a window that starts inside an hour ends in one
    /// more.
    pub hours: usize,
    /// The hours with stage time or a wait, the earliest first.
    pub bars: Vec<Bar>,
    /// The most stages that ran at once in any hour, the top of the scale.
    pub top: u32,
}

/// Returns the hours since 1970-01-01 to the hour `text` starts with, as `YYYY-MM-DDTHH`.
fn hour(text: &str) -> Option<i64> {
    let of_day: i64 = text.get(11..13)?.parse().ok()?;
    Some(weeks::day(text)? * 24 + of_day)
}

/// Returns the hours of `operation`'s window, leaving out any it cannot place.
#[expect(
    clippy::cast_precision_loss,
    reason = "an hour's stage seconds are far below where an f32 loses whole seconds"
)]
pub fn of_hours(operation: &Operation) -> Load {
    let hours = usize::try_from(operation.window_days)
        .unwrap_or(0)
        .saturating_mul(24)
        .saturating_add(1);
    let Some(start) = hour(&operation.since) else {
        return Load {
            hours,
            bars: Vec::new(),
            top: 0,
        };
    };
    let bars: Vec<Bar> = operation
        .hours
        .iter()
        .filter_map(|found: &Hour| {
            let at = usize::try_from(hour(&found.hour)? - start).ok()?;
            Some(Bar {
                at,
                label: format!("{} {}:00", found.hour.get(..10)?, found.hour.get(11..13)?),
                running: found.busy_secs as f32 / 3600.0,
                most: found.most,
                waiting: found.waiting,
            })
        })
        .collect();
    let top = bars.iter().map(|bar| bar.most).max().unwrap_or(0);
    Load { hours, bars, top }
}

/// The height of the load's drawing.
pub const LOAD: f32 = 120.0;

/// One hour drawn.
#[derive(Debug, Clone, PartialEq)]
pub struct Placed {
    /// The hour's whole column, where pointing spells it out.
    pub column: Rectangle,
    /// Its bar, as tall as the stages that ran on average.
    pub fill: Rectangle,
    /// The height of the mark of the most stages that ran at once.
    pub most: f32,
    /// Whether a stage waited for a slot in it.
    pub waiting: bool,
}

/// Returns `load` drawn `width` wide, its hours side by side, on a scale whose top is the most
/// stages that ran at once in any hour.
#[expect(
    clippy::cast_precision_loss,
    reason = "hours and stages are far below where an f32 loses whole numbers"
)]
pub fn placed(load: &Load, width: f32) -> Vec<Placed> {
    let wide = width / load.hours.max(1) as f32;
    let tall = |n: f32| n / load.top.max(1) as f32 * LOAD;
    load.bars
        .iter()
        .map(|bar| {
            let x = wide * bar.at as f32;
            let fill = tall(bar.running).min(LOAD);
            Placed {
                column: Rectangle::new(Point::new(x, 0.0), Size::new(wide, LOAD)),
                fill: Rectangle::new(Point::new(x, LOAD - fill), Size::new(wide, fill)),
                most: LOAD - tall(bar.most as f32),
                waiting: bar.waiting > 0,
            }
        })
        .collect()
}

/// Returns the color of the way an attempt ended: worked, failed, or stopped by the agent.
pub fn end_color(end: &str) -> Color {
    match end {
        "ok" => style::color(Tone::Good),
        "failed" => style::color(Tone::Bad),
        "cut" => style::color(Tone::Quiet),
        _ => style::role(Role::Faint),
    }
}

/// One reading of `operation`.
#[derive(Debug, Clone)]
pub struct Worked {
    /// When the window began.
    pub since: String,
    /// The oldest event the feed keeps.
    pub oldest: Option<String>,
    /// Each stage's line.
    pub lines: Vec<Line>,
    /// The hours' load.
    pub load: Load,
}

/// The page's state.
#[derive(Debug)]
pub struct Work {
    /// The span, in days.
    pub days: u32,
    /// The reading of `days`.
    pub found: Reading<Worked>,
    /// When it was last read without failing.
    pub read_at: Option<Instant>,
}

impl Work {
    /// Returns the page of `days` with nothing read yet.
    pub fn new(days: u32) -> Self {
        Self {
            days,
            found: Reading::default(),
            read_at: None,
        }
    }

    /// Takes the reading of `days`, unless the page moved on to another span meanwhile.
    pub fn take(&mut self, days: u32, found: Result<Operation, Error>) {
        if days != self.days {
            return;
        }
        if found.is_ok() {
            self.read_at = Some(Instant::now());
        }
        self.found.take(found.map(|operation| Worked {
            since: operation.since.clone(),
            oldest: operation.oldest.clone(),
            lines: of_stages(&operation.stages),
            load: of_hours(&operation),
        }));
    }
}

/// Returns the page: the spans to pick from, each stage's attempts and the hours' load.
pub fn page<'a, M: Clone + 'a>(dashboard: &'a Dashboard, sends: Sends<M>) -> Element<'a, M> {
    let Some(work) = &dashboard.work else {
        return empty("nothing read");
    };
    let title = text("OPERATION").size(20).font(style::BOLD);
    let mut spans = Row::new().spacing(4);
    for days in SPANS {
        let on = days == work.days;
        spans = spans.push(choice(format!("{days}d"), on, (sends.operate)(days)));
    }
    let mut shown = Column::new()
        .spacing(style::SPACING * 2.0)
        .push(title)
        .push(spans);
    if let Some(error) = work.found.error() {
        shown = shown.push(bad(error.to_string()));
    }
    let dim = |said: String| text(said).size(13).color(style::role(Role::Dim));
    let Some(read) = work.found.latest() else {
        return shown.push(empty("reading…")).into();
    };
    if let Some(oldest) = read
        .oldest
        .as_deref()
        .filter(|oldest| *oldest > read.since.as_str())
    {
        let day = oldest.get(..10).unwrap_or(oldest);
        shown = shown.push(dim(format!("the events reach back only to {day}")));
    }
    shown
        .push(text("EACH STAGE").size(13).font(style::BOLD))
        .push(dim(
            "attempts split by how they ended: ok, failed, or cut when the agent stopped the \
             stage; the times are those of the attempts that ended ok"
                .to_owned(),
        ))
        .push(stages(&read.lines))
        .push(text("EVERY HOUR").size(13).font(style::BOLD))
        .push(dim(format!(
            "stages running on average in each hour (bar) and the most at once (mark, up to {}); \
             an orange dot is an hour a stage waited for a slot; point at an hour for its counts",
            read.load.top
        )))
        .push(load(&read.load))
        .into()
}

/// The width of the column of stage names.
const NAMES: f32 = 220.0;
/// The width of each column of numbers.
const NUMBERS: f32 = 100.0;

/// Returns the stages' lines: name, attempts, the strip of how they ended, and their times.
fn stages<'a, M: 'a>(lines: &'a [Line]) -> Element<'a, M> {
    let cell = |said: String| rows::number(said, NUMBERS, style::role(Role::Dim));
    let mut shown = Column::new().spacing(3).push(
        row![
            text("stage")
                .size(11)
                .color(style::role(Role::Faint))
                .width(NAMES),
            cell("attempts".to_owned()),
            Space::new().width(Length::Fill),
            cell("ok median".to_owned()),
            cell("ok p90".to_owned()),
            cell("queue median".to_owned()),
            cell("tokens".to_owned()),
            cell("each median".to_owned()),
        ]
        .spacing(style::SPACING),
    );
    for line in lines {
        let counts: Vec<String> = line
            .parts
            .iter()
            .map(|(end, n)| format!("{end} {n}"))
            .collect();
        let strip = iced::widget::canvas(Strip {
            parts: &line.parts,
            paint: end_color,
        })
        .width(Length::Fill)
        .height(STRIP);
        let strip = tooltip(
            strip,
            container(text(counts.join(" · ")).size(11).font(style::MONO))
                .padding(4)
                .style(container::bordered_box),
            tooltip::Position::Top,
        );
        let secs = |spread: Option<Spread>, pick: fn(Spread) -> u64| {
            spread.map_or_else(|| "–".to_owned(), |found| span(pick(found)))
        };
        shown = shown.push(
            row![
                text(line.stage.as_str())
                    .size(12)
                    .font(style::MONO)
                    .color(style::role(Role::Text))
                    .width(NAMES),
                cell(line.attempts.to_string()),
                strip,
                cell(secs(line.ok, |found| found.p50)),
                cell(secs(line.ok, |found| found.p90)),
                cell(secs(line.queued, |found| found.p50)),
                cell(amount(line.billed)),
                cell(
                    line.tokens
                        .map_or_else(|| "–".to_owned(), |each| amount(each.p50))
                ),
            ]
            .spacing(style::SPACING)
            .align_y(Alignment::Center),
        );
    }
    shown.into()
}

/// Returns a count of tokens whole under a thousand, else in whole thousands under a million,
/// else in millions, with one decimal under a hundred million.
fn amount(n: u64) -> String {
    #[expect(clippy::cast_precision_loss, reason = "a count shown to one decimal")]
    let millions = n as f64 / 1e6;
    match n {
        0..1_000 => n.to_string(),
        1_000..1_000_000 => format!("{}k", n / 1_000),
        1_000_000..100_000_000 => format!("{millions:.1}M"),
        _ => format!("{millions:.0}M"),
    }
}

/// Returns `secs` as seconds under two minutes, else minutes, else hours and minutes.
fn span(secs: u64) -> String {
    match secs {
        0..120 => format!("{secs}s"),
        120..3600 => format!("{}m", secs / 60),
        _ => format!("{}h{:02}m", secs / 3600, secs % 3600 / 60),
    }
}

/// The room under the load for the waits and the hour pointed at.
const UNDER: f32 = 22.0;

/// Returns the hours' load drawn; pointing at an hour spells it out under the drawing.
fn load<'a, M: 'a>(load: &'a Load) -> Element<'a, M> {
    iced::widget::canvas(Drawn { load })
        .width(Length::Fill)
        .height(LOAD + UNDER)
        .into()
}

/// Draws the hours' load.
struct Drawn<'a> {
    load: &'a Load,
}

impl<M> canvas::Program<M> for Drawn<'_> {
    /// The hour under the cursor.
    type State = Option<usize>;

    fn update(
        &self,
        hovered: &mut Option<usize>,
        event: &canvas::Event,
        bounds: Rectangle,
        cursor: mouse::Cursor,
    ) -> Option<canvas::Action<M>> {
        let iced::Event::Mouse(mouse::Event::CursorMoved { .. }) = event else {
            return None;
        };
        let under = cursor
            .position_in(bounds)
            .and_then(|at| draw::under(at.x, bounds.width, self.load.hours));
        (under != *hovered).then(|| {
            *hovered = under;
            canvas::Action::request_redraw()
        })
    }

    #[expect(
        clippy::cast_precision_loss,
        reason = "hours are far below where an f32 loses whole numbers"
    )]
    fn draw(
        &self,
        hovered: &Option<usize>,
        renderer: &Renderer,
        _theme: &Theme,
        bounds: Rectangle,
        _cursor: mouse::Cursor,
    ) -> Vec<Geometry> {
        let mut frame = Frame::new(renderer, bounds.size());
        let wide = bounds.width / self.load.hours.max(1) as f32;
        for day in (0..self.load.hours).step_by(24) {
            let x = wide * day as f32;
            frame.fill_rectangle(
                Point::new(x, 0.0),
                Size::new(1.0, LOAD),
                style::role(Role::Rule),
            );
        }
        let fill = style::color(Tone::Dry);
        for (bar, hour) in placed(self.load, bounds.width).iter().zip(&self.load.bars) {
            let lit = *hovered == Some(hour.at);
            let thin = (bar.fill.width - draw::GAP).max(1.0);
            let tone = if lit { fill } else { draw::faded(fill, 0.7) };
            frame.fill_rectangle(bar.fill.position(), Size::new(thin, bar.fill.height), tone);
            let mark = Point::new(bar.column.x, bar.most);
            frame.fill_rectangle(mark, Size::new(thin, 1.5), style::role(Role::Dim));
            if bar.waiting {
                let dot = Point::new(bar.column.center_x(), LOAD + 4.0);
                frame.fill(&canvas::Path::circle(dot, 2.0), style::color(Tone::Busy));
            }
        }
        if let Some(at) = *hovered {
            let said = self.load.bars.iter().find(|bar| bar.at == at).map_or_else(
                || "no stage ran".to_owned(),
                |bar| {
                    format!(
                        "{} UTC: {:.1} running on average, {} at most, {} slot waits",
                        bar.label, bar.running, bar.most, bar.waiting
                    )
                },
            );
            frame.fill_text(canvas::Text {
                align_y: alignment::Vertical::Bottom,
                ..draw::label(
                    &said,
                    Point::new(0.0, LOAD + UNDER),
                    text::Alignment::Left,
                    style::role(Role::Text),
                )
            });
        }
        vec![frame.into_geometry()]
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use oakdash_core::operation::Day;
    use std::collections::BTreeMap;

    fn stage(outcomes: &[(&str, u32)]) -> Stage {
        Stage {
            stage: "review-commit".to_owned(),
            attempts: outcomes.iter().map(|(_, n)| n).sum(),
            outcomes: outcomes.iter().map(|&(o, n)| (o.to_owned(), n)).collect(),
            ok_secs: Some(Spread {
                p50: 900,
                p90: 2100,
                max: 3000,
            }),
            queued_secs: None,
            models: BTreeMap::new(),
            billed: 1_036_875_571,
            tokens: Some(Spread {
                p50: 4_000_000,
                p90: 9_000_000,
                max: 20_000_000,
            }),
        }
    }

    #[test]
    fn a_stage_keeps_the_tokens_its_attempts_billed() {
        let lines = of_stages(&[stage(&[("ok", 1)])]);

        assert_eq!(lines[0].billed, 1_036_875_571);
        assert_eq!(lines[0].tokens.map(|each| each.p50), Some(4_000_000));
    }

    #[test]
    fn a_count_of_tokens_reads_in_thousands_or_millions() {
        let said: Vec<String> = [
            0,
            950,
            1_000,
            164_495,
            999_999,
            1_000_000,
            14_336_612,
            1_036_875_571,
        ]
        .into_iter()
        .map(amount)
        .collect();

        assert_eq!(
            said,
            ["0", "950", "1k", "164k", "999k", "1.0M", "14.3M", "1037M"]
        );
    }

    #[test]
    fn a_stage_splits_its_attempts_ok_then_failed_then_cut_then_any_other() {
        let lines = of_stages(&[stage(&[
            ("cut", 31),
            ("lost", 1),
            ("ok", 118),
            ("failed", 17),
        ])]);

        let parts: Vec<(&str, usize)> = lines[0]
            .parts
            .iter()
            .map(|(o, n)| (o.as_str(), *n))
            .collect();
        assert_eq!(
            parts,
            [("ok", 118), ("failed", 17), ("cut", 31), ("lost", 1)]
        );
        assert_eq!(lines[0].attempts, 167);
        assert_eq!(lines[0].ok.map(|secs| secs.p90), Some(2100));
    }

    #[test]
    fn each_hour_sits_at_its_place_in_the_window_as_stages_running_on_average() {
        let operation = Operation {
            schema_version: 1,
            window_days: 7,
            since: "2026-12-11T12:25:40.002+00:00".to_owned(),
            oldest: None,
            stages: vec![],
            hours: vec![
                Hour {
                    hour: "2026-12-17T10:00:00+00:00".to_owned(),
                    busy_secs: 4200,
                    most: 2,
                    waiting: 1,
                },
                Hour {
                    hour: "not an hour".to_owned(),
                    busy_secs: 1,
                    most: 9,
                    waiting: 0,
                },
            ],
            days: vec![Day {
                day: "2026-12-17".to_owned(),
                outcomes: BTreeMap::new(),
            }],
        };

        let load = of_hours(&operation);

        assert_eq!(load.hours, 169);
        // The window starts at the hour its start falls in, 12:00 on the 11th.
        assert_eq!(load.bars.len(), 1);
        assert_eq!(load.bars[0].at, 5 * 24 + 22);
        assert_eq!(load.bars[0].label, "2026-12-17 10:00");
        assert!((load.bars[0].running - 4200.0 / 3600.0).abs() < 1e-6);
        assert_eq!(
            (load.bars[0].most, load.bars[0].waiting, load.top),
            (2, 1, 2)
        );
    }

    #[test]
    fn the_current_hour_is_drawn_inside_the_page() {
        let operation: Operation = serde_json::from_value(serde_json::json!({
            "schema_version": 1, "window_days": 1, "since": "2026-12-21T10:30:00+00:00",
            "hours": [{"hour": "2026-12-22T10:00:00+00:00", "busy_secs": 1800, "most": 3}],
        }))
        .unwrap();
        let load = of_hours(&operation);
        let column = placed(&load, 960.0)[0].column;
        assert!(column.x + column.width <= 960.01, "{column:?}");
        assert_eq!(draw::under(column.center_x(), 960.0, load.hours), Some(24));
    }

    #[test]
    fn an_hour_is_a_column_with_its_average_as_a_bar_and_its_most_as_a_mark() {
        let load = Load {
            hours: 10,
            bars: vec![Bar {
                at: 2,
                label: "2026-12-17 10:00".to_owned(),
                running: 1.0,
                most: 2,
                waiting: 1,
            }],
            top: 4,
        };

        let drawn = placed(&load, 100.0);

        assert_eq!(
            drawn[0].column,
            Rectangle::new(Point::new(20.0, 0.0), Size::new(10.0, LOAD))
        );
        assert_eq!(
            drawn[0].fill,
            Rectangle::new(Point::new(20.0, 90.0), Size::new(10.0, 30.0))
        );
        assert!((drawn[0].most - 60.0).abs() < 1e-4);
        assert!(drawn[0].waiting);
    }
}

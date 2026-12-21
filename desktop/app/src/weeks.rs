//! The comments posted week by week, drawn as one bar a week split by the share of each outcome,
//! so weeks of few comments compare with weeks of many. How many were posted is written above
//! each bar, with a mark counting the review recipes begun that week. A week too recent for a
//! silence to tell anything is faded. The bar under the cursor is spelled out above them.

use std::fmt::Write as _;

use iced::widget::canvas::{self, Frame, Geometry};
use iced::widget::text::Alignment;
use iced::{Element, Length, Point, Rectangle, Renderer, Size, Theme, mouse};
use oakdash_core::History;

use crate::draw::{self, write};
use crate::flow;
use crate::style::{self, Role};

/// The outcomes from the bottom of a bar up: those the author acted on, then those turned down,
/// those let lie and those with no reading. Any other comes last.
pub const ORDER: [&str; 7] = [
    "resolved",
    "ack",
    "pushback",
    "ignored",
    "stale-unanswered",
    "no-signal",
    flow::UNREAD,
];

/// One week's bar.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Bar {
    /// Its Monday, as `YYYY-MM-DD`.
    pub week: String,
    /// How many comments were posted.
    pub posted: usize,
    /// How many had each outcome, in `ORDER`.
    pub parts: Vec<(String, usize)>,
    /// Whether it ended too recently for a silence to tell anything.
    pub young: bool,
    /// How many review recipes began in it.
    pub recipes: usize,
}

/// The weeks to draw.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Timeline {
    /// One bar a week, the earliest first.
    pub bars: Vec<Bar>,
    /// The days after which a comment left unanswered is read as `stale-unanswered`.
    pub stale_days: u32,
}

/// Returns the days from 1970-01-01 to the date `text` starts with, as `YYYY-MM-DD`.
pub fn day(text: &str) -> Option<i64> {
    let mut parts = text.get(..10)?.split('-').map(str::parse::<i64>);
    let (year, month, date) = (
        parts.next()?.ok()?,
        parts.next()?.ok()?,
        parts.next()?.ok()?,
    );
    Some(oakdash_core::days_from_civil(year, month, date))
}

/// Returns `history` as bars.
pub fn of_history(history: &History) -> Timeline {
    let first = history.weeks.first().and_then(|week| day(&week.week));
    let mut begun = vec![0; history.weeks.len()];
    for recipe in &history.recipes {
        let at = day(&recipe.since)
            .zip(first)
            .map(|(since, first)| (since - first).div_euclid(7));
        if let Some(slot) = at
            .and_then(|at| usize::try_from(at).ok())
            .and_then(|at| begun.get_mut(at))
        {
            *slot += 1;
        }
    }
    let bars = history
        .weeks
        .iter()
        .zip(begun)
        .map(|(week, recipes)| Bar {
            week: week.week.clone(),
            posted: usize::try_from(week.posted).unwrap_or(usize::MAX),
            parts: draw::ordered(&week.outcomes, &ORDER),
            young: week.young,
            recipes,
        })
        .collect();
    Timeline {
        bars,
        stale_days: history.stale_days,
    }
}

/// The drawing's height on the page.
pub const HEIGHT: f32 = 200.0;
/// The room above the bars, for the line that spells out the bar under the cursor and the counts
/// above each bar.
const TOP: f32 = 44.0;
/// The faded bars' alpha.
const YOUNG: f32 = 0.3;
/// The room under the bars, for the weeks' dates.
const BOTTOM: f32 = 20.0;

/// One bar drawn.
#[derive(Debug, Clone, PartialEq)]
pub struct Placed {
    /// The middle of the bar, where its counts and date are written.
    pub middle: f32,
    /// Each part's rectangle and outcome, from the bottom up.
    pub parts: Vec<(Rectangle, String)>,
}

/// Returns `timeline`'s bars drawn `width` by `height`, between the room for counts above and
/// for dates under. A bar is as tall as its parts or its posts, whichever is more, so parts that
/// count more comments than were posted never reach past the top.
#[expect(
    clippy::cast_precision_loss,
    reason = "counts of comments a week are far below where an f32 loses whole numbers"
)]
pub fn layout(timeline: &Timeline, width: f32, height: f32) -> Vec<Placed> {
    let bars = &timeline.bars;
    let column = width / bars.len().max(1) as f32;
    let tall = (height - TOP - BOTTOM).max(0.0);
    let base = TOP + tall;
    bars.iter()
        .enumerate()
        .map(|(at, bar)| {
            let x = column * at as f32 + column * 0.15;
            let wide = column * 0.7;
            let counted: usize = bar.parts.iter().map(|(_, n)| n).sum();
            let whole = bar.posted.max(counted);
            let scale = whole.max(1) as f32;
            let mut y = base;
            let parts = bar
                .parts
                .iter()
                .map(|(outcome, n)| {
                    let high = *n as f32 / scale * tall;
                    y -= high;
                    (
                        Rectangle::new(Point::new(x, y), Size::new(wide, high)),
                        outcome.clone(),
                    )
                })
                .collect();
            Placed {
                middle: x + wide / 2.0,
                parts,
            }
        })
        .collect()
}

/// Returns `timeline` drawn, with a legend of the outcomes under it.
pub fn view<'a, M: 'a>(timeline: &'a Timeline) -> Element<'a, M> {
    let drawing = iced::widget::canvas(Drawn { timeline })
        .width(Length::Fill)
        .height(HEIGHT);
    let mut legend = iced::widget::Row::new().spacing(12);
    for outcome in ORDER {
        legend = legend.push(
            iced::widget::row![
                iced::widget::text("■").size(11).color(flow::tone(outcome)),
                iced::widget::text(style::outcome_name(outcome))
                    .size(11)
                    .color(style::role(Role::Dim)),
            ]
            .spacing(4),
        );
    }
    let recipe = iced::widget::text("◆N recipes begun")
        .size(11)
        .color(style::role(Role::Dim));
    let young = iced::widget::text(format!(
        "faded: ended under {} days ago, too soon for a silence to count",
        timeline.stale_days
    ))
    .size(11)
    .color(style::role(Role::Faint));
    iced::widget::column![drawing, legend.push(recipe), young]
        .spacing(4)
        .into()
}

/// Draws the weeks.
struct Drawn<'a> {
    timeline: &'a Timeline,
}

impl<M> canvas::Program<M> for Drawn<'_> {
    /// The bar under the cursor.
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
        let now = cursor
            .position_in(bounds)
            .and_then(|at| draw::under(at.x, bounds.width, self.timeline.bars.len()));
        (now != *hovered).then(|| {
            *hovered = now;
            canvas::Action::request_redraw()
        })
    }

    fn draw(
        &self,
        hovered: &Option<usize>,
        renderer: &Renderer,
        _theme: &Theme,
        bounds: Rectangle,
        _cursor: mouse::Cursor,
    ) -> Vec<Geometry> {
        let mut frame = Frame::new(renderer, bounds.size());
        let bars = &self.timeline.bars;
        if bars.is_empty() {
            return vec![frame.into_geometry()];
        }
        let base = bounds.height - BOTTOM;
        let drawn = layout(self.timeline, bounds.width, bounds.height);
        for (at, (bar, placed)) in bars.iter().zip(&drawn).enumerate() {
            let alpha = match (bar.young, Some(at) == *hovered) {
                (_, true) => 1.0,
                (true, false) => YOUNG,
                (false, false) => 0.8,
            };
            for (rect, outcome) in &placed.parts {
                let color = draw::faded(flow::tone(outcome), alpha);
                // The bottom part keeps its full height; each part above gives up the gap.
                let shown = if rect.y + rect.height < base - 0.5 {
                    (rect.height - draw::GAP).max(0.5)
                } else {
                    rect.height
                };
                frame.fill_rectangle(rect.position(), Size::new(rect.width, shown), color);
            }
            let middle = placed.middle;
            write(
                &mut frame,
                &bar.posted.to_string(),
                Point::new(middle, TOP - 8.0),
                Alignment::Center,
                style::role(if bar.young { Role::Ghost } else { Role::Dim }),
            );
            if bar.recipes > 0 {
                write(
                    &mut frame,
                    &format!("◆{}", bar.recipes),
                    Point::new(middle, TOP - 22.0),
                    Alignment::Center,
                    style::role(Role::Text),
                );
            }
            // A date under every fourth bar keeps them apart however many weeks there are.
            if at % 4 == 0 {
                let said = bar.week.get(5..).unwrap_or(&bar.week);
                write(
                    &mut frame,
                    said,
                    Point::new(middle, base + 10.0),
                    Alignment::Center,
                    style::role(Role::Faint),
                );
            }
        }
        if let Some(bar) = hovered.and_then(|at| bars.get(at)) {
            let whole = bar.posted.max(1);
            let parts: Vec<String> = bar
                .parts
                .iter()
                .map(|(o, n)| format!("{} {n} ({}%)", style::outcome_name(o), n * 100 / whole))
                .collect();
            let mut said = format!(
                "week of {}: {} posted · {}",
                bar.week,
                bar.posted,
                parts.join(", ")
            );
            if bar.recipes > 0 {
                let _ = write!(said, " · {} recipes begun", bar.recipes);
            }
            if bar.young {
                said.push_str(" · young");
            }
            write(
                &mut frame,
                &said,
                Point::new(0.0, 10.0),
                Alignment::Left,
                style::role(Role::Text),
            );
        }
        vec![frame.into_geometry()]
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use oakdash_core::history::{Recipe, Week};
    use std::collections::BTreeMap;

    #[test]
    fn a_day_counts_from_the_epoch_across_leap_days_and_centuries() {
        let days = [
            "1969-12-31",
            "2000-03-01",
            "2024-02-29T08:00:00Z",
            "2100-03-01",
        ]
        .map(day);
        assert_eq!(days, [Some(-1), Some(11_017), Some(19_782), Some(47_541)]);
        assert_eq!((day("2024-2-29"), day("not a date")), (None, None));
    }

    fn week(week: &str, outcomes: &[(&str, u32)]) -> Week {
        Week {
            week: week.to_owned(),
            posted: outcomes.iter().map(|(_, n)| n).sum(),
            outcomes: outcomes
                .iter()
                .map(|&(o, n)| (o.to_owned(), n))
                .collect::<BTreeMap<_, _>>(),
            young: false,
        }
    }

    fn recipe(since: &str) -> Recipe {
        Recipe {
            recipe: "aaaaaaaaaaaa".to_owned(),
            since: since.to_owned(),
        }
    }

    #[test]
    fn a_bar_stacks_its_outcomes_from_those_acted_on_up() {
        let history = History {
            schema_version: 1,
            repos: vec![],
            areas: vec![],
            weeks: vec![week(
                "2026-11-09",
                &[("unread", 1), ("zany", 1), ("pushback", 2), ("resolved", 3)],
            )],
            recipes: vec![],
            stale_days: 14,
            checked: None,
        };
        let [bar] = of_history(&history).bars.try_into().unwrap();
        assert_eq!(bar.posted, 7);
        let parts: Vec<(&str, usize)> = bar.parts.iter().map(|(o, n)| (o.as_str(), *n)).collect();
        assert_eq!(
            parts,
            [("resolved", 3), ("pushback", 2), ("unread", 1), ("zany", 1)]
        );
    }

    #[test]
    fn each_bar_counts_the_recipes_begun_in_its_week() {
        let history = History {
            schema_version: 1,
            repos: vec![],
            areas: vec![],
            weeks: vec![week("2026-11-09", &[]), week("2026-11-16", &[])],
            recipes: vec![
                recipe("2026-11-01T00:00:00+00:00"),
                recipe("2026-11-09T00:00:00+00:00"),
                recipe("2026-11-15T23:00:00+00:00"),
                recipe("2026-11-19T12:00:00+00:00"),
                recipe("2026-11-23T00:00:00+00:00"),
            ],
            stale_days: 14,
            checked: None,
        };
        let counted: Vec<usize> = of_history(&history)
            .bars
            .iter()
            .map(|b| b.recipes)
            .collect();
        assert_eq!(counted, [2, 1]);
    }

    #[test]
    fn a_young_week_stays_young() {
        let mut young = week("2026-11-16", &[("no-signal", 3)]);
        young.young = true;
        let history = History {
            weeks: vec![week("2026-11-09", &[]), young],
            ..History::default()
        };
        let marked: Vec<bool> = of_history(&history).bars.iter().map(|b| b.young).collect();
        assert_eq!(marked, [false, true]);
    }

    fn timeline(bars: Vec<Bar>) -> Timeline {
        Timeline {
            bars,
            stale_days: 14,
        }
    }

    fn bar(posted: usize, young: bool, parts: &[(&str, usize)]) -> Bar {
        Bar {
            week: "2026-11-30".to_owned(),
            posted,
            parts: parts.iter().map(|&(o, n)| (o.to_owned(), n)).collect(),
            young,
            recipes: 0,
        }
    }

    #[test]
    fn a_bar_never_reaches_past_the_top_whatever_its_parts_count() {
        for posted in 0..12 {
            for first in 0..12 {
                for second in 0..12 {
                    let drawn = layout(
                        &timeline(vec![bar(
                            posted,
                            false,
                            &[("resolved", first), ("no-signal", second)],
                        )]),
                        100.0,
                        HEIGHT,
                    );
                    for (rect, _) in &drawn[0].parts {
                        assert!(rect.y >= TOP - 1e-3, "{posted} {first} {second}: {rect:?}");
                        assert!(rect.y + rect.height <= HEIGHT - BOTTOM + 1e-3);
                    }
                }
            }
        }
    }
}

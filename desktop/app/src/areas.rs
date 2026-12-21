//! Where in the code the comments were of use: each repository's areas, one line each with how
//! many comments it got, a strip split by the share of each outcome and the share the author
//! acted on (`resolved` or `ack`), the most acted on first.

use std::collections::BTreeMap;

use iced::widget::{Column, Space, container, row, text, tooltip};
use iced::{Alignment, Color, Element, Length};
use oakdash_core::history::Area;

use crate::draw;
use crate::flow;
use crate::rates::{self, ACTED};
use crate::rows;
use crate::style::{self, Role};
use crate::weeks::ORDER;

/// The fewest comments an area needs for a line of its own; the areas under it are summed into
/// one line of their repository.
pub const LEAST: usize = 5;

/// One area's line.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Line {
    /// The area, or how many areas the line sums.
    pub name: String,
    /// How many comments it got.
    pub total: usize,
    /// How many had each outcome, in `ORDER`, then any other.
    pub parts: Vec<(String, usize)>,
    /// How many the author acted on.
    pub acted: usize,
    /// Whether it sums the areas under `LEAST`.
    pub rest: bool,
}

/// One repository's lines.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Group {
    /// The repository.
    pub repo: String,
    /// How many comments it got.
    pub total: usize,
    /// How many the author acted on.
    pub acted: usize,
    /// Its areas, the most acted on first, the summed line last.
    pub lines: Vec<Line>,
}

/// The repositories, the most commented first.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Table {
    /// One group a repository.
    pub groups: Vec<Group>,
}

/// Returns `areas` as a table.
pub fn of_areas(areas: &[Area]) -> Table {
    let mut groups: Vec<Group> = Vec::new();
    let mut rests: Vec<(usize, BTreeMap<String, usize>)> = Vec::new();
    for area in areas {
        let counted: BTreeMap<String, usize> = area
            .outcomes
            .iter()
            .map(|(o, n)| (o.clone(), usize::try_from(*n).unwrap_or(usize::MAX)))
            .collect();
        let at = groups
            .iter()
            .position(|group| group.repo == area.repo)
            .unwrap_or_else(|| {
                groups.push(Group {
                    repo: area.repo.clone(),
                    total: 0,
                    acted: 0,
                    lines: Vec::new(),
                });
                rests.push((0, BTreeMap::new()));
                groups.len() - 1
            });
        let line = line(area.area.clone(), &counted, false);
        groups[at].total += line.total;
        groups[at].acted += line.acted;
        if line.total >= LEAST {
            groups[at].lines.push(line);
        } else {
            rests[at].0 += 1;
            for (outcome, n) in counted {
                *rests[at].1.entry(outcome).or_default() += n;
            }
        }
    }
    for (group, (summed, counted)) in groups.iter_mut().zip(rests) {
        group.lines.sort_by(|a, b| {
            b.acted
                .cmp(&a.acted)
                .then(a.total.cmp(&b.total))
                .then_with(|| a.name.cmp(&b.name))
        });
        if summed > 0 {
            let name = if summed == 1 {
                "1 area".to_owned()
            } else {
                format!("{summed} areas")
            };
            group.lines.push(line(name, &counted, true));
        }
    }
    groups.sort_by(|a, b| b.total.cmp(&a.total).then_with(|| a.repo.cmp(&b.repo)));
    Table { groups }
}

/// Returns the line named `name` of the outcomes `counted`.
fn line(name: String, counted: &BTreeMap<String, usize>, rest: bool) -> Line {
    Line {
        name,
        total: counted.values().sum(),
        acted: ACTED.iter().filter_map(|o| counted.get(*o)).sum(),
        parts: draw::ordered(counted, &ORDER),
        rest,
    }
}

/// The width of the column of names.
const NAMES: f32 = 300.0;
/// The width of each column of numbers.
const NUMBERS: f32 = 70.0;
/// The width of the column of shares with their counts.
const SHARES: f32 = 150.0;

/// Returns `table` drawn: a heading line for each repository, then a line for each of its areas.
/// Pointing at a strip spells out its counts.
pub fn view<'a, M: 'a>(table: &'a Table) -> Element<'a, M> {
    let mut shown = Column::new().spacing(3);
    shown = shown.push(heading(
        text("area").size(11).color(style::role(Role::Faint)),
        "comments",
        "acted on",
        style::role(Role::Faint),
    ));
    for group in &table.groups {
        shown = shown.push(
            row![
                text(group.repo.as_str())
                    .size(13)
                    .font(style::BOLD)
                    .width(NAMES),
                number(group.total.to_string(), style::role(Role::Dim)),
                Space::new().width(Length::Fill),
                wide(
                    rates::said(group.acted, group.total),
                    style::role(rates::ink(group.total, Role::Dim))
                ),
            ]
            .spacing(style::SPACING)
            .align_y(Alignment::Center),
        );
        for line in &group.lines {
            let color = style::role(if line.rest { Role::Faint } else { Role::Text });
            let counts: Vec<String> = line
                .parts
                .iter()
                .map(|(o, n)| format!("{} {n}", style::outcome_name(o)))
                .collect();
            let strip = iced::widget::canvas(draw::Strip {
                parts: &line.parts,
                paint: flow::tone,
            })
            .width(Length::Fill)
            .height(draw::STRIP);
            let strip = tooltip(
                strip,
                container(text(counts.join(" · ")).size(11).font(style::MONO))
                    .padding(4)
                    .style(container::bordered_box),
                tooltip::Position::Top,
            );
            shown = shown.push(
                row![
                    text(format!("  {}", line.name))
                        .size(12)
                        .font(style::MONO)
                        .color(color)
                        .width(NAMES),
                    number(line.total.to_string(), color),
                    strip,
                    wide(
                        rates::said(line.acted, line.total),
                        style::role(rates::ink(line.total, Role::Text))
                    ),
                ]
                .spacing(style::SPACING)
                .align_y(Alignment::Center),
            );
        }
    }
    shown.into()
}

/// Returns the line of column headings.
fn heading<'a, M: 'a>(
    first: iced::widget::Text<'a>,
    second: &'a str,
    last: &'a str,
    color: Color,
) -> Element<'a, M> {
    row![
        first.width(NAMES),
        number(second.to_owned(), color),
        Space::new().width(Length::Fill),
        wide(last.to_owned(), color),
    ]
    .spacing(style::SPACING)
    .into()
}

/// Returns `said` right-aligned in a column of numbers.
fn number<'a, M: 'a>(said: String, color: Color) -> Element<'a, M> {
    rows::number(said, NUMBERS, color).into()
}

/// Returns `said` right-aligned in the wider column of shares.
fn wide<'a, M: 'a>(said: String, color: Color) -> Element<'a, M> {
    rows::number(said, SHARES, color).into()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn area(repo: &str, name: &str, outcomes: &[(&str, u32)]) -> Area {
        Area {
            repo: repo.to_owned(),
            area: name.to_owned(),
            outcomes: outcomes.iter().map(|&(o, n)| (o.to_owned(), n)).collect(),
        }
    }

    #[test]
    fn each_repository_lists_its_areas_the_most_acted_on_first() {
        let table = of_areas(&[
            area("acme/widget", "net", &[("no-signal", 8), ("resolved", 2)]),
            area("acme/gadget", "src", &[("resolved", 3), ("pushback", 3)]),
            area("acme/widget", "core", &[("ack", 4), ("pushback", 1)]),
        ]);
        let shown: Vec<(&str, usize, usize)> = table
            .groups
            .iter()
            .map(|g| (g.repo.as_str(), g.total, g.acted))
            .collect();
        assert_eq!(shown, [("acme/widget", 15, 6), ("acme/gadget", 6, 3)]);
        let widget: Vec<&str> = table.groups[0]
            .lines
            .iter()
            .map(|l| l.name.as_str())
            .collect();
        assert_eq!(widget, ["core", "net"]);
        let net = &table.groups[0].lines[1];
        assert_eq!(
            net.parts,
            [("resolved".to_owned(), 2), ("no-signal".to_owned(), 8)]
        );
    }

    #[test]
    fn the_areas_are_ordered_by_how_many_comments_were_acted_on_and_not_by_share() {
        let table = of_areas(&[
            area("acme/widget", "small", &[("resolved", 5)]),
            area("acme/widget", "big", &[("resolved", 40), ("pushback", 10)]),
        ]);
        let names: Vec<&str> = table.groups[0]
            .lines
            .iter()
            .map(|l| l.name.as_str())
            .collect();
        assert_eq!(names, ["big", "small"]);
    }

    #[test]
    fn the_areas_with_few_comments_are_summed_last() {
        assert_eq!(
            LEAST, 5,
            "the first area must have just enough comments for a line"
        );
        let table = of_areas(&[
            area("acme/widget", "big", &[("no-signal", 5)]),
            area("acme/widget", "a", &[("resolved", 1)]),
            area("acme/widget", "b", &[("pushback", 2)]),
        ]);
        let lines = &table.groups[0].lines;
        assert_eq!(lines.len(), 2);
        assert!(lines[1].rest);
        assert_eq!(
            (lines[1].name.as_str(), lines[1].total, lines[1].acted),
            ("2 areas", 3, 1)
        );
    }
}

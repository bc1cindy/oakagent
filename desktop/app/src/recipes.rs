//! The findings' survival through each step, one line per recipe, so a recipe change shows as a
//! step that keeps more or fewer findings than under the recipe before it.

use iced::Element;
use iced::widget::{Column, row, text};
use oakdash_core::Flows;

use crate::rates;
use crate::rows;
use crate::style::{self, Role};

/// One recipe's line.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Line {
    /// The recipe, by its first characters.
    pub recipe: String,
    /// The day its first run summed began, as `YYYY-MM-DD`.
    pub since: String,
    /// How many runs it made.
    pub runs: usize,
    /// How many findings entered the first step.
    pub entered: usize,
    /// How many of those reached each later step, then how many were posted, by name; `None` for
    /// a step none of its runs reached, which may not be in its chain at all.
    pub kept: Vec<(String, Option<usize>)>,
    /// How many findings [`VETOING`] dropped, of those that reached it; `None` when none did.
    pub vetoed: Option<(usize, usize)>,
}

/// The name of the last column, the findings posted.
pub const POSTED: &str = "posted";

/// The step whose drops are vetoes of a finding the steps before it kept.
pub const VETOING: &str = "crosscheck";

/// Returns one line per recipe of `flows`, the earliest first. The columns are the steps of
/// `flows.order` after the first, then [`POSTED`], then the vetoes of [`VETOING`].
pub fn of_flows(flows: &Flows) -> Vec<Line> {
    let count = |n: u32| usize::try_from(n).unwrap_or(usize::MAX);
    let first = flows.order.first();
    flows
        .recipes
        .iter()
        .map(|recipe| {
            let mut kept: Vec<(String, Option<usize>)> = flows
                .order
                .iter()
                .skip(1)
                .map(|step| (step.clone(), recipe.reached.get(step).copied().map(count)))
                .collect();
            kept.push((POSTED.to_owned(), Some(count(recipe.posted))));
            Line {
                recipe: recipe.recipe.clone(),
                since: recipe.since.get(..10).unwrap_or(&recipe.since).to_owned(),
                runs: count(recipe.runs),
                entered: first
                    .and_then(|step| recipe.reached.get(step))
                    .copied()
                    .map_or(0, count),
                kept,
                vetoed: recipe.reached.get(VETOING).map(|&reached| {
                    (
                        recipe.dropped_at.get(VETOING).copied().map_or(0, count),
                        count(reached),
                    )
                }),
            }
        })
        .collect()
}

/// The width of the recipe's column.
const NAME: f32 = 120.0;
/// The width of each column of counts.
const COUNT: f32 = 70.0;
/// The width of each column of shares.
const SHARE: f32 = 120.0;

/// Returns the lines as a table: each recipe, when it began, its runs and the findings that
/// entered, then the share of those that reached each later step and were posted, each with its
/// counts, and the share [`VETOING`] vetoed of those that reached it, when a recipe's runs
/// reached it. A step's name is in its stage's color.
pub fn view<'a, M: 'a>(lines: &'a [Line]) -> Element<'a, M> {
    let Some(first) = lines.first() else {
        return Column::new().into();
    };
    let cell = rows::number;
    let faint = style::role(Role::Faint);
    let mut heading = row![
        text("recipe").size(11).color(faint).width(NAME),
        cell("since".to_owned(), 90.0, faint),
        cell("runs".to_owned(), COUNT, faint),
        cell("entered".to_owned(), COUNT, faint),
    ]
    .spacing(style::SPACING);
    for (step, _) in &first.kept {
        heading = heading.push(cell(step.clone(), SHARE, style::step(step)));
    }
    let vetoing = lines.iter().any(|line| line.vetoed.is_some());
    if vetoing {
        heading = heading.push(cell(
            format!("{VETOING} vetoed"),
            SHARE,
            style::step(VETOING),
        ));
    }
    let mut shown = Column::new().spacing(3).push(heading);
    for line in lines {
        let dim = style::role(Role::Dim);
        let mut cells = row![
            text(line.recipe.as_str())
                .size(12)
                .font(style::MONO)
                .width(NAME),
            cell(line.since.clone(), 90.0, dim),
            cell(line.runs.to_string(), COUNT, dim),
            cell(line.entered.to_string(), COUNT, dim),
        ]
        .spacing(style::SPACING);
        for (_, kept) in &line.kept {
            let said = kept.map_or_else(|| "–".to_owned(), |k| rates::said(k, line.entered));
            cells = cells.push(cell(
                said,
                SHARE,
                style::role(rates::ink(line.entered, Role::Text)),
            ));
        }
        if vetoing {
            let (said, among) = line.vetoed.map_or_else(
                || ("–".to_owned(), 0),
                |(vetoed, reached)| (rates::said(vetoed, reached), reached),
            );
            cells = cells.push(cell(
                said,
                SHARE,
                style::role(rates::ink(among, Role::Text)),
            ));
        }
        shown = shown.push(cells);
    }
    shown.into()
}

#[cfg(test)]
mod tests {
    use super::*;
    use oakdash_core::runs::RecipeFlow;

    #[test]
    fn each_recipe_counts_what_reached_each_step_after_the_first() {
        let flows = Flows {
            schema_version: 1,
            order: vec![
                "samples".to_owned(),
                "curator".to_owned(),
                "final".to_owned(),
            ],
            recipes: vec![RecipeFlow {
                recipe: "111111111111".to_owned(),
                since: "2026-11-11T00:00:00+00:00".to_owned(),
                runs: 2,
                reached: [("samples".to_owned(), 10), ("final".to_owned(), 4)]
                    .into_iter()
                    .collect(),
                dropped_at: [("samples".to_owned(), 6)].into_iter().collect(),
                posted: 3,
            }],
            ..Flows::default()
        };

        let lines = of_flows(&flows);

        assert_eq!(
            lines,
            [Line {
                recipe: "111111111111".to_owned(),
                since: "2026-11-11".to_owned(),
                runs: 2,
                entered: 10,
                kept: vec![
                    ("curator".to_owned(), None),
                    ("final".to_owned(), Some(4)),
                    (POSTED.to_owned(), Some(3))
                ],
                vetoed: None,
            }]
        );
    }

    #[test]
    fn a_recipe_counts_the_crosscheck_s_vetoes_among_what_reached_it() {
        let flows = Flows {
            schema_version: 1,
            order: vec!["samples".to_owned(), VETOING.to_owned()],
            recipes: vec![RecipeFlow {
                recipe: "111111111111".to_owned(),
                since: String::new(),
                runs: 1,
                reached: [("samples".to_owned(), 10), (VETOING.to_owned(), 8)]
                    .into_iter()
                    .collect(),
                dropped_at: [("samples".to_owned(), 2), (VETOING.to_owned(), 3)]
                    .into_iter()
                    .collect(),
                posted: 5,
            }],
            ..Flows::default()
        };

        let lines = of_flows(&flows);

        assert_eq!(lines[0].vetoed, Some((3, 8)));
    }
}

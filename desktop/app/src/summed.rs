//! The page of where the findings of recent reviews went, summed over every run of a span of days,
//! of one repository or all.

use std::time::Instant;

use iced::Element;
use iced::widget::{Column, Row, text};
use oakdash_core::Error;
use oakdash_core::history::Checked;
use oakdash_core::runs::Flows;

use crate::flow::{self, Flow, Pick};
use crate::landed::{self, Band};
use crate::model::{Dashboard, Reading};
use crate::recipes;
use crate::rejudged;
use crate::style::{self, Role};
use crate::view::Sends;
use crate::widgets::{bad, checked, choice, empty};

/// The spans a person picks from, in days.
pub const SPANS: [u32; 3] = [1, 7, 30];

/// One reading of `flows`.
#[derive(Debug, Clone)]
pub struct Sum {
    /// How many runs it summed.
    pub runs: u32,
    /// How many comments of the span are not drawn.
    pub apart: u32,
    /// The last check of the records against GitHub.
    pub checked: Option<Checked>,
    /// Where their findings went.
    pub flow: Flow,
    /// What became of the comments in the merged code.
    pub merged: Option<Band>,
    /// The same runs, one line per recipe.
    pub recipes: Vec<recipes::Line>,
}

/// The page's state.
#[derive(Debug)]
pub struct Summed {
    /// The span, in days.
    pub days: u32,
    /// The one repository shown, or `None` for all.
    pub repo: Option<String>,
    /// Every repository the last reading of all of them named, to pick one from.
    pub repos: Vec<String>,
    /// The reading of `days` and `repo`.
    pub found: Reading<Sum>,
    /// When it was last read without failing.
    pub read_at: Option<Instant>,
    /// The drop or outcome clicked, whose findings are listed.
    pub picked: Option<Pick>,
    /// The sample of dropped findings judged again, once read; `None` when the dashboard was
    /// given no folder for it or has not read it yet.
    pub rejudged: Option<Result<rejudged::Table, Error>>,
}

impl Summed {
    /// Returns the page of `days` and `repo` with nothing read yet, keeping `repos` to pick from.
    pub fn new(days: u32, repo: Option<String>, repos: Vec<String>) -> Self {
        Self {
            days,
            repo,
            repos,
            found: Reading::default(),
            read_at: None,
            picked: None,
            rejudged: None,
        }
    }

    /// Takes the reading of `days` and `repo`, unless the page moved on to others meanwhile.
    pub fn take(&mut self, days: u32, repo: Option<&str>, found: Result<Flows, Error>) {
        if days != self.days || repo != self.repo.as_deref() {
            return;
        }
        if let (Ok(flows), None) = (&found, repo) {
            self.repos.clone_from(&flows.repos);
        }
        if found.is_ok() {
            self.read_at = Some(Instant::now());
        }
        self.found.take(found.map(|flows| Sum {
            runs: flows.runs,
            apart: flows.apart,
            checked: flows.checked.clone(),
            merged: flows.merged.as_ref().map(Band::from),
            flow: flow::of_flows(&flows),
            recipes: recipes::of_flows(&flows),
        }));
    }
}

/// Returns the page: the spans and repositories to pick from, how many runs were summed, and
/// where their findings went.
pub fn page<'a, M: Clone + 'a>(dashboard: &'a Dashboard, sends: Sends<M>) -> Element<'a, M> {
    let Some(summed) = &dashboard.summed else {
        return empty("nothing summed");
    };
    let title = text("WHERE FINDINGS WENT").size(20).font(style::BOLD);
    let mut spans = Row::new().spacing(4);
    for days in SPANS {
        let message = (sends.sum)(days, summed.repo.clone());
        spans = spans.push(choice(format!("{days}d"), days == summed.days, message));
    }
    let mut repos = Row::new().spacing(4).push(choice(
        "all".to_owned(),
        summed.repo.is_none(),
        (sends.sum)(summed.days, None),
    ));
    for repo in &summed.repos {
        let on = summed.repo.as_deref() == Some(repo.as_str());
        repos = repos.push(choice(
            repo.clone(),
            on,
            (sends.sum)(summed.days, Some(repo.clone())),
        ));
    }
    let mut shown = Column::new()
        .spacing(style::SPACING * 2.0)
        .push(title)
        .push(spans)
        .push(repos.wrap());
    if let Some(error) = summed.found.error() {
        shown = shown.push(bad(error.to_string()));
    }
    match summed.found.latest() {
        None => shown = shown.push(empty("reading…")),
        Some(sum) if sum.flow.is_empty() => {
            shown = shown.push(empty("no review in this span"));
        }
        Some(sum) => {
            let said = format!(
                "{} runs over the last {} days{}",
                sum.runs,
                summed.days,
                match sum.apart {
                    0 => String::new(),
                    n => format!("; {n} more comments are not drawn here"),
                }
            );
            shown = shown
                .push(text(said).size(13).color(style::role(Role::Dim)))
                .push(checked(sum.checked.as_ref()))
                .push(flow::view(&sum.flow, summed.picked, sends.pick));
            if let Some(merged) = &sum.merged {
                shown = shown.push(landed::view(merged, summed.picked, sends));
            }
            if !sum.recipes.is_empty() {
                shown = shown
                    .push(text("BY RECIPE").size(13).font(style::BOLD))
                    .push(
                        text(
                            "the share of the findings that entered which reached each step, \
                             with its counts, one line per recipe the runs were made under; \
                             – marks a step none of its runs reached",
                        )
                        .size(13)
                        .color(style::role(Role::Dim)),
                    )
                    .push(recipes::view(&sum.recipes));
            }
        }
    }
    match &summed.rejudged {
        Some(Ok(table)) => {
            shown = shown
                .push(text("DROPS JUDGED AGAIN").size(13).font(style::BOLD))
                .push(
                    text(
                        "a fixed sample of the findings each step dropped for good, read again \
                         by a blind judge given only the finding, the diff and the tree; control \
                         is posted findings whose authors acted on them, the judge's rate on \
                         findings known to be real. A finding judged real means the judge \
                         disagrees with the drop, not that the drop was wrong",
                    )
                    .size(13)
                    .color(style::role(Role::Dim)),
                )
                .push(rejudged::view(table));
        }
        Some(Err(error)) => shown = shown.push(bad(error.to_string())),
        None => {}
    }
    shown.into()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn read(repos: &[&str]) -> Flows {
        Flows {
            schema_version: 1,
            runs: 3,
            repos: repos.iter().map(|&repo| repo.to_owned()).collect(),
            ..Flows::default()
        }
    }

    #[test]
    fn a_reading_of_every_repository_keeps_them_to_pick_from() {
        let mut page = Summed::new(7, None, vec![]);
        page.take(7, None, Ok(read(&["acme/gadget", "acme/widget"])));
        assert_eq!(page.repos, ["acme/gadget", "acme/widget"]);
        assert_eq!(page.found.latest().map(|sum| sum.runs), Some(3));
        let mut one = Summed::new(7, Some("acme/widget".to_owned()), page.repos.clone());
        one.take(7, Some("acme/widget"), Ok(read(&["acme/widget"])));
        assert_eq!(one.repos, ["acme/gadget", "acme/widget"]);
    }

    #[test]
    fn a_reading_for_a_span_the_page_left_is_dropped() {
        let mut page = Summed::new(30, None, vec![]);
        page.take(7, None, Ok(read(&["acme/widget"])));
        assert!(page.found.latest().is_none() && page.repos.is_empty());
        page.take(30, Some("acme/widget"), Ok(read(&["acme/widget"])));
        assert!(page.found.latest().is_none());
    }
}

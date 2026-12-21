//! The page of the whole history of the home's comments, of one repository or all: week by week,
//! then by the area of the code.

use std::time::Instant;

use iced::Element;
use iced::widget::{Column, Row, text};
use oakdash_core::history::Checked;
use oakdash_core::{Error, History};

use crate::areas::{self, Table};
use crate::model::{Dashboard, Reading};
use crate::rates::{self, Tiles};
use crate::style::{self, Role};
use crate::view::Sends;
use crate::weeks::{self, Timeline};
use crate::widgets::{bad, checked, choice, empty};

/// One reading of `history`.
#[derive(Debug, Clone)]
pub struct Recalled {
    /// The comments week by week.
    pub timeline: Timeline,
    /// The comments by area.
    pub table: Table,
    /// The headline shares.
    pub tiles: Tiles,
    /// The last check of the records against GitHub.
    pub checked: Option<Checked>,
}

/// The page's state.
#[derive(Debug)]
pub struct Past {
    /// The one repository shown, or `None` for all.
    pub repo: Option<String>,
    /// Every repository commented on, to pick one from.
    pub repos: Vec<String>,
    /// The reading of `repo`.
    pub found: Reading<Recalled>,
    /// When it was last read without failing.
    pub read_at: Option<Instant>,
}

impl Past {
    /// Returns the page of `repo` with nothing read yet, keeping `repos` to pick from.
    pub fn new(repo: Option<String>, repos: Vec<String>) -> Self {
        Self {
            repo,
            repos,
            found: Reading::default(),
            read_at: None,
        }
    }

    /// Takes the history of `repo`, unless the page moved on to another meanwhile.
    pub fn take(&mut self, repo: Option<&str>, found: Result<History, Error>) {
        if repo != self.repo.as_deref() {
            return;
        }
        if let Ok(history) = &found {
            self.repos.clone_from(&history.repos);
        }
        if found.is_ok() {
            self.read_at = Some(Instant::now());
        }
        self.found.take(found.map(|history| Recalled {
            timeline: weeks::of_history(&history),
            table: areas::of_areas(&history.areas),
            tiles: rates::of_history(&history),
            checked: history.checked.clone(),
        }));
    }
}

/// Returns the page: the repositories to pick from, the comments week by week, and by area.
pub fn page<'a, M: Clone + 'a>(dashboard: &'a Dashboard, sends: Sends<M>) -> Element<'a, M> {
    let Some(past) = &dashboard.past else {
        return empty("no history opened");
    };
    let title = text("HISTORY").size(20).font(style::BOLD);
    let mut repos = Row::new().spacing(4).push(choice(
        "all".to_owned(),
        past.repo.is_none(),
        (sends.recall)(None),
    ));
    for repo in &past.repos {
        let on = past.repo.as_deref() == Some(repo.as_str());
        repos = repos.push(choice(repo.clone(), on, (sends.recall)(Some(repo.clone()))));
    }
    let mut shown = Column::new()
        .spacing(style::SPACING * 2.0)
        .push(title)
        .push(repos.wrap());
    if let Some(error) = past.found.error() {
        shown = shown.push(bad(error.to_string()));
    }
    let dim = |said: &'a str| text(said).size(13).color(style::role(Role::Dim));
    match past.found.latest() {
        None => shown = shown.push(empty("reading…")),
        Some(read) if read.timeline.bars.is_empty() => {
            shown = shown.push(empty("no comment posted"));
        }
        Some(read) => {
            shown = shown
                .push(checked(read.checked.as_ref()))
                .push(rates::view(&read.tiles))
                .push(dim(
                    "the shares count only weeks old enough for a silence to mean something, and \
                     one of few comments is faint",
                ))
                .push(text("EVERY WEEK").size(13).font(style::BOLD))
                .push(dim(
                    "the comments posted on lines each week, split by the share of the \
                     outcome read of each",
                ))
                .push(weeks::view(&read.timeline))
                .push(text("BY AREA OF THE CODE").size(13).font(style::BOLD))
                .push(dim(
                    "each repository's areas (a file's folder cut to two levels), the one with \
                     the most comments acted on first; point at a strip for its counts",
                ))
                .push(areas::view(&read.table));
        }
    }
    shown.into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_reading_of_a_repository_the_page_left_is_dropped() {
        let mut page = Past::new(Some("acme/widget".to_owned()), vec![]);
        page.take(None, Ok(History::default()));
        assert!(page.found.latest().is_none());
        let read = History {
            repos: vec!["acme/gadget".to_owned(), "acme/widget".to_owned()],
            ..History::default()
        };
        page.take(Some("acme/widget"), Ok(read));
        assert!(page.found.latest().is_some());
        assert_eq!(page.repos, ["acme/gadget", "acme/widget"]);
    }
}

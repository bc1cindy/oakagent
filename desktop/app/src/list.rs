//! The full-list page: every row of one Now section, [`PER_PAGE`] at a time, opened from the
//! section's `+N`.

use std::ops::Range;

use iced::widget::{Column, button, row, text};
use iced::{Alignment, Element};
use oakdash_core::reviews::Queued;

use crate::ack_waits::{Party, Wait};
use crate::model::Dashboard;
use crate::requests::{Request, requests};
use crate::rows::{Line, line};
use crate::style::{self, Role};
use crate::view::{Sends, Tab};
use crate::widgets::{empty, lines};
use crate::{now, queue};

/// How many rows a page of a full list holds.
pub const PER_PAGE: usize = 50;

/// A list whose every row a full-list page shows.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ListKind {
    /// The pull requests that need a review.
    Queue,
    /// The fix requests.
    FixRequests,
    /// The unread mentions that ask for no fix.
    Mentions,
    /// The held ACKs the author acts on next.
    OnAuthor,
    /// The held ACKs only whoever runs oakagent ends.
    OnOperator,
}

impl ListKind {
    /// Returns the list's title.
    pub fn title(&self) -> &'static str {
        match self {
            Self::Queue => "Queue",
            Self::FixRequests => "Fix requests",
            Self::Mentions => "Mentions",
            Self::OnAuthor => "On the author",
            Self::OnOperator => "On you",
        }
    }

    /// Returns the party whose held ACKs the list shows, for a list of held ACKs.
    pub const fn party(&self) -> Option<Party> {
        match self {
            Self::OnAuthor => Some(Party::Author),
            Self::OnOperator => Some(Party::Operator),
            Self::Queue | Self::FixRequests | Self::Mentions => None,
        }
    }
}

/// The full-list page open: its list and the page shown.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Listing {
    /// The list shown.
    pub kind: ListKind,
    /// The page shown, from 0.
    pub page: usize,
}

/// Returns how many pages `total` rows fill, one at least.
pub const fn pages(total: usize) -> usize {
    if total == 0 {
        1
    } else {
        total.div_ceil(PER_PAGE)
    }
}

impl Listing {
    /// Returns the first page of `kind`.
    pub const fn new(kind: ListKind) -> Self {
        Self { kind, page: 0 }
    }

    /// Returns the page shown when the list holds `total` rows, the last one when it shrank.
    pub fn shown_page(&self, total: usize) -> usize {
        self.page.min(pages(total) - 1)
    }

    /// Returns the places of the rows on the page shown, out of `total`.
    pub fn range(&self, total: usize) -> Range<usize> {
        let start = self.shown_page(total) * PER_PAGE;
        start.min(total)..(start + PER_PAGE).min(total)
    }

    /// Shows `page`, the last one when the list holds fewer.
    pub fn turn(&mut self, page: usize, total: usize) {
        self.page = page.min(pages(total) - 1);
    }
}

/// Returns the pull requests that need a review.
fn needing(dashboard: &Dashboard) -> Vec<&Queued> {
    dashboard
        .reviews
        .latest()
        .map_or_else(Vec::new, |reviews| queue::needing(&reviews.queue))
}

/// Returns the fix requests.
fn asked(dashboard: &Dashboard) -> Vec<Request<'_>> {
    requests(dashboard.mentions.latest(), dashboard.fixes.latest())
}

/// Returns the held ACKs `kind` lists, none for a list of anything else.
fn held<'a>(dashboard: &'a Dashboard, kind: &ListKind) -> Vec<Wait<'a>> {
    kind.party()
        .map_or_else(Vec::new, |party| now::on(dashboard, party))
}

/// Returns how many rows `kind` holds.
pub fn total(dashboard: &Dashboard, kind: &ListKind) -> usize {
    match kind {
        ListKind::Queue => needing(dashboard).len(),
        ListKind::FixRequests => asked(dashboard).len(),
        ListKind::Mentions => now::unread(dashboard).len(),
        ListKind::OnAuthor | ListKind::OnOperator => held(dashboard, kind).len(),
    }
}

/// Returns the rows of `rows` on the page shown.
fn sliced<T>(rows: Vec<T>, listing: &Listing) -> Vec<T> {
    let range = listing.range(rows.len());
    rows.into_iter()
        .skip(range.start)
        .take(range.len())
        .collect()
}

/// Returns `found` as terse lines.
fn drawn<'a, M: Clone + 'a>(found: Vec<Line<M>>) -> Element<'a, M> {
    lines(found.into_iter().map(|found| line(found)))
}

/// Returns the rows of `listing` on the page shown, drawn as their section draws them.
fn body<'a, M: Clone + 'a>(
    dashboard: &'a Dashboard,
    listing: &'a Listing,
    sends: Sends<M>,
) -> Element<'a, M> {
    match &listing.kind {
        ListKind::Queue => drawn(now::queue_lines(
            &sliced(needing(dashboard), listing),
            sends,
        )),
        ListKind::FixRequests => drawn(
            sliced(asked(dashboard), listing)
                .iter()
                .map(|r| now::request_line(r, sends))
                .collect(),
        ),
        ListKind::Mentions => drawn(
            sliced(now::unread(dashboard), listing)
                .iter()
                .map(|m| now::mention_line(m, sends))
                .collect(),
        ),
        ListKind::OnAuthor | ListKind::OnOperator => drawn(
            sliced(held(dashboard, &listing.kind), listing)
                .iter()
                .map(|w| now::wait_line(w, sends))
                .collect(),
        ),
    }
}

/// Returns the buttons to the pages before and after the one `listing` shows of `total` rows,
/// with where it stands.
fn pager<'a, M: Clone + 'a>(
    listing: &Listing,
    total: usize,
    turn: fn(usize) -> M,
) -> Element<'a, M> {
    let shown = listing.shown_page(total);
    let last = pages(total) - 1;
    let step = |label: &'static str, to: Option<usize>| {
        let pressed = button(text(label).size(12))
            .padding([4, 10])
            .style(style::tab(false));
        match to {
            Some(to) => pressed.on_press(turn(to)),
            None => pressed,
        }
    };
    row![
        step("previous", shown.checked_sub(1)),
        text(format!("page {} of {}", shown + 1, last + 1))
            .size(12)
            .color(style::role(Role::Dim)),
        step("next", (shown < last).then_some(shown + 1)),
    ]
    .spacing(12)
    .align_y(Alignment::Center)
    .into()
}

/// Returns the full-list page of `listing`: a way back, its rows on the page shown, and a way to
/// the pages before and after.
pub fn page<'a, M: Clone + 'a>(
    dashboard: &'a Dashboard,
    listing: &'a Listing,
    sends: Sends<M>,
) -> Element<'a, M> {
    let total = total(dashboard, &listing.kind);
    let back = button(text("back").size(12))
        .padding([4, 10])
        .style(style::tab(false))
        .on_press((sends.show)(Tab::Now));
    let content = row![
        back,
        text(format!("{} · {total}", listing.kind.title()))
            .size(15)
            .font(style::BOLD),
    ]
    .spacing(16)
    .align_y(Alignment::Center);
    let rows = if total == 0 {
        empty("nothing to list")
    } else {
        body(dashboard, listing, sends)
    };
    let mut page = Column::new()
        .spacing(style::SPACING)
        .push(content)
        .push(rows);
    if pages(total) > 1 {
        page = page.push(pager(listing, total, sends.turn));
    }
    page.into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_full_list_pages_by_fifty_and_stays_on_its_last_page() {
        assert_eq!((pages(0), pages(50), pages(51), pages(120)), (1, 1, 2, 3));
        let mut listing = Listing::new(ListKind::Queue);
        assert_eq!(listing.range(120), 0..50);
        listing.turn(2, 120);
        assert_eq!(listing.range(120), 100..120);
        listing.turn(9, 120);
        assert_eq!(listing.page, 2);
        assert_eq!(listing.range(60), 50..60);
        assert_eq!(sliced((0..120).collect(), &listing).len(), 20);
    }

    #[test]
    fn each_list_counts_its_rows() {
        let mut dashboard = Dashboard::default();
        dashboard.reviews.take(Ok(serde_json::from_str(
            r#"{"schema_version": 1,
                "queue": [{"repo": "acme/widget", "number": 3, "reason": "reviewed"},
                          {"repo": "acme/widget", "number": 4, "reason": "new"}],
                "ack_waits": [{"repo": "acme/widget", "number": 5, "head": "a",
                               "reasons": ["1 review point open"],
                               "party": {"1 review point open": "author"}},
                              {"repo": "acme/widget", "number": 6, "head": "b",
                               "reasons": ["the bot opened this pull request"],
                               "party": {"the bot opened this pull request": "never"}}]}"#,
        )
        .unwrap()));
        dashboard.mentions.take(Ok(serde_json::from_str(
            r#"{"schema_version": 1, "mentions": [
                {"repo": "acme/widget", "number": 5, "url": "https://github.com/m", "read": false},
                {"repo": "acme/widget", "number": 6, "url": "https://github.com/r", "read": true}]}"#,
        )
        .unwrap()));
        let counted = |kind| total(&dashboard, &kind);
        assert_eq!(counted(ListKind::Queue), 1);
        assert_eq!(counted(ListKind::Mentions), 1);
        assert_eq!(counted(ListKind::OnAuthor), 1);
        assert_eq!(counted(ListKind::FixRequests), 0);
    }
}

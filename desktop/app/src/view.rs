//! The window: a one-line header above one page, each page drawn by its own module.

use std::time::Instant;

use iced::widget::{column, container, row, scrollable, text};
use iced::{Element, Fill};
use oakdash_core::PrNumber;

use crate::flow::Pick;
use crate::format::minutes;
use crate::header::header;
use crate::list::ListKind;
use crate::model::Dashboard;
use crate::side::{self, Side};
use crate::style::{self, Role};
use crate::widgets::empty;
use crate::{list, now, past, pull, summed, work};

/// The pages. Now, Summed, Past and Work open from the side column; Pull and List open from a
/// row, and Escape goes back to Now.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default)]
pub enum Tab {
    /// The tick, the jobs in flight, each service's work in the last hour, the queue and the
    /// writes to GitHub.
    #[default]
    Now,
    /// Where the findings of recent reviews went, opened from Now.
    Summed,
    /// The whole history of the comments posted, opened from Now.
    Past,
    /// How the work ran over recent days, opened from Now.
    Work,
    /// The pull request opened from a row.
    Pull,
    /// Every row of one list, opened from its section's `+N`.
    List,
}

/// The messages the window sends.
#[derive(Debug)]
pub struct Sends<M> {
    /// A tab was picked.
    pub show: fn(Tab) -> M,
    /// A pull request was clicked.
    pub open: fn(String, PrNumber) -> M,
    /// A link to GitHub was clicked.
    pub browse: fn(String) -> M,
    /// A change of identity was accepted, by its pull request and head.
    pub accept_identity: fn(String, PrNumber, Option<String>) -> M,
    /// The page was scrolled this far down.
    pub scrolled: fn(f32) -> M,
    /// A section's `+N` was clicked.
    pub see_all: fn(ListKind) -> M,
    /// A page of the full list was picked, from 0.
    pub turn: fn(usize) -> M,
    /// A drop or an outcome of a flow was clicked, or clicked again.
    pub pick: fn(Option<Pick>) -> M,
    /// The flows of a span of days and a repository, or all, were asked for.
    pub sum: fn(u32, Option<String>) -> M,
    /// The history of a repository, or all, was asked for.
    pub recall: fn(Option<String>) -> M,
    /// How the work ran over a span of days was asked for.
    pub operate: fn(u32) -> M,
    /// A page of the side column was picked.
    pub side: fn(Side) -> M,
}

impl<M> Clone for Sends<M> {
    fn clone(&self) -> Self {
        *self
    }
}

impl<M> Copy for Sends<M> {}

/// The id of the scrollable that holds a tab's page, so a tab can be put back where it was left.
pub const PAGE: &str = "page";

/// Returns the whole window for `tab`.
pub fn window<'a, M: Clone + 'a>(
    dashboard: &'a Dashboard,
    tab: Tab,
    sends: Sends<M>,
) -> Element<'a, M> {
    let body = match tab {
        Tab::Now => now::page(dashboard, sends),
        Tab::Pull => pull::page(dashboard, sends),
        Tab::Summed => summed::page(dashboard, sends),
        Tab::Work => work::page(dashboard, sends),
        Tab::Past => past::page(dashboard, sends),
        Tab::List => match &dashboard.listing {
            Some(listing) => list::page(dashboard, listing, sends),
            None => empty("no list opened"),
        },
    };
    let body = match read_at(dashboard, tab) {
        Some(at) => {
            let said = format!("read {} ago", minutes(at.elapsed().as_secs_f64()));
            let age = text(said).size(12).color(style::role(Role::Faint));
            column![age, body].spacing(style::SPACING).into()
        }
        None => body,
    };
    let body: Element<'a, M> = if dashboard.help {
        column![keys(), body].spacing(style::SPACING * 2.0).into()
    } else {
        body
    };
    let scrolled = sends.scrolled;
    let content = container(
        scrollable(container(body).padding(style::PADDING).width(Fill))
            .id(PAGE)
            .on_scroll(move |viewport| scrolled(viewport.absolute_offset().y)),
    )
    .width(Fill)
    .height(Fill)
    .style(style::frame);
    column![
        header(dashboard),
        row![side::view(tab, sends.side), content]
    ]
    .into()
}

/// Returns when `tab`'s page was read; `None` for one drawn from the poller's readings, whose age
/// the header shows, and before the page's first reading is back.
fn read_at(dashboard: &Dashboard, tab: Tab) -> Option<Instant> {
    match tab {
        Tab::Now | Tab::List => None,
        Tab::Pull => dashboard.pull.as_ref()?.read_at,
        Tab::Summed => dashboard.summed.as_ref()?.read_at,
        Tab::Past => dashboard.past.as_ref()?.read_at,
        Tab::Work => dashboard.work.as_ref()?.read_at,
    }
}

/// Returns the keyboard's shortcuts, shown above the page while `?` holds them open.
fn keys<'a, M: 'a>() -> Element<'a, M> {
    text("1–4  pages    Esc  back    ?  keys")
        .size(12)
        .font(style::MONO)
        .color(style::role(Role::Dim))
        .into()
}

#[cfg(test)]
mod tests {
    use oakdash_core::{Error, Operation};

    use super::*;
    use crate::work::Work;

    #[test]
    fn a_page_read_on_demand_has_an_age_once_a_reading_succeeds() {
        let mut dashboard = Dashboard::default();
        assert_eq!(read_at(&dashboard, Tab::Work), None);
        let mut work = Work::new(7);
        work.take(7, Err(Error::Unreachable("down".into())));
        dashboard.work = Some(work);
        assert_eq!(read_at(&dashboard, Tab::Work), None);
        if let Some(work) = &mut dashboard.work {
            work.take(7, Ok(Operation::default()));
        }
        assert!(read_at(&dashboard, Tab::Work).is_some());
        assert_eq!(read_at(&dashboard, Tab::Now), None);
    }
}

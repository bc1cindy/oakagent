//! The column of pages down the window's left side: one page for each question the dashboard
//! answers. A page opened from a row, a pull request's or a full list, is not in the column; the
//! column marks Now while one is open, since that is where it was opened from.

use iced::widget::{Column, Space, button, container, row, text};
use iced::{Alignment, Background, Element, Length, Theme};

use crate::model::Dashboard;
use crate::style;
use crate::view::Tab;

/// The pages in the column, from the top.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Side {
    /// What is happening now.
    Now,
    /// Where the findings went.
    Findings,
    /// What authors did with the comments.
    Outcomes,
    /// How the work ran.
    Operation,
}

/// The pages in the column's order, which is also the order of the keys `1` to `4`.
pub const ALL: [Side; 4] = [Side::Now, Side::Findings, Side::Outcomes, Side::Operation];

/// The effect of opening a page of the column.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Go {
    /// Shows a tab already read, as it was left.
    Show(Tab),
    /// Reads where the findings went over these days and this repository, or all.
    Sum(u32, Option<String>),
    /// Reads the history of this repository, or all.
    Recall(Option<String>),
    /// Reads how the work ran over these days.
    Operate(u32),
}

impl Side {
    /// Returns the page's name in the column.
    pub const fn name(self) -> &'static str {
        match self {
            Self::Now => "Now",
            Self::Findings => "Findings",
            Self::Outcomes => "Outcomes",
            Self::Operation => "Operation",
        }
    }

    /// Returns the page of the column that `tab` belongs to.
    pub const fn of_tab(tab: Tab) -> Self {
        match tab {
            Tab::Now | Tab::Pull | Tab::List => Self::Now,
            Tab::Summed => Self::Findings,
            Tab::Past => Self::Outcomes,
            Tab::Work => Self::Operation,
        }
    }

    /// Returns the effect of opening the page: show it as it was left, or read it the first time.
    pub fn go(self, dashboard: &Dashboard) -> Go {
        match self {
            Self::Now => Go::Show(Tab::Now),
            Self::Findings if dashboard.summed.is_some() => Go::Show(Tab::Summed),
            Self::Findings => Go::Sum(7, None),
            Self::Outcomes if dashboard.past.is_some() => Go::Show(Tab::Past),
            Self::Outcomes => Go::Recall(None),
            Self::Operation if dashboard.work.is_some() => Go::Show(Tab::Work),
            Self::Operation => Go::Operate(7),
        }
    }
}

/// The column's width.
const WIDE: f32 = 120.0;

/// Returns the column, the page `tab` belongs to marked by a bar at its left.
pub fn view<'a, M: Clone + 'a>(tab: Tab, open: fn(Side) -> M) -> Element<'a, M> {
    let on = Side::of_tab(tab);
    let mut shown = Column::new().spacing(2).padding([style::PADDING, 0.0]);
    for side in ALL {
        let active = side == on;
        let bar = container(Space::new().width(2).height(18)).style(move |_theme: &Theme| {
            container::Style {
                background: active.then_some(Background::Color(style::accent())),
                ..container::Style::default()
            }
        });
        let name = button(text(side.name()).size(13))
            .padding([3, 10])
            .width(Length::Fill)
            .style(style::side(active))
            .on_press(open(side));
        shown = shown.push(row![bar, name].align_y(Alignment::Center));
    }
    container(shown).width(WIDE).height(Length::Fill).into()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::past::Past;
    use crate::summed::Summed;
    use crate::work::Work;

    #[test]
    fn a_page_opened_from_a_row_is_marked_as_now() {
        assert_eq!(Side::of_tab(Tab::Pull), Side::Now);
        assert_eq!(Side::of_tab(Tab::List), Side::Now);
        assert_eq!(Side::of_tab(Tab::Summed), Side::Findings);
        assert_eq!(Side::of_tab(Tab::Past), Side::Outcomes);
        assert_eq!(Side::of_tab(Tab::Work), Side::Operation);
    }

    #[test]
    fn a_page_is_read_the_first_time_and_shown_as_left_after() {
        let mut dashboard = Dashboard::default();
        assert_eq!(Side::Findings.go(&dashboard), Go::Sum(7, None));
        assert_eq!(Side::Outcomes.go(&dashboard), Go::Recall(None));
        assert_eq!(Side::Operation.go(&dashboard), Go::Operate(7));
        dashboard.summed = Some(Summed::new(30, Some("acme/widget".to_owned()), vec![]));
        dashboard.past = Some(Past::new(None, vec![]));
        dashboard.work = Some(Work::new(1));
        assert_eq!(Side::Findings.go(&dashboard), Go::Show(Tab::Summed));
        assert_eq!(Side::Outcomes.go(&dashboard), Go::Show(Tab::Past));
        assert_eq!(Side::Operation.go(&dashboard), Go::Show(Tab::Work));
        assert_eq!(Side::Now.go(&dashboard), Go::Show(Tab::Now));
    }
}

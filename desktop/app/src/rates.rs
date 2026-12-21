//! The shares of the comments that authors acted on, answered or left, counted only over weeks
//! old enough for a silence to mean something, each beside its counts.

use iced::Element;
use iced::widget::{column, row, text};
use oakdash_core::History;

use crate::style::{self, Role};

/// The outcomes in which the author acted on a comment.
pub const ACTED: [&str; 2] = ["resolved", "ack"];
/// The outcomes in which the author answered a comment, acting on it or turning it down.
pub const ANSWERED: [&str; 3] = ["resolved", "ack", "pushback"];
/// The outcomes in which nobody answered a comment.
pub const SILENT: [&str; 2] = ["stale-unanswered", "no-signal"];

/// `k` of `n`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Rate {
    /// The comments counted.
    pub k: usize,
    /// The comments counted among.
    pub n: usize,
}

/// The page's headline shares.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Tiles {
    /// Every comment posted, in any week.
    pub posted: u32,
    /// The comments the author acted on, of those posted in old enough weeks.
    pub acted: Rate,
    /// The comments the author acted on, of those the author answered.
    pub of_answered: Rate,
    /// The comments nobody answered, of those posted in old enough weeks.
    pub silent: Rate,
}

/// Returns the headline shares of `history`.
pub fn of_history(history: &History) -> Tiles {
    let old = history.weeks.iter().filter(|week| !week.young);
    let sum = |names: &[&str]| -> u32 {
        old.clone()
            .flat_map(|week| names.iter().filter_map(|name| week.outcomes.get(*name)))
            .sum()
    };
    let count = |n: u32| usize::try_from(n).unwrap_or(usize::MAX);
    let rate = |k: u32, n: u32| Rate {
        k: count(k),
        n: count(n),
    };
    let mature = old.clone().map(|week| week.posted).sum();
    let acted = sum(&ACTED);
    Tiles {
        posted: history.weeks.iter().map(|week| week.posted).sum(),
        acted: rate(acted, mature),
        of_answered: rate(acted, sum(&ANSWERED)),
        silent: rate(sum(&SILENT), mature),
    }
}

/// The fewest comments a share is counted among before it is shown at full strength. Below it the
/// share alone misleads.
pub const FEW: usize = 10;

/// Returns `role` for a share counted among `n`, or [`Role::Faint`] when `n` is under [`FEW`].
pub fn ink(n: usize, role: Role) -> Role {
    if n < FEW { Role::Faint } else { role }
}

/// Returns `k` of `n` as a percentage, or `None` when `n` is 0 or `k` exceeds it.
#[expect(
    clippy::cast_precision_loss,
    reason = "counts are far below where an f64 loses whole numbers"
)]
pub fn share(k: usize, n: usize) -> Option<f64> {
    (n > 0 && k <= n).then(|| k as f64 / n as f64 * 100.0)
}

/// Returns `k` of `n` as a whole percentage followed by the counts, or `–` when there is no share.
pub fn said(k: usize, n: usize) -> String {
    share(k, n).map_or_else(|| "–".to_owned(), |share| format!("{share:.0}% ({k}/{n})"))
}

/// The width of a tile.
const TILE: f32 = 200.0;

/// Returns the tiles side by side: the comments posted, then each share with its counts under it.
pub fn view<'a, M: 'a>(tiles: &Tiles) -> Element<'a, M> {
    let posted = column![
        text("posted").size(11).color(style::role(Role::Dim)),
        text(tiles.posted.to_string()).size(24).font(style::BOLD),
        text("comments, every week")
            .size(11)
            .font(style::MONO)
            .color(style::role(Role::Faint)),
    ]
    .spacing(2)
    .width(TILE);
    row![
        posted,
        tile("acted on, of posted", tiles.acted),
        tile("acted on, of answered", tiles.of_answered),
        tile("unanswered, of posted", tiles.silent),
    ]
    .spacing(style::SPACING * 2.0)
    .into()
}

/// Returns one share's tile.
fn tile<'a, M: 'a>(name: &'a str, rate: Rate) -> Element<'a, M> {
    let big = share(rate.k, rate.n).map_or_else(|| "–".to_owned(), |share| format!("{share:.0}%"));
    column![
        text(name).size(11).color(style::role(Role::Dim)),
        text(big)
            .size(24)
            .font(style::BOLD)
            .color(style::role(ink(rate.n, Role::Text))),
        text(format!("{} of {}", rate.k, rate.n))
            .size(11)
            .font(style::MONO)
            .color(style::role(Role::Faint)),
    ]
    .spacing(2)
    .width(TILE)
    .into()
}

#[cfg(test)]
mod tests {
    use super::*;
    use oakdash_core::history::Week;

    fn week(posted: u32, young: bool, outcomes: &[(&str, u32)]) -> Week {
        Week {
            week: "2026-11-30".to_owned(),
            posted,
            outcomes: outcomes.iter().map(|&(o, n)| (o.to_owned(), n)).collect(),
            young,
        }
    }

    #[test]
    fn the_shares_leave_out_weeks_too_young_for_silence_to_count() {
        let history = History {
            weeks: vec![
                week(
                    10,
                    false,
                    &[
                        ("resolved", 2),
                        ("ack", 1),
                        ("pushback", 1),
                        ("no-signal", 5),
                        ("ignored", 1),
                    ],
                ),
                week(4, true, &[("resolved", 4)]),
            ],
            ..History::default()
        };

        let tiles = of_history(&history);

        assert_eq!(tiles.posted, 14);
        assert_eq!((tiles.acted.k, tiles.acted.n), (3, 10));
        assert_eq!((tiles.of_answered.k, tiles.of_answered.n), (3, 4));
        assert_eq!((tiles.silent.k, tiles.silent.n), (5, 10));
    }

    #[test]
    fn no_old_week_gives_no_share() {
        let history = History {
            weeks: vec![week(4, true, &[("resolved", 4)])],
            ..History::default()
        };

        let tiles = of_history(&history);

        assert_eq!(share(tiles.acted.k, tiles.acted.n), None);
        assert_eq!((tiles.of_answered.k, tiles.of_answered.n), (0, 0));
    }

    #[test]
    fn a_share_is_said_with_its_counts() {
        assert_eq!(said(3, 7), "43% (3/7)");
        assert_eq!(said(2, 1), "–");
        assert_eq!(said(0, 0), "–");
    }

    #[test]
    fn a_share_of_fewer_than_ten_recedes() {
        assert_eq!(ink(9, Role::Text), Role::Faint);
        assert_eq!(ink(10, Role::Text), Role::Text);
        assert_eq!(ink(0, Role::Dim), Role::Faint);
    }
}

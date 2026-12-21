//! The band of what became, in the merged code, of the comments on merged pull requests.

use iced::widget::{Column, Row, button, canvas, column, row, text};
use iced::{Color, Element, Length};
use oakdash_core::runs::{Landed, Merged};

use crate::draw::{self, Strip};
use crate::flow::Pick;
use crate::style::{self, Role};
use crate::view::Sends;
use crate::widgets::keyed;

/// The band as drawn.
#[derive(Debug, Clone)]
pub struct Band {
    /// The comments by fate.
    pub merged: Merged,
    /// Each fate with its count, as the strip draws them.
    parts: Vec<(String, usize)>,
}

impl From<&Merged> for Band {
    fn from(merged: &Merged) -> Self {
        Self {
            merged: merged.clone(),
            parts: merged
                .fates
                .iter()
                .map(|fate| (fate.fate.clone(), fate.count))
                .collect(),
        }
    }
}

/// Returns the color of a fate, that of the outcome closest to it.
fn color(fate: &str) -> Color {
    style::outcome(match fate {
        "fixed" => "resolved",
        "declined" => "pushback",
        "present" => "stale-unanswered",
        "unsure" => "in-review-body",
        _ => "no-signal",
    })
}

/// Returns the words a fate is shown in.
fn named(fate: &str) -> &str {
    match fate {
        "fixed" => "fixed",
        "declined" => "turned down",
        "present" => "still there",
        "unsure" => "can't tell",
        "unread" => "not read yet",
        _ => fate,
    }
}

/// Returns the sentence that says which comments the band counts.
fn counted(merged: &Merged) -> String {
    let more = match merged.elsewhere {
        0 => String::new(),
        n => format!("; {n} more on pull requests not merged"),
    };
    format!(
        "{} comments on {} merged pull requests{more}",
        merged.comments, merged.pulls
    )
}

/// Returns a comment as a link to it on GitHub, over the line of the merged code that shows its
/// fate.
fn listed<'a, M: Clone + 'a>(comment: &'a Landed, browse: fn(String) -> M) -> Element<'a, M> {
    let title = button(text(&comment.title).size(13))
        .padding(0)
        .style(style::link)
        .on_press_maybe(comment.url.clone().map(browse));
    let mut shown = column![title];
    if let (Some(evidence), Some(commit)) = (&comment.evidence, &comment.commit) {
        let short = commit.get(..7).unwrap_or(commit);
        shown = shown.push(
            text(format!("{evidence} at {short}"))
                .size(11)
                .font(style::MONO)
                .color(style::role(Role::Faint)),
        );
    }
    shown.into()
}

/// Returns the band: the comments counted, each fate's share, and the comments of the fate
/// `picked`.
pub fn view<'a, M: Clone + 'a>(
    band: &'a Band,
    picked: Option<Pick>,
    sends: Sends<M>,
) -> Element<'a, M> {
    let merged = &band.merged;
    let dim = |said: String| text(said).size(13).color(style::role(Role::Dim));
    let mut shown = Column::new()
        .spacing(style::SPACING)
        .push(text("IN THE MERGED CODE").size(13).font(style::BOLD))
        .push(dim(counted(merged)));
    if merged.comments == 0 {
        return shown.into();
    }
    let strip = canvas(Strip {
        parts: &band.parts,
        paint: color,
    });
    let mut keys = Row::new().spacing(style::SPACING * 2.0);
    for (place, fate) in merged.fates.iter().enumerate() {
        let pick = Pick::Merged(place);
        let next = (picked != Some(pick)).then_some(pick);
        let said = format!("{} {}", fate.count, named(&fate.fate));
        keys = keys.push(
            button(keyed(said, color(&fate.fate)))
                .padding([3, 6])
                .style(style::tab(next.is_none()))
                .on_press((sends.pick)(next)),
        );
    }
    shown = shown
        .push(strip.width(Length::Fill).height(draw::STRIP))
        .push(row![keys.wrap()])
        .push(dim(
            "fixed and still there: two models agree, reading the merged commit without the replies".to_owned(),
        ));
    if let Some(Pick::Merged(place)) = picked
        && let Some(fate) = merged.fates.get(place)
    {
        for comment in &fate.comments {
            shown = shown.push(listed(comment, sends.browse));
        }
    }
    shown.into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_band_says_how_many_comments_it_leaves_out() {
        let merged = Merged {
            pulls: 23,
            comments: 105,
            elsewhere: 417,
            fates: vec![],
        };
        assert_eq!(
            counted(&merged),
            "105 comments on 23 merged pull requests; 417 more on pull requests not merged"
        );
    }

    #[test]
    fn each_fate_has_a_color_of_its_own() {
        let fates = ["fixed", "declined", "present", "unsure", "unread"].map(color);
        for (at, one) in fates.iter().enumerate() {
            assert!(!fates[at + 1..].contains(one));
        }
    }
}

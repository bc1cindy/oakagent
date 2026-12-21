//! The pieces the pages are built from: a titled panel, a badge, rows told apart by hairlines,
//! and a note for an empty place.

use iced::widget::text::Wrapping;
use iced::widget::{Button, Column, button, column, container, row, text};
use iced::{Color, Element, Fill};
use oakdash_core::history::Checked;

use crate::style::{self, Role, Tone};

/// Returns a panel: `title`, an optional one-line `hint` under it, and `content` on a rounded
/// surface.
pub fn panel<'a, M: 'a>(
    title: &'a str,
    hint: Option<&'a str>,
    content: impl Into<Element<'a, M>>,
) -> Element<'a, M> {
    let mut top = column![
        text(title)
            .font(style::BOLD)
            .size(14)
            .color(style::role(Role::Text))
    ]
    .spacing(2);
    if let Some(hint) = hint {
        top = top.push(text(hint).size(12).color(style::role(Role::Faint)));
    }
    column![
        top,
        container(content)
            .padding(style::PADDING)
            .width(Fill)
            .style(style::panel)
    ]
    .spacing(8)
    .width(Fill)
    .into()
}

/// Returns a short note centred in its place, for a page with nothing to show yet.
pub fn empty<'a, M: 'a>(said: impl AsRef<str>) -> Element<'a, M> {
    container(
        text(said.as_ref().to_owned())
            .size(13)
            .color(style::role(Role::Faint)),
    )
    .center_x(Fill)
    .padding(style::PADDING)
    .into()
}

/// Returns `said` as a badge: small text in `tone` inside an outline of the same tone.
pub fn badge<'a, M: 'a>(said: impl AsRef<str>, tone: Tone) -> Element<'a, M> {
    container(
        text(said.as_ref().to_owned())
            .size(11)
            .font(style::BOLD)
            .wrapping(Wrapping::None),
    )
    .padding([1, 6])
    .style(style::badge(tone))
    .into()
}

/// Returns a button that picks one of a few values, marked while it is `on`.
pub fn choice<'a, M: Clone + 'a>(said: String, on: bool, message: M) -> Button<'a, M> {
    button(text(said).size(13))
        .padding([3, 10])
        .style(style::tab(on))
        .on_press(message)
}

/// Returns `said` in the text's grey after a square of `color`, the color that stands for it in a
/// drawing; the text keeps its grey, so it reads on any color.
pub fn keyed<'a, M: 'a>(said: impl AsRef<str>, color: Color) -> Element<'a, M> {
    row![
        text("■").size(11).color(color),
        text(said.as_ref().to_owned())
            .size(11)
            .font(style::BOLD)
            .color(style::role(Role::Dim))
            .wrapping(Wrapping::None),
    ]
    .spacing(4)
    .align_y(iced::Alignment::Center)
    .into()
}

/// Returns `rows` one under another with a hairline between each two.
pub fn lines<'a, M: 'a>(rows: impl IntoIterator<Item = Element<'a, M>>) -> Element<'a, M> {
    let mut list = Column::new();
    for (index, row) in rows.into_iter().enumerate() {
        if index > 0 {
            list = list.push(
                container(text(""))
                    .width(Fill)
                    .height(1)
                    .style(style::hairline),
            );
        }
        list = list.push(row);
    }
    list.into()
}

/// Returns `said` in the tone of a failure, for an error above a page.
pub fn bad<'a, M>(said: impl text::IntoFragment<'a>) -> Element<'a, M> {
    text(said).color(style::color(Tone::Bad)).into()
}

/// Returns what the last check of the records against GitHub found, and in which tone: an old check
/// vouches for nothing, so it reads as a difference does.
fn vouched(checked: Option<&Checked>) -> (String, Tone) {
    let Some(checked) = checked else {
        return ("not checked against GitHub yet".to_owned(), Tone::Quiet);
    };
    let at = checked
        .at
        .get(..16)
        .unwrap_or(&checked.at)
        .replace('T', " ");
    let (of, days) = (checked.comments, checked.days);
    if checked.differ > 0 {
        let said = format!(
            "{} of {of} comments differ from GitHub, checked {at} UTC",
            checked.differ
        );
        (said, Tone::Bad)
    } else if checked.stale {
        (
            format!("not checked against GitHub since {at} UTC"),
            Tone::Bad,
        )
    } else {
        let said = format!(
            "matches GitHub: {of} comments of {days} days and their replies, checked {at} UTC"
        );
        (said, Tone::Good)
    }
}

/// Returns the line that says whether the counts shown were checked against GitHub.
pub fn checked<'a, M: 'a>(checked: Option<&Checked>) -> Element<'a, M> {
    let (said, tone) = vouched(checked);
    text(said).size(13).color(style::color(tone)).into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_recent_check_without_differences_vouches_for_the_counts() {
        let fresh = Checked {
            at: "2026-12-20T12:00:00+00:00".to_owned(),
            days: 30,
            comments: 522,
            differ: 0,
            stale: false,
        };
        assert_eq!(
            vouched(Some(&fresh)).0,
            "matches GitHub: 522 comments of 30 days and their replies, checked 2026-12-20 12:00 UTC"
        );
        let old = Checked {
            stale: true,
            ..fresh.clone()
        };
        let off = Checked { differ: 2, ..fresh };
        for found in [&old, &off] {
            assert_eq!(vouched(Some(found)).1, Tone::Bad);
        }
        assert_eq!(vouched(None).1, Tone::Quiet);
    }
}

//! The terse lines and sections the pages are built from: one line per
//! item, a place, a short state and an aside, under a small heading.

use iced::widget::text::Wrapping;
use iced::widget::{Column, Text, button, column, container, row, text};
use iced::{Alignment, Color, Element, Fill, Length, alignment};
use oakdash_core::PrNumber;

use crate::fit;
use crate::style::{self, Role, Tone};
use crate::widgets::lines;

/// The width of a line's place, and the monospaced characters that fit in it.
const PLACE: f32 = 190.0;
const PLACE_CHARS: usize = 23;
/// The width of a line's state, and the characters of the proportional font that fit in it.
const WHAT: f32 = 230.0;
const WHAT_CHARS: usize = 32;
/// The characters of an aside kept before it is cut; the column clips whatever still overruns.
const ASIDE_CHARS: usize = 90;

/// One line's parts.
#[derive(Debug, Clone)]
pub struct Line<M> {
    /// Where the item is, such as `widget#12`.
    pub place: String,
    /// Its state, in `tone`.
    pub what: String,
    /// The tone of `what`; `None` draws it plain.
    pub tone: Option<Tone>,
    /// A faint aside after the state, such as an author or a time.
    pub aside: String,
    /// Sent when the line is clicked.
    pub open: Option<M>,
    /// Sent when the state is clicked, for a state that links elsewhere.
    pub link: Option<M>,
    /// Whether the whole line is dimmed.
    pub dim: bool,
}

impl<M> Line<M> {
    /// Returns a line of `place` and `what`, with nothing else.
    pub fn new(place: impl Into<String>, what: impl Into<String>) -> Self {
        Self {
            place: place.into(),
            what: what.into(),
            tone: None,
            aside: String::new(),
            open: None,
            link: None,
            dim: false,
        }
    }
}

/// Returns a pull request's place as a line shows it: the repository without its owner, as
/// `widget#12`, or `-` for a part oakagent left out.
pub fn place(repo: Option<&str>, number: Option<PrNumber>) -> String {
    let repo = repo.map_or("-", |repo| repo.rsplit('/').next().unwrap_or(repo));
    match number {
        Some(number) => format!("{repo}{number}"),
        None => repo.to_owned(),
    }
}

/// Returns `line` drawn on one row.
pub fn line<'a, M: Clone + 'a>(line: Line<M>) -> Element<'a, M> {
    let faint = |role| {
        if line.dim {
            style::role(Role::Ghost)
        } else {
            style::role(role)
        }
    };
    let ink = match line.tone {
        Some(tone) if !line.dim => style::color(tone),
        _ => faint(Role::Text),
    };
    let what = text(fit::clipped(&line.what, WHAT_CHARS))
        .size(13)
        .wrapping(Wrapping::None)
        .color(ink);
    let what: Element<'a, M> = match line.link {
        Some(target) => button(what)
            .padding(0)
            .style(style::link)
            .on_press(target)
            .into(),
        None => what.into(),
    };
    let place = text(fit::middle(&line.place, PLACE_CHARS))
        .size(13)
        .font(style::MONO)
        .wrapping(Wrapping::None)
        .color(faint(Role::Text));
    let aside = text(fit::clipped(&line.aside, ASIDE_CHARS))
        .size(12)
        .wrapping(Wrapping::None)
        .color(faint(Role::Faint));
    let content = row![
        column_of(place, Length::Fixed(PLACE)),
        column_of(what, Length::Fixed(WHAT)),
        column_of(aside, Fill),
    ]
    .spacing(16)
    .padding([5, 10])
    .align_y(Alignment::Center);
    match line.open {
        Some(open) => button(content)
            .padding(0)
            .width(Fill)
            .style(style::row)
            .on_press(open)
            .into(),
        None => content.into(),
    }
}

/// Returns `content` in a column `width` wide that clips whatever overruns it, so no part of a
/// line draws over the next.
fn column_of<'a, M: 'a>(content: impl Into<Element<'a, M>>, width: Length) -> Element<'a, M> {
    container(content).width(width).clip(true).into()
}

/// Returns a section: a small heading with `count` after it and `note` faint beside it, its
/// lines, and a `+N` line sending `more` for the lines left out.
pub fn section<'a, M: Clone + 'a>(
    title: &str,
    count: Option<usize>,
    note: Option<String>,
    shown: Vec<Element<'a, M>>,
    more: Option<(usize, M)>,
) -> Element<'a, M> {
    let heading = match count {
        Some(count) => format!("{title} ({count})"),
        None => title.to_owned(),
    };
    let mut top = row![
        text(heading)
            .size(11)
            .font(style::BOLD)
            .color(style::role(Role::Faint))
    ]
    .spacing(12)
    .align_y(Alignment::Center);
    if let Some(note) = note {
        top = top.push(text(note).size(11).color(style::color(Tone::Busy)));
    }
    let mut body = Column::new().push(lines(shown));
    if let Some((left, more)) = more {
        body = body.push(
            button(
                text(format!("… +{left}"))
                    .size(12)
                    .color(style::role(Role::Dim)),
            )
            .padding([4, 10])
            .style(style::row)
            .on_press(more),
        );
    }
    column![top, body].spacing(4).into()
}

/// Returns `said` as a table's number cell: monospaced, in `color`, right-aligned in a column
/// `width` wide.
pub fn number<'a>(said: String, width: f32, color: Color) -> Text<'a> {
    text(said)
        .size(12)
        .font(style::MONO)
        .color(color)
        .width(width)
        .align_x(alignment::Horizontal::Right)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_place_drops_the_owner() {
        assert_eq!(place(Some("acme/widget"), Some(PrNumber(12))), "widget#12");
        assert_eq!(place(None, None), "-");
    }

    #[test]
    fn a_long_place_keeps_its_number_within_its_column() {
        let long = place(
            Some("acme/post-range-diff-comment-extra"),
            Some(PrNumber(23)),
        );
        let fitted = fit::middle(&long, PLACE_CHARS);
        assert_eq!(fitted.chars().count(), PLACE_CHARS);
        assert!(fitted.ends_with("#23"));
    }
}

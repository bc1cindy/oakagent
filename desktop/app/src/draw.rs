//! The pieces the drawings share: the gap between stacked parts, faded colors, the bar under the
//! cursor and a strip of shares. Each drawing's geometry is a
//! plain function, so a test checks where the parts land without a renderer.

use std::collections::BTreeMap;

use iced::widget::canvas::{self, Frame, Geometry, Text};
use iced::widget::text::Alignment;
use iced::{Color, Point, Rectangle, Renderer, Size, Theme, alignment, mouse};

use crate::style;

/// The space left between two stacked parts of a bar, so each reads apart.
pub const GAP: f32 = 2.0;

/// The narrowest a part with a count is drawn, so a tiny share still shows.
const SLIVER: f32 = 0.5;

/// Returns `color` with `alpha`.
pub const fn faded(color: Color, alpha: f32) -> Color {
    Color { a: alpha, ..color }
}

/// Returns the bar a cursor at `x` is over, in a drawing `width` wide of `count` bars.
#[expect(
    clippy::cast_precision_loss,
    clippy::cast_possible_truncation,
    clippy::cast_sign_loss,
    reason = "a column index is small and checked against `count` before it is used"
)]
pub fn under(x: f32, width: f32, count: usize) -> Option<usize> {
    if count == 0 || x < 0.0 || x >= width {
        return None;
    }
    let at = (x / (width / count as f32)) as usize;
    (at < count).then_some(at)
}

/// Returns `said` as a drawing's text at `at`, aligned by `align`.
pub fn label(said: &str, at: Point, align: Alignment, color: Color) -> Text {
    Text {
        content: said.to_owned(),
        position: at,
        color,
        size: 11.0.into(),
        font: style::MONO,
        align_x: align,
        align_y: alignment::Vertical::Center,
        ..Text::default()
    }
}

/// Writes `said` at `at`, aligned by `align`.
pub fn write(frame: &mut Frame, said: &str, at: Point, align: Alignment, color: Color) {
    frame.fill_text(label(said, at, align, color));
}

/// Returns `counts` with the names in `order` first, in that order, then any other.
pub fn ordered<N>(counts: &BTreeMap<String, N>, order: &[&str]) -> Vec<(String, usize)>
where
    N: Copy + TryInto<usize>,
{
    let known = order.iter().filter_map(|&name| counts.get_key_value(name));
    let other = counts
        .iter()
        .filter(|(name, _)| !order.contains(&name.as_str()));
    known
        .chain(other)
        .map(|(name, n)| (name.clone(), (*n).try_into().unwrap_or(usize::MAX)))
        .collect()
}

/// A strip's height.
pub const STRIP: f32 = 12.0;

/// Returns where each of `counts` is drawn across `width`, as its left edge and its drawn width:
/// side by side, each as wide as its share of the sum less [`GAP`], and never under [`SLIVER`].
#[expect(
    clippy::cast_precision_loss,
    reason = "counts of comments are far below where an f32 loses whole numbers"
)]
pub fn spans(counts: &[usize], width: f32) -> Vec<(f32, f32)> {
    let whole = counts.iter().sum::<usize>().max(1) as f32;
    let mut x = 0.0;
    counts
        .iter()
        .map(|&n| {
            let wide = n as f32 / whole * width;
            let span = (x, (wide - GAP).max(SLIVER));
            x += wide;
            span
        })
        .collect()
}

/// Draws one line's strip: its parts side by side, each as wide as its share, in the color `paint`
/// gives its name.
pub struct Strip<'a> {
    /// The parts, each with its name and count.
    pub parts: &'a [(String, usize)],
    /// The color of each part's name.
    pub paint: fn(&str) -> Color,
}

impl<M> canvas::Program<M> for Strip<'_> {
    type State = ();

    fn draw(
        &self,
        (): &(),
        renderer: &Renderer,
        _theme: &Theme,
        bounds: Rectangle,
        _cursor: mouse::Cursor,
    ) -> Vec<Geometry> {
        let mut frame = Frame::new(renderer, bounds.size());
        let counts: Vec<usize> = self.parts.iter().map(|(_, n)| *n).collect();
        for ((name, _), (x, wide)) in self.parts.iter().zip(spans(&counts, bounds.width)) {
            frame.fill_rectangle(
                Point::new(x, 0.0),
                Size::new(wide, bounds.height),
                (self.paint)(name),
            );
        }
        vec![frame.into_geometry()]
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_cursor_is_over_the_bar_whose_column_holds_it() {
        assert_eq!(under(5.0, 100.0, 4), Some(0));
        assert_eq!(under(99.0, 100.0, 4), Some(3));
        assert_eq!(under(150.0, 100.0, 4), None);
        assert_eq!(under(5.0, 100.0, 0), None);
    }

    #[test]
    fn a_strip_lays_its_parts_side_by_side_by_share_with_a_gap() {
        assert_eq!(
            spans(&[1, 3], 100.0),
            [(0.0, 25.0 - GAP), (25.0, 75.0 - GAP)]
        );
        assert_eq!(spans(&[0, 1], 100.0), [(0.0, SLIVER), (0.0, 100.0 - GAP)]);
        assert_eq!(spans(&[0], 100.0), [(0.0, SLIVER)]);
    }
}

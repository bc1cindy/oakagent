//! The oak's wordmark, the trunk as its "O", drawn from the logo's own file.

use std::sync::LazyLock;

use iced::widget::svg;
use iced::{Element, Length};

/// The wordmark's handle, made once instead of hashing the file's bytes again each frame.
static WORDMARK: LazyLock<svg::Handle> =
    LazyLock::new(|| svg::Handle::from_memory(include_bytes!("../assets/oak.svg")));
/// The wordmark's height in the header, and its width at the file's proportions.
const HEIGHT: f32 = 30.0;
const WIDTH: f32 = HEIGHT * 394.61 / 225.58;

/// Returns the wordmark, drawn at the left of the header.
pub fn brand<'a, M: 'a>() -> Element<'a, M> {
    svg(WORDMARK.clone())
        .width(Length::Fixed(WIDTH))
        .height(Length::Fixed(HEIGHT))
        .into()
}

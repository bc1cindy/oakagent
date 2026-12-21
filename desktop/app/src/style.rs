//! The look of the window: near-black surfaces one step lighter than the background instead of
//! borders, the oak's green only in details, a sans font for the interface and a monospaced one
//! for data, and color only where it carries a state. No other module picks a color, a font or a border.

use iced::border::Radius;
use iced::font::{Family, Weight};
use iced::theme::Palette;
use iced::widget::{button, container, text_input};
use iced::{Background, Border, Color, Font, Theme};

/// The interface font's regular weight, embedded in the binary.
pub const SANS_BYTES: &[u8] = include_bytes!("../assets/fonts/IBMPlexSans-Regular.ttf");
/// The interface font's semibold weight.
pub const SANS_SEMI_BYTES: &[u8] = include_bytes!("../assets/fonts/IBMPlexSans-SemiBold.ttf");
/// The data font's regular weight.
pub const MONO_BYTES: &[u8] = include_bytes!("../assets/fonts/JetBrainsMono-Regular.ttf");
/// The data font's bold weight.
pub const MONO_BOLD_BYTES: &[u8] = include_bytes!("../assets/fonts/JetBrainsMono-Bold.ttf");

/// Labels, titles and prose.
pub const SANS: Font = Font {
    family: Family::Name("IBM Plex Sans"),
    ..Font::DEFAULT
};
/// Titles and the values that lead.
pub const BOLD: Font = Font {
    weight: Weight::Semibold,
    ..SANS
};
/// Numbers, hashes, stage names and logs, which line up in columns.
pub const MONO: Font = Font {
    family: Family::Name("JetBrains Mono"),
    ..Font::DEFAULT
};

const fn rgb(r: u8, g: u8, b: u8) -> Color {
    Color::from_rgb8(r, g, b)
}

const BG: Color = rgb(0x0b, 0x10, 0x0e);
const SURFACE: Color = rgb(0x12, 0x1a, 0x16);
const RAISED: Color = rgb(0x1a, 0x26, 0x20);
/// The brand's green, lightened for a line that has to show.
const GREEN_LIT: Color = rgb(0x2f, 0x5a, 0x44);
/// The bark.
const TEXT: Color = rgb(0xd3, 0xdc, 0xd6);
/// The text a quarter, a third and half of the way to the window.
const DIM: Color = rgb(0xa1, 0xa9, 0xa4);
const FAINT: Color = rgb(0x8d, 0x95, 0x90);
const GHOST: Color = rgb(0x65, 0x6c, 0x68);
/// The hairline, opaque.
const RULE: Color = rgb(0x26, 0x2e, 0x2a);
/// The gold ring.
const ACCENT: Color = rgb(0xe0, 0xb2, 0x5a);

/// The space between parts of a panel, and between the panels of a column (twice this).
pub const SPACING: f32 = 12.0;
/// The space inside a panel.
pub const PADDING: f32 = 16.0;
/// The corner radius of a surface.
pub const RADIUS: f32 = 6.0;

/// The use of a neutral color: steps of the text color, fainter for text read later.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Role {
    /// The hairline between rows.
    Rule,
    /// Text that is read.
    Text,
    /// Labels and verbs, read second.
    Dim,
    /// Times, captions and empty states, read last.
    Faint,
    /// Leading zeros, which only hold a figure's place.
    Ghost,
}

/// Returns the color of `role`.
pub fn role(role: Role) -> Color {
    match role {
        Role::Rule => RULE,
        Role::Text => TEXT,
        Role::Dim => DIM,
        Role::Faint => FAINT,
        Role::Ghost => GHOST,
    }
}

/// The meaning a color carries. Each state maps to one tone, so it has one color on every tab.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Tone {
    /// Healthy, passed, clean, intact.
    Good,
    /// Failed, broken, an alert.
    Bad,
    /// Running, slow, worth a look.
    Busy,
    /// An ACK.
    Ack,
    /// A dry run, a reading that posts nothing.
    Dry,
    /// No data, or too little to read into.
    Quiet,
}

/// Returns the color of `tone`.
pub const fn color(tone: Tone) -> Color {
    match tone {
        Tone::Good => rgb(0x5f, 0xb3, 0x7a),
        Tone::Bad => rgb(0xe1, 0x65, 0x54),
        Tone::Busy => rgb(0xe0, 0x8a, 0x3c),
        Tone::Ack => rgb(0xa9, 0x8b, 0xd6),
        Tone::Dry => rgb(0x6f, 0xa3, 0xd9),
        Tone::Quiet => rgb(0x8f, 0x8b, 0x83),
    }
}

/// Returns the color an outcome read of a comment is drawn in: each outcome someone acted on or
/// answered in a hue of its own, and silence in greys near the window, so it recedes behind them.
pub fn outcome(name: &str) -> Color {
    // Checked as a set on the window's color for contrast and for telling neighbours apart under
    // each kind of color blindness, in the order the drawings stack them.
    match name {
        "resolved" => rgb(0x0a, 0xac, 0x23),
        "ack" => rgb(0x98, 0x87, 0xef),
        "pushback" => rgb(0xeb, 0x62, 0x63),
        "ignored" => rgb(0x33, 0x8c, 0xed),
        "stale-unanswered" => rgb(0xe7, 0x66, 0x24),
        "in-review-body" => rgb(0xc9, 0xd1, 0xcd),
        "unread" => rgb(0x26, 0x2e, 0x2b),
        _ => rgb(0x3a, 0x44, 0x40),
    }
}

/// Returns the words an outcome is shown in.
pub fn outcome_name(name: &str) -> &str {
    match name {
        "ack" => "agreed",
        "pushback" => "disagreed",
        "ignored" => "merged unchanged",
        "stale-unanswered" => "long unanswered",
        "no-signal" => "no outcome yet",
        "unread" => "not read yet",
        "in-review-body" => "not on a line",
        "not-published" => "not published",
        _ => name,
    }
}

/// Returns the color a review step is drawn in: each step that cuts findings in a hue of its own,
/// apart from every outcome's but `ignored`, which is rare; any other step in [`Role::Dim`].
pub fn step(name: &str) -> Color {
    // Checked as neighbours on the window's color for contrast and under each kind of color
    // blindness, in the order a run goes through them.
    match name {
        "curator" => rgb(0x00, 0xa8, 0x88),
        "challenger" => rgb(0xd2, 0x8e, 0x05),
        "verify" => rgb(0xe2, 0x4d, 0x8b),
        "crosscheck" => rgb(0x33, 0x8c, 0xed),
        _ => DIM,
    }
}

/// Returns the window's color.
pub const fn window() -> Color {
    BG
}

/// Returns the color of a small note on a drawing, such as a rewording on a finding's line: a
/// pale sand apart from every step's and outcome's hue, so it reads as an aside.
pub const fn note() -> Color {
    rgb(0xd9, 0xc9, 0xa3)
}

/// Returns the window's theme.
pub fn theme() -> Theme {
    Theme::custom(
        "oakdash".to_owned(),
        Palette {
            background: BG,
            text: TEXT,
            primary: ACCENT,
            success: color(Tone::Good),
            warning: color(Tone::Busy),
            danger: color(Tone::Bad),
        },
    )
}

fn rounded(radius: f32) -> Border {
    Border {
        color: Color::TRANSPARENT,
        width: 0.0,
        radius: Radius::new(radius),
    }
}

/// Styles a region of the window that only holds others: the header, the content.
pub fn frame(_theme: &Theme) -> container::Style {
    container::Style::default()
}

/// Styles the line under the header, in the brand's green.
pub fn underline(_theme: &Theme) -> container::Style {
    container::Style {
        background: Some(Background::Color(GREEN_LIT)),
        ..container::Style::default()
    }
}

/// Styles a text field: sunk into its panel, ringed in green while it holds the keyboard.
pub fn input(_theme: &Theme, status: text_input::Status) -> text_input::Style {
    let focused = matches!(status, text_input::Status::Focused { .. });
    text_input::Style {
        background: Background::Color(BG),
        border: Border {
            color: if focused { GREEN_LIT } else { RULE },
            width: 1.0,
            radius: Radius::new(4.0),
        },
        icon: FAINT,
        placeholder: FAINT,
        value: TEXT,
        selection: GREEN_LIT,
    }
}

/// Styles a panel: a surface one step lighter than the window, rounded, with no border.
pub fn panel(_theme: &Theme) -> container::Style {
    container::Style {
        background: Some(Background::Color(SURFACE)),
        border: rounded(RADIUS),
        ..container::Style::default()
    }
}

/// Styles the note that shows under the pointer: raised, with a hairline around it.
pub fn tip(_theme: &Theme) -> container::Style {
    container::Style {
        background: Some(Background::Color(RAISED)),
        text_color: Some(TEXT),
        border: Border {
            color: RULE,
            width: 1.0,
            radius: Radius::new(4.0),
        },
        ..container::Style::default()
    }
}

/// Styles the hairline between two rows.
pub fn hairline(_theme: &Theme) -> container::Style {
    container::Style {
        background: Some(Background::Color(role(Role::Rule))),
        ..container::Style::default()
    }
}

/// Styles a clickable row: no frame, one step lighter under the pointer.
pub fn row(_theme: &Theme, status: button::Status) -> button::Style {
    let background = match status {
        button::Status::Hovered | button::Status::Pressed => Some(Background::Color(RAISED)),
        _ => None,
    };
    button::Style {
        background,
        text_color: TEXT,
        border: rounded(4.0),
        ..button::Style::default()
    }
}

/// Styles a link inside a row: bare text that a frame in the accent rings under the pointer, so it
/// reads apart from the row it sits on.
pub fn link(_theme: &Theme, status: button::Status) -> button::Style {
    let hovered = matches!(status, button::Status::Hovered | button::Status::Pressed);
    button::Style {
        border: Border {
            color: if hovered { ACCENT } else { Color::TRANSPARENT },
            width: 1.0,
            radius: Radius::new(4.0),
        },
        // The default text color is black, unreadable on the dark background.
        text_color: TEXT,
        ..button::Style::default()
    }
}

/// Returns the style of a sidebar entry or a chip: the open one raised in the accent, the
/// others dim until the pointer raises them, and one that cannot be pressed ghosted, unraised.
pub fn tab(active: bool) -> impl Fn(&Theme, button::Status) -> button::Style {
    move |_theme, status| {
        let hovered = matches!(status, button::Status::Hovered | button::Status::Pressed);
        let disabled = status == button::Status::Disabled;
        let (background, text_color) = match (active, hovered) {
            _ if disabled => (None, GHOST),
            (true, _) => (Some(Background::Color(RAISED)), ACCENT),
            (false, true) => (Some(Background::Color(RAISED)), TEXT),
            (false, false) => (None, role(Role::Dim)),
        };
        button::Style {
            background,
            text_color,
            border: rounded(4.0),
            ..button::Style::default()
        }
    }
}

/// Returns the color that marks the picked part.
pub const fn accent() -> Color {
    ACCENT
}

/// Styles a page's name in the side column: the open page in the text's color, the others dim
/// until pointed at. No fill, so the column stays plain.
pub fn side(active: bool) -> impl Fn(&Theme, button::Status) -> button::Style {
    move |_theme, status| {
        let hovered = matches!(status, button::Status::Hovered | button::Status::Pressed);
        button::Style {
            background: None,
            text_color: if active || hovered {
                TEXT
            } else {
                role(Role::Dim)
            },
            ..button::Style::default()
        }
    }
}

/// Styles a badge: an outline in its tone, no fill.
pub fn badge(tone: Tone) -> impl Fn(&Theme) -> container::Style {
    move |_theme| container::Style {
        text_color: Some(color(tone)),
        border: Border {
            color: color(tone).scale_alpha(0.55),
            width: 1.0,
            radius: Radius::new(4.0),
        },
        ..container::Style::default()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const TONES: [Tone; 6] = [
        Tone::Good,
        Tone::Bad,
        Tone::Busy,
        Tone::Ack,
        Tone::Dry,
        Tone::Quiet,
    ];

    #[test]
    fn each_tone_reads_apart_from_the_others_and_from_the_text() {
        let tones = TONES;
        for (index, one) in tones.iter().enumerate() {
            for other in &tones[index + 1..] {
                assert_ne!(color(*one), color(*other), "{one:?} and {other:?}");
            }
        }
        assert!(
            tones
                .iter()
                .all(|tone| color(*tone) != theme().palette().text)
        );
    }

    #[test]
    fn each_outcome_read_has_a_color_of_its_own_and_silence_recedes() {
        let spoken = [
            "resolved",
            "ack",
            "pushback",
            "ignored",
            "stale-unanswered",
            "in-review-body",
        ];
        let silent = ["no-signal", "unread"];
        let all: Vec<Color> = spoken.iter().chain(&silent).map(|o| outcome(o)).collect();
        for (index, one) in all.iter().enumerate() {
            assert!(all[index + 1..].iter().all(|other| other != one));
        }
        let quietest = spoken
            .iter()
            .map(|o| luminance(outcome(o)))
            .fold(f32::INFINITY, f32::min);
        assert!(
            silent
                .iter()
                .all(|o| luminance(outcome(o)) < quietest / 2.0)
        );
        assert_eq!(outcome("anything else"), outcome("no-signal"));
    }

    #[test]
    fn the_greys_step_up_from_the_window() {
        let light = |c: Color| c.r + c.g + c.b;
        assert!(light(BG) < light(SURFACE) && light(SURFACE) < light(RAISED));
    }

    fn luminance(c: Color) -> f32 {
        let linear = |v: f32| {
            if v <= 0.040_45 {
                v / 12.92
            } else {
                ((v + 0.055) / 1.055).powf(2.4)
            }
        };
        0.2126 * linear(c.r) + 0.7152 * linear(c.g) + 0.0722 * linear(c.b)
    }

    fn contrast(a: Color, b: Color) -> f32 {
        let (a, b) = (luminance(a), luminance(b));
        (a.max(b) + 0.05) / (a.min(b) + 0.05)
    }

    #[test]
    fn every_text_color_reads_on_every_surface() {
        let inks = [TEXT, DIM, FAINT, ACCENT]
            .into_iter()
            .chain(TONES.map(color));
        for ink in inks {
            for ground in [BG, SURFACE, RAISED] {
                assert!(contrast(ink, ground) >= 4.5, "{ink:?} on {ground:?}");
            }
        }
        assert!(contrast(GHOST, SURFACE) >= 3.0);
    }
}

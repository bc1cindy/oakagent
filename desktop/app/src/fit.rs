//! Fitting a value to its place: long names cut with an ellipsis.

/// Returns `said` cut to `most` characters, an ellipsis in place of its end.
pub fn clipped(said: &str, most: usize) -> String {
    if said.chars().count() <= most {
        return said.to_owned();
    }
    let kept: String = said.chars().take(most.saturating_sub(1)).collect();
    format!("{kept}…")
}

/// Returns `said` cut to `most` characters, an ellipsis in place of its middle, so that the start
/// and the end of a path or a name both stay; the end keeps the larger half.
pub fn middle(said: &str, most: usize) -> String {
    let count = said.chars().count();
    if count <= most {
        return said.to_owned();
    }
    let kept = most.saturating_sub(1);
    let head: String = said.chars().take(kept / 2).collect();
    let tail: String = said.chars().skip(count - (kept - kept / 2)).collect();
    format!("{head}…{tail}")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_long_name_keeps_its_start_and_its_end() {
        assert_eq!(middle("short", 9), "short");
        assert_eq!(
            middle("acme-widgets/a-long-branch-of-the-gadget#23", 21),
            "acme-widge…-gadget#23"
        );
        assert_eq!(middle("abcdefghij", 6).chars().count(), 6);
        assert_eq!(clipped("abcdefghij", 6), "abcde…");
        assert_eq!(clipped("abc", 6), "abc");
    }
}

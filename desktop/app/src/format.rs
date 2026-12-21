//! How values read on screen: durations, commits, names and failed readings.

use oakdash_core::{Error, PrNumber};

use crate::model::Reading;

/// Returns the time now, in seconds since the epoch.
pub fn now() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0.0, |since| since.as_secs_f64())
}

/// Returns seconds as whole minutes, or seconds under one minute.
pub fn minutes(secs: f64) -> String {
    if secs < 60.0 {
        format!("{secs:.0} s")
    } else {
        format!("{:.0} min", secs / 60.0)
    }
}

/// Returns seconds as a span a glance reads: `40 s`, `12 min`, or hours and minutes as `2h40`.
#[expect(
    clippy::cast_possible_truncation,
    clippy::cast_sign_loss,
    reason = "a positive span in whole minutes is small"
)]
pub fn span(secs: f64) -> String {
    if secs < 3600.0 {
        return minutes(secs.max(0.0));
    }
    let whole = (secs / 60.0) as u64;
    format!("{}h{:02}", whole / 60, whole % 60)
}

/// Returns a commit's first seven hex digits.
pub fn short(head: Option<&str>) -> &str {
    head.map_or("-", |head| head.get(..7).unwrap_or(head))
}

/// Returns why `reading` failed and whether its last good reading stays on screen; `None` when
/// it did not fail.
pub fn stale<T>(reading: &Reading<T>) -> Option<String> {
    let error = reading.error()?;
    Some(kept(error, reading.latest().is_some()))
}

/// Returns `error` followed by whether an earlier reading stays on screen.
pub fn kept(error: &Error, last: bool) -> String {
    if last {
        format!("{error}; showing the last good reading")
    } else {
        format!("{error}; nothing read yet")
    }
}

/// Returns `owner/name#number`, the name a pull request goes by.
pub fn pull_name(repo: &str, number: PrNumber) -> String {
    format!("{repo}{number}")
}

/// Returns the address of a pull request's page on GitHub.
pub fn pull_url(repo: &str, number: PrNumber) -> String {
    format!("https://github.com/{repo}/pull/{}", number.0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_pull_request_s_address_holds_its_bare_number() {
        assert_eq!(
            pull_url("acme/widget", PrNumber(12)),
            "https://github.com/acme/widget/pull/12"
        );
    }

    #[test]
    fn a_failed_reading_says_whether_an_earlier_one_stays() {
        let mut reading = Reading::default();
        assert_eq!(stale(&reading), None);
        reading.take(Err(Error::Unreachable("down".into())));
        assert!(stale(&reading).unwrap().ends_with("nothing read yet"));
        reading.take(Ok(1));
        reading.take(Err(Error::Unreachable("down".into())));
        assert!(
            stale(&reading)
                .unwrap()
                .ends_with("showing the last good reading")
        );
    }

    #[test]
    fn a_span_reads_in_its_largest_unit() {
        assert_eq!(
            [span(40.0), span(720.0), span(9600.0)],
            ["40 s", "12 min", "2h40"]
        );
    }
}

//! Moments in this machine's local time, for times a person plans around, such as a retry.

use std::process::Command;
use std::sync::{Mutex, PoisonError};
use std::time::{Duration, Instant};

use oakdash_core::Timestamp;

/// How long a reading of the offset stands, so a change of zone or of daylight saving time shows
/// within it without running `date` on every frame.
const OFFSET_KEPT: Duration = Duration::from_secs(3600);

/// Returns this machine's offset from UTC in seconds, as `date +%z` reported it within the last
/// `OFFSET_KEPT`, or 0 when it cannot be read.
pub fn offset() -> i64 {
    static OFFSET: Mutex<Option<(Instant, i64)>> = Mutex::new(None);
    let mut kept = OFFSET.lock().unwrap_or_else(PoisonError::into_inner);
    match *kept {
        Some((at, offset)) if at.elapsed() < OFFSET_KEPT => offset,
        _ => {
            let offset = Command::new("date")
                .arg("+%z")
                .output()
                .ok()
                .and_then(|output| parse_offset(String::from_utf8_lossy(&output.stdout).trim()))
                .unwrap_or(0);
            *kept = Some((Instant::now(), offset));
            offset
        }
    }
}

/// Returns a `+HHMM` or `-HHMM` offset in seconds.
fn parse_offset(said: &str) -> Option<i64> {
    let sign = match said.get(..1)? {
        "+" => 1,
        "-" => -1,
        _ => return None,
    };
    let hours: i64 = said.get(1..3)?.parse().ok()?;
    let minutes: i64 = said.get(3..5)?.parse().ok()?;
    Some(sign * (hours * 3600 + minutes * 60))
}

/// Returns the time of day of `at` as `HH:MM`, `offset` seconds from UTC, or `at` as oakagent
/// wrote it when it does not parse.
#[expect(
    clippy::cast_possible_truncation,
    reason = "seconds since the epoch fit i64 whole"
)]
pub fn hour_minute(at: &Timestamp, offset: i64) -> String {
    at.seconds().map_or_else(
        || at.as_str().to_owned(),
        |secs| {
            let of_day = (secs as i64 + offset).rem_euclid(86_400);
            format!("{:02}:{:02}", of_day / 3600, of_day % 3600 / 60)
        },
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_offset_reads_both_signs() {
        assert_eq!(parse_offset("-0300"), Some(-3 * 3600));
        assert_eq!(parse_offset("+0530"), Some(5 * 3600 + 30 * 60));
        assert_eq!(parse_offset("UTC"), None);
    }

    #[test]
    fn a_time_of_day_shows_in_local_time() {
        let late = Timestamp::new("2026-11-24T01:05:00Z".into());
        assert_eq!(hour_minute(&late, -3 * 3600), "22:05");
        assert_eq!(hour_minute(&Timestamp::new("soon".into()), 0), "soon");
    }
}

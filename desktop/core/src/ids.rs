//! Values the contract passes around, each in its own type so one cannot stand in for another.

use std::fmt;

use serde::{Deserialize, Serialize};

use crate::Error;

#[cfg(test)]
use crate::strategy::finite;
#[cfg(test)]
use proptest::prelude::*;
#[cfg(test)]
use proptest_derive::Arbitrary;

/// A pull request's or an issue's number in its repository.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(transparent)]
pub struct PrNumber(pub u64);

/// A repository's `owner/name` as GitHub allows it, so it reaches oakagent's command line as one
/// positional argument and never as an option: an owner of letters, digits and `-`, a name of
/// those, `_` and `.`, neither starting with `-`, and a name that is not `.` or `..`.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct RepoName(String);

impl RepoName {
    /// Returns `text` as a repository's name, once it is one.
    ///
    /// # Errors
    ///
    /// [`Error::Malformed`] when `text` is not `owner/name` as GitHub allows it.
    pub fn new(text: &str) -> Result<Self, Error> {
        let allowed = |part: &str, extra: &[u8]| {
            !part.is_empty()
                && !part.starts_with('-')
                && part.bytes().all(|byte| {
                    byte.is_ascii_alphanumeric() || b"-".contains(&byte) || extra.contains(&byte)
                })
        };
        match text.split_once('/') {
            Some((owner, name))
                if owner.len() <= 39
                    && name.len() <= 100
                    && allowed(owner, b"")
                    && allowed(name, b"_.")
                    && name != "."
                    && name != ".." =>
            {
                Ok(Self(text.to_owned()))
            }
            _ => Err(Error::Malformed(format!(
                "not a repository's owner/name: {text:?}"
            ))),
        }
    }

    /// Returns `owner/name`.
    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl fmt::Display for RepoName {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

/// The folder name of one fix run under its request's folder in `runs/fix/`.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(transparent)]
pub struct RunId(String);

/// The id of the comment that asked for a fix.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(transparent)]
pub struct RequestId(pub String);

/// The `seq` of an event, and the cursor to ask `events --since` with.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(transparent)]
pub struct Cursor(pub u64);

/// A moment as oakagent writes it, ISO 8601 in UTC, kept as text.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(transparent)]
pub struct Timestamp(String);

/// A judge's score, or the lowest of several.
#[derive(Debug, Clone, Copy, PartialEq, PartialOrd, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(transparent)]
pub struct Score(#[cfg_attr(test, proptest(strategy = "finite()"))] pub f64);

/// A SHA-256 digest in lowercase hex, as the audit log chains its records with.
///
/// Reading one checks its shape, so a value of this type is always 64 hex digits.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(try_from = "String", into = "String")]
pub struct ChainHash(String);

impl ChainHash {
    /// Returns the `prev` of the first record: 64 zeros.
    pub fn genesis() -> Self {
        Self("0".repeat(64))
    }

    /// Returns the hex of a SHA-256 digest.
    pub(crate) fn of_sha256(sum: [u8; 32]) -> Self {
        const HEX: &[u8; 16] = b"0123456789abcdef";
        let nibbles = sum.iter().flat_map(|byte| [byte >> 4, byte & 0xf]);
        Self(
            nibbles
                .map(|nibble| char::from(HEX[usize::from(nibble)]))
                .collect(),
        )
    }

    /// Returns the hex digits.
    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl TryFrom<String> for ChainHash {
    type Error = String;

    fn try_from(text: String) -> Result<Self, String> {
        let hex = |c: char| c.is_ascii_digit() || ('a'..='f').contains(&c);
        if text.len() == 64 && text.chars().all(hex) {
            Ok(Self(text))
        } else {
            Err(format!("not a SHA-256 hex digest: {text:?}"))
        }
    }
}

impl From<ChainHash> for String {
    fn from(hash: ChainHash) -> Self {
        hash.0
    }
}

impl fmt::Display for ChainHash {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl RunId {
    /// Returns the run named `name`.
    pub const fn new(name: String) -> Self {
        Self(name)
    }

    /// Returns the folder name.
    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl Timestamp {
    /// Returns the moment oakagent wrote as `text`.
    pub const fn new(text: String) -> Self {
        Self(text)
    }

    /// Returns the moment as oakagent wrote it.
    pub fn as_str(&self) -> &str {
        &self.0
    }

    /// Returns an ISO 8601 moment as seconds since the epoch, for the `YYYY-MM-DDTHH:MM:SS` start
    /// with an optional fraction and a `Z` or `+HH:MM` offset that oakagent writes.
    pub fn seconds(&self) -> Option<f64> {
        let text = self.0.as_str();
        let number = |range: std::ops::Range<usize>| text.get(range)?.parse::<i64>().ok();
        let (year, month, day) = (number(0..4)?, number(5..7)?, number(8..10)?);
        let (hour, minute, second) = (number(11..13)?, number(14..16)?, number(17..19)?);
        let rest = text.get(19..)?;
        let (fraction, zone) = match rest.strip_prefix('.') {
            Some(after) => {
                let digits = after
                    .find(|c: char| !c.is_ascii_digit())
                    .unwrap_or(after.len());
                (
                    format!("0.{}", &after[..digits]).parse::<f64>().ok()?,
                    &after[digits..],
                )
            }
            None => (0.0, rest),
        };
        let offset = match zone {
            "Z" | "" => 0,
            _ => {
                let sign = if zone.starts_with('-') { -1 } else { 1 };
                let hours = zone.get(1..3)?.parse::<i64>().ok()?;
                let minutes = zone.get(4..6)?.parse::<i64>().ok()?;
                sign * (hours * 3600 + minutes * 60)
            }
        };
        let days = days_from_civil(year, month, day);
        #[expect(
            clippy::cast_precision_loss,
            reason = "seconds since the epoch stay far below 2^53, where f64 is exact"
        )]
        let whole = (days * 86_400 + hour * 3600 + minute * 60 + second - offset) as f64;
        Some(whole + fraction)
    }
}

/// Returns the days from 1970-01-01 to a date of the proleptic Gregorian calendar, by Howard
/// Hinnant's `days_from_civil`.
pub fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    let year = if month <= 2 { year - 1 } else { year };
    let era = year.div_euclid(400);
    let of_era = year - era * 400;
    let of_year = (153 * (month + if month > 2 { -3 } else { 9 }) + 2) / 5 + day - 1;
    let of_cycle = of_era * 365 + of_era / 4 - of_era / 100 + of_year;
    era * 146_097 + of_cycle - 719_468
}

impl fmt::Display for PrNumber {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "#{}", self.0)
    }
}

#[cfg(test)]
impl Arbitrary for ChainHash {
    type Parameters = ();
    type Strategy = BoxedStrategy<Self>;

    fn arbitrary_with((): ()) -> Self::Strategy {
        "[0-9a-f]{64}".prop_map(Self).boxed()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_chain_hash_is_64_lowercase_hex_digits() {
        assert!(ChainHash::try_from("a".repeat(64)).is_ok());
        assert!(ChainHash::try_from("A".repeat(64)).is_err());
        assert!(ChainHash::try_from("a".repeat(63)).is_err());
        assert_eq!(ChainHash::genesis().as_str(), "0".repeat(64));
    }

    #[test]
    fn a_repository_name_is_owner_slash_name_as_github_allows() {
        for name in [
            "acme/widget",
            "a-b/c.d_e",
            "A1/x",
            "acme/.github",
            "acme/..x",
        ] {
            assert_eq!(RepoName::new(name).unwrap().as_str(), name);
        }
        for bad in [
            "",
            "acme",
            "acme/",
            "/widget",
            "-acme/widget",
            "acme/-widget",
            "acme/wid get",
            "acme/widget\n",
            "acme/a/b",
            "acme/..",
            "acme/.",
            "ac_me/widget",
            "acme/wid;get",
            "--home=/tmp/x",
        ] {
            assert!(RepoName::new(bad).is_err(), "{bad:?}");
        }
        assert!(RepoName::new(&format!("acme/{}", "a".repeat(101))).is_err());
    }

    #[test]
    fn a_moment_reads_with_or_without_a_fraction_and_an_offset() {
        let at = |text: &str| Timestamp::new(text.into()).seconds();
        assert_eq!(at("1970-01-01T00:00:00Z"), Some(0.0));
        assert_eq!(at("2026-11-23T03:31:04+00:00"), Some(1_795_404_664.0));
        assert_eq!(at("2026-11-23T00:31:04-03:00"), Some(1_795_404_664.0));
        assert_eq!(at("2026-11-23T03:31:04.5+00:00"), Some(1_795_404_664.5));
        assert_eq!(at("soon"), None);
    }
}

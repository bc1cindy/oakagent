//! `history --json`: the comments oakagent posted on lines, week by week and by the area of the
//! code, with the outcome read of each, and the dates each review recipe began.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::Contract;

#[cfg(test)]
use crate::strategy::few;
#[cfg(test)]
use proptest_derive::Arbitrary;

/// Every week from the first comment to the last.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct History {
    /// The shape this was read as.
    pub schema_version: u32,
    /// Every repository commented on, whichever one the weeks count.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub repos: Vec<String>,
    /// The weeks, the earliest first, a week with no comment included.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub weeks: Vec<Week>,
    /// The same comments by the area of the file each is on, the area with the most first.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub areas: Vec<Area>,
    /// Each recipe, the earliest first.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub recipes: Vec<Recipe>,
    /// The days after which a comment left unanswered is read as `stale-unanswered`.
    #[serde(default)]
    pub stale_days: u32,
    /// The last check of the records against GitHub, or `None` before the first.
    #[serde(default)]
    pub checked: Option<Checked>,
}

impl Contract for History {
    const SCHEMA_VERSION: u32 = 1;
}

/// The daily check of the records against GitHub's own list of the bot's comments.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Checked {
    /// When it was made.
    pub at: String,
    /// The days it covers.
    pub days: u32,
    /// How many comments GitHub listed.
    pub comments: u32,
    /// How many of them, or of the records, differ.
    pub differ: u32,
    /// Whether it is too old to vouch for the counts.
    pub stale: bool,
}

/// One week's comments.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Week {
    /// Its Monday, in UTC, as `YYYY-MM-DD`.
    pub week: String,
    /// How many comments were posted.
    #[serde(default)]
    pub posted: u32,
    /// How many had each outcome read, `unread` before any reading.
    #[serde(default)]
    pub outcomes: BTreeMap<String, u32>,
    /// Whether it ended less than `stale_days` ago, too recent for a silence to tell anything.
    #[serde(default)]
    pub young: bool,
}

/// One review recipe.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Recipe {
    /// Its first characters.
    pub recipe: String,
    /// When the first run under it began.
    pub since: String,
}

/// The comments on the files of one area of one repository.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Area {
    /// The repository.
    pub repo: String,
    /// The files' folder cut to two levels, or `(root)`.
    pub area: String,
    /// How many had each outcome read, `unread` before any reading.
    #[serde(default)]
    pub outcomes: BTreeMap<String, u32>,
}

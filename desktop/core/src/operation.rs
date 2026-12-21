//! `operation --json`: how the agent's work ran over the last days, summed from its events feed:
//! each stage's attempts by outcome with their times, each hour's load and each day's reviews.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::Contract;

#[cfg(test)]
use crate::strategy::few;
#[cfg(test)]
use proptest_derive::Arbitrary;

/// The work of the last `window_days` days.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Operation {
    /// The shape this was read as.
    pub schema_version: u32,
    /// How many days back it sums.
    #[serde(default)]
    pub window_days: u32,
    /// When those days began.
    #[serde(default)]
    pub since: String,
    /// The oldest event the feed keeps; later than `since` when the feed covers less than the
    /// window, `None` when it holds none.
    #[serde(default)]
    pub oldest: Option<String>,
    /// Each stage, the most tried first.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub stages: Vec<Stage>,
    /// Each hour with stage time or a wait for a slot, the earliest first, in UTC.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub hours: Vec<Hour>,
    /// Each day with a review that ended, the earliest first, in UTC.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub days: Vec<Day>,
}

impl Contract for Operation {
    const SCHEMA_VERSION: u32 = 1;
}

/// One stage's attempts.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Stage {
    /// Its name, such as `review-commit`.
    pub stage: String,
    /// How many attempts ended.
    #[serde(default)]
    pub attempts: u32,
    /// How many ended each way: `ok`, `failed`, or `cut` when the stage was stopped.
    #[serde(default)]
    pub outcomes: BTreeMap<String, u32>,
    /// The times of the attempts that ended `ok`; `None` when none did.
    #[serde(default)]
    pub ok_secs: Option<Spread>,
    /// The waits for a slot before every attempt.
    #[serde(default)]
    pub queued_secs: Option<Spread>,
    /// How many attempts each model made.
    #[serde(default)]
    pub models: BTreeMap<String, u32>,
    /// The tokens its attempts billed in the window.
    #[serde(default)]
    pub billed: u64,
    /// The tokens each attempt billed; `None` when the log holds none of its attempts.
    #[serde(default)]
    pub tokens: Option<Spread>,
}

/// Seconds or tokens, each a value seen.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Spread {
    /// The median.
    pub p50: u64,
    /// The 90th percentile.
    pub p90: u64,
    /// The largest.
    pub max: u64,
}

/// One hour's load.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Hour {
    /// Its start, in UTC.
    pub hour: String,
    /// The stage seconds inside it, summed over the stages that ran in it.
    #[serde(default)]
    pub busy_secs: u64,
    /// The most stages that ran at once in it.
    #[serde(default)]
    pub most: u32,
    /// The waits for a slot that began in it.
    #[serde(default)]
    pub waiting: u32,
}

/// One day's reviews.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Day {
    /// The day, in UTC, as `YYYY-MM-DD`.
    pub day: String,
    /// How many reviews ended each way, such as `clean`, `published` or `cut`.
    #[serde(default)]
    pub outcomes: BTreeMap<String, u32>,
}

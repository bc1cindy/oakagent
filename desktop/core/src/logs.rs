//! `logs --json`: the end of each log file at the top of the home.

use serde::{Deserialize, Serialize};

use crate::Contract;

#[cfg(test)]
use crate::strategy::few;
#[cfg(test)]
use proptest_derive::Arbitrary;

/// The log files, by name.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Logs {
    /// The shape this was read as.
    pub schema_version: u32,
    /// Each `*.log` file at the top of the home, sorted by name.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub files: Vec<LogTail>,
}

impl Contract for Logs {
    const SCHEMA_VERSION: u32 = 1;
}

/// The last lines of one log file, with control characters made spaces.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct LogTail {
    /// The file's name, such as `daemon.log`.
    pub name: String,
    /// Its last lines, oldest first.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub lines: Vec<String>,
}

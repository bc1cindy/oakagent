//! `rejudge --json`: a fixed sample of the findings the review chain dropped for good, judged again
//! by a blind judge, with a control of posted findings whose authors acted on the comment.

use serde::{Deserialize, Serialize};

use crate::Contract;

#[cfg(test)]
use crate::strategy::{few, maybe_finite, maybe_interval};
#[cfg(test)]
use proptest_derive::Arbitrary;

/// The sample and its verdicts so far.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Rejudged {
    /// The shape this was read as.
    pub schema_version: u32,
    /// The level of every interval, such as 0.9.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "maybe_finite()"))]
    pub level: Option<f64>,
    /// When the runs the sample was drawn from began; `None` before any sample.
    #[serde(default)]
    pub since: Option<String>,
    /// The seed the sample was drawn with.
    #[serde(default)]
    pub seed: Option<i64>,
    /// Each step of the sample in the chain's order, then the control.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub steps: Vec<Judged>,
}

impl Contract for Rejudged {
    const SCHEMA_VERSION: u32 = 1;
}

/// One step's findings in the sample.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Judged {
    /// The step that dropped them, or `control` for the posted findings authors acted on.
    pub step: String,
    /// How many were drawn.
    #[serde(default)]
    pub sampled: u32,
    /// How many the judge has read.
    #[serde(default)]
    pub judged: u32,
    /// How many of those it found real.
    #[serde(default)]
    pub confirmed: u32,
    /// How many of those it could not decide.
    #[serde(default)]
    pub open: u32,
    /// The low and high ends of the interval of the share found real, over pull requests; `None`
    /// when too few were judged to tell.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "maybe_interval()"))]
    pub interval: Option<[f64; 2]>,
}

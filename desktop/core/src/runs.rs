//! `runs --json` and `run RUN --json`: one pull request's review runs, and the way each finding of
//! one run went through its steps; `flows --json`: those ways summed over recent runs.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::{Contract, Timestamp};

#[cfg(test)]
use crate::strategy::few;
#[cfg(test)]
use proptest_derive::Arbitrary;

/// One pull request's review runs, newest first.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Runs {
    /// The shape this was read as.
    pub schema_version: u32,
    /// The runs, newest first, as many as `--limit` asked.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub runs: Vec<RunBrief>,
}

impl Contract for Runs {
    const SCHEMA_VERSION: u32 = 1;
}

/// One review run, summed up.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct RunBrief {
    /// The run's folder relative to the home, the name `run` takes.
    pub run: String,
    /// The head it reviewed.
    #[serde(default)]
    pub head: Option<String>,
    /// When it began.
    #[serde(default)]
    pub created_at: Option<Timestamp>,
    /// Whether it failed.
    #[serde(default)]
    pub failed: bool,
}

/// One review run's findings, each followed through the steps it reached; empty from an oakagent
/// that does not say.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct RunFlow {
    /// The shape this was read as.
    pub schema_version: u32,
    /// The run's folder relative to the home.
    pub run: String,
    /// The steps the run recorded, in the order its findings go through them.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub chain: Vec<Link>,
    /// The findings, those the samples made first, in their order, then the guard's.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub flow: Vec<Trail>,
}

impl Contract for RunFlow {
    const SCHEMA_VERSION: u32 = 1;
}

/// One step a run recorded.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Link {
    /// The step's name, such as `curator`.
    pub step: String,
}

/// One finding's way through a run.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Trail {
    /// The finding's id, the same in every step.
    pub id: String,
    /// Its title's first 300 characters.
    #[serde(default)]
    pub title: Option<String>,
    /// Where it came from: `samples`, or `guard` for one the guard added after the agents.
    pub from: String,
    /// The samples that made it or a duplicate merged into it.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub samples: Vec<u32>,
    /// The steps it reached, in the run's order.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub reached: Vec<String>,
    /// Whether the run posted it.
    #[serde(default)]
    pub posted: bool,
    /// Where it was dropped; `None` for one posted.
    #[serde(default)]
    pub dropped: Option<Dropped>,
    /// Whether a rewording brought it back after a judge dropped it for its wording.
    #[serde(default)]
    pub reworded: Option<Reworded>,
    /// For one posted, the outcome read of its comment, such as `resolved` or `pushback`; `None`
    /// before any reading.
    #[serde(default)]
    pub outcome: Option<String>,
}

/// The step that dropped a finding, and why.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Dropped {
    /// The step.
    pub step: String,
    /// The cause, such as `duplicate` or `refuted`; `None` when the step gave none.
    #[serde(default)]
    pub cause: Option<String>,
    /// The step's words.
    #[serde(default)]
    pub reason: Option<String>,
}

/// The rewording of a finding a judge dropped for its wording.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Reworded {
    /// The judge that dropped it; `None` when its trail does not say.
    #[serde(default)]
    pub at: Option<String>,
    /// The judges that checked the new wording again, in the run's order.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub rechecked: Vec<String>,
}

/// The comments on merged pull requests by what became of each in the merged code.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Merged {
    /// How many pull requests they are on.
    pub pulls: u32,
    /// How many there are.
    pub comments: u32,
    /// How many comments are on pull requests not merged.
    pub elsewhere: u32,
    /// Each fate with its comments. Every comment has exactly one.
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub fates: Vec<Fate>,
}

/// The comments with one fate.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Fate {
    /// `fixed`, `declined`, `present`, `unsure` or `unread`.
    pub fate: String,
    /// How many there are.
    pub count: usize,
    /// The comments.
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub comments: Vec<Landed>,
}

/// A comment on a merged pull request.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Landed {
    /// Its first line.
    pub title: String,
    /// Its page on GitHub.
    pub url: Option<String>,
    /// The line of the merged code that shows its fate, as `path:line`.
    pub evidence: Option<String>,
    /// The commit read, the one its pull request landed as.
    pub commit: Option<String>,
}

/// The findings of the runs of a recent span, summed by step.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Flows {
    /// The shape this was read as.
    pub schema_version: u32,
    /// How many runs were summed.
    #[serde(default)]
    pub runs: u32,
    /// The repositories they reviewed.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub repos: Vec<String>,
    /// The steps, in the order findings go through them.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub order: Vec<String>,
    /// Each step in `order`.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub steps: Vec<FlowStep>,
    /// How many findings came from elsewhere than the samples.
    #[serde(default)]
    pub joined: u32,
    /// How many findings a step dropped and the harness posted on its own afterwards.
    #[serde(default)]
    pub later: u32,
    /// How many comments of the span are not among those posted here, such as a gone run's.
    #[serde(default)]
    pub apart: u32,
    /// The same runs counted apart by the recipe each was made under, the earliest first.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub recipes: Vec<RecipeFlow>,
    /// The findings posted.
    #[serde(default)]
    pub posted: Posted,
    /// The last check of the records against GitHub, or `None` before the first.
    #[serde(default)]
    pub checked: Option<crate::history::Checked>,
    /// What became of the comments on merged pull requests.
    #[serde(default)]
    pub merged: Option<Merged>,
}

impl Contract for Flows {
    const SCHEMA_VERSION: u32 = 1;
}

/// The runs of one recipe in [`Flows`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct RecipeFlow {
    /// The recipe, by its first characters.
    pub recipe: String,
    /// When its first run summed began.
    #[serde(default)]
    pub since: String,
    /// How many runs it made.
    #[serde(default)]
    pub runs: u32,
    /// How many findings reached each step; a step none reached is left out.
    #[serde(default)]
    pub reached: BTreeMap<String, u32>,
    /// How many findings each step dropped for good; a step that dropped none is left out.
    #[serde(default)]
    pub dropped_at: BTreeMap<String, u32>,
    /// How many were posted.
    #[serde(default)]
    pub posted: u32,
}

/// One step of [`Flows`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct FlowStep {
    /// The step's name.
    pub step: String,
    /// How many findings reached it.
    #[serde(default)]
    pub reached: u32,
    /// The findings it dropped, by cause, the most first.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub dropped: Vec<Cause>,
}

/// The findings one step dropped for one cause.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Cause {
    /// The cause, `unstated` when the step gave none.
    pub cause: String,
    /// How many.
    #[serde(default)]
    pub count: u32,
    /// A few of them.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub examples: Vec<Example>,
}

/// The findings posted, by the outcome read of their comments.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Posted {
    /// How many.
    #[serde(default)]
    pub count: u32,
    /// By outcome, the most first; `unread` before any reading.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub outcomes: Vec<Outcome>,
}

/// The posted findings whose comments had one outcome.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Outcome {
    /// The outcome, such as `resolved`.
    pub outcome: String,
    /// How many.
    #[serde(default)]
    pub count: u32,
    /// A few of them.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub examples: Vec<Example>,
}

/// One finding named in [`Flows`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Example {
    /// Its run's folder relative to the home.
    pub run: String,
    /// The finding's id.
    pub id: String,
    /// Its title's first 300 characters.
    #[serde(default)]
    pub title: Option<String>,
}

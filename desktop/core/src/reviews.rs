//! `reviews --json`: the queue, with why each queued pull request is or is not about to be
//! reviewed, the ACK waits, and `identity accept`'s answer.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::{Contract, PrNumber, Timestamp};

#[cfg(test)]
use crate::strategy::few;
#[cfg(test)]
use proptest_derive::Arbitrary;

/// The latest reviews, newest first, and the queue the last tick listed.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Reviews {
    /// The shape this was read as.
    pub schema_version: u32,
    /// The most recently reviewed pull requests, up to `reviews --limit`.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub reviews: Vec<Review>,
    /// The open pull requests the last tick listed, in the order oakagent gives them.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub queue: Vec<Queued>,
    /// When the last tick listed the open pull requests; `None` from an oakagent that does not
    /// say.
    #[serde(default)]
    pub open: Option<Open>,
    /// Every recorded ACK wait of a pull request still queued; `None` from an oakagent that
    /// does not list them.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "proptest::option::of(few())"))]
    pub ack_waits: Option<Vec<Waiting>>,
}

/// One pull request's ACK wait, as the last tick that looked at it recorded.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Waiting {
    /// The repository, `owner/name`.
    #[serde(default)]
    pub repo: Option<String>,
    /// The pull request.
    #[serde(default)]
    pub number: Option<PrNumber>,
    /// The head the reasons are about.
    #[serde(default)]
    pub head: Option<String>,
    /// Whether `head` is the head queued now; `None` from an oakagent that does not say.
    #[serde(default)]
    pub current: Option<bool>,
    /// Each reason, such as `head not quiet yet`.
    #[serde(default)]
    pub reasons: Vec<String>,
    /// Who acts next on each reason, by reason; empty from an oakagent that does not say.
    #[serde(default)]
    pub party: BTreeMap<String, Party>,
}

/// Who acts next on a reason an ACK waits for.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(rename_all = "lowercase")]
pub enum Party {
    /// The pull request's author: findings to answer or review points still open.
    Author,
    /// Nobody: the head has to stay quiet for a while.
    Time,
    /// Nobody, ever: this pull request gets no ACK.
    Never,
    /// Whoever runs oakagent: no tick and no reply ends the wait.
    Operator,
    /// oakagent itself, at a later tick; also a party this reader does not know.
    #[default]
    #[serde(other)]
    Agent,
}

/// The outcome of `identity accept REPO NUMBER`: the change of identity a person accepted, so
/// the head is reviewed again at the next tick.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Accepted {
    /// The shape this was read as.
    pub schema_version: u32,
    /// The pull request, `owner/name#number`.
    pub pr: String,
    /// The head whose commits were accepted.
    pub head: Option<String>,
    /// Each change of identity accepted, as the review said it.
    #[serde(default)]
    pub accepted: Vec<String>,
}

impl Contract for Accepted {
    const SCHEMA_VERSION: u32 = 1;
}

/// When the last tick listed the open pull requests.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(default)]
pub struct Open {
    /// When the tick last listed open pull requests.
    pub at: Option<Timestamp>,
}

impl Contract for Reviews {
    const SCHEMA_VERSION: u32 = 1;
}

/// One pull request's last review.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Review {
    /// The repository, `owner/name`.
    #[serde(default)]
    pub repo: Option<String>,
    /// The pull request.
    #[serde(default)]
    pub number: Option<PrNumber>,
    /// The head it reviewed.
    #[serde(default)]
    pub head: Option<String>,
    /// How the review ended; `None` for an entry with no status yet.
    #[serde(default)]
    pub status: Option<ReviewStatus>,
    /// When it ended.
    #[serde(default)]
    pub reviewed_at: Option<Timestamp>,
    /// The comments it posted, when it posted any.
    #[serde(default)]
    pub posted: Option<u64>,
    /// The ACK oakagent wrote on the pull request, at this head or an earlier one.
    #[serde(default)]
    pub ack: Option<Ack>,
    /// Why the head the last tick looked at has no ACK; `None` once it has one, or before a tick
    /// looked, or from an oakagent that does not say.
    #[serde(default)]
    pub ack_wait: Option<AckWait>,
}

/// How a review ended, as the ledger records it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(rename_all = "lowercase")]
pub enum ReviewStatus {
    /// It found nothing to say.
    Clean,
    /// It posted its findings.
    Published,
    /// Earlier comments already carry its findings.
    Covered,
    /// Its findings wait to be posted.
    Pending,
    /// It failed and will be tried again.
    Failed,
    /// A push made its head old before it ended.
    Outdated,
    /// A status this reader does not know.
    #[serde(other)]
    #[cfg_attr(test, proptest(skip))]
    Unknown,
}

/// Why a pull request's head has no ACK yet, as the last tick that looked at it found.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct AckWait {
    /// The head the reasons are about, which a later push leaves behind.
    #[serde(default)]
    pub head: Option<String>,
    /// Each reason, such as `head not quiet yet` or `2 review points open`.
    #[serde(default)]
    pub reasons: Vec<String>,
    /// Who acts next on each reason, by reason; empty from an oakagent that does not say.
    #[serde(default)]
    pub party: BTreeMap<String, Party>,
}

/// The ACK oakagent wrote on a pull request.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Ack {
    /// The ACK's kind, such as `ACK`.
    #[serde(default)]
    pub kind: Option<String>,
    /// The head it was written for.
    #[serde(default)]
    pub head: Option<String>,
    /// Whether it was posted.
    #[serde(default)]
    pub posted: bool,
}

/// One open pull request in the queue.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Queued {
    /// The repository, `owner/name`.
    #[serde(default)]
    pub repo: Option<String>,
    /// The pull request.
    #[serde(default)]
    pub number: Option<PrNumber>,
    /// Whether it is a draft.
    #[serde(default)]
    pub draft: bool,
    /// Its author's login.
    #[serde(default)]
    pub author: Option<String>,
    /// Why it is or is not about to be reviewed; `None` from an oakagent that does not say.
    #[serde(default)]
    pub reason: Option<QueueReason>,
    /// When a failed review is tried again, for [`QueueReason::Backoff`].
    #[serde(default)]
    pub retry_after: Option<Timestamp>,
}

/// Why a queued pull request is or is not about to be reviewed, computed when it was listed.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(rename_all = "kebab-case")]
pub enum QueueReason {
    /// This home never reviewed it; it will be when its turn comes.
    New,
    /// This home reviewed an earlier head; the new one will be when its turn comes.
    NewHead,
    /// It will be reviewed when its turn comes, from an oakagent that does not tell new from
    /// new-head.
    Due,
    /// It was reviewed at this head under the current recipe.
    Reviewed,
    /// A validated result waits to be posted.
    PendingPost,
    /// A review failed and waits until `retry_after`.
    Backoff,
    /// Reviews failed too often at this head.
    Exhausted,
    /// A review in parts was cut and still owes chunks.
    Cut,
    /// The daily token cap is reached.
    Budget,
    /// It waits for the per-day re-review cap.
    RecipeCap,
    /// Its head has not settled.
    Settling,
    /// A review in parts still owes coverage.
    CoverageOwed,
    /// No head was recorded for it yet.
    Unknown,
    /// A reason this reader does not know.
    #[serde(other)]
    #[cfg_attr(test, proptest(skip))]
    Other,
}

impl QueueReason {
    /// Every reason this reader knows, in the order a queue is grouped by.
    pub const ALL: [Self; 14] = [
        Self::New,
        Self::NewHead,
        Self::Due,
        Self::PendingPost,
        Self::Backoff,
        Self::Cut,
        Self::CoverageOwed,
        Self::Settling,
        Self::RecipeCap,
        Self::Budget,
        Self::Exhausted,
        Self::Reviewed,
        Self::Unknown,
        Self::Other,
    ];

    /// Returns the reason as oakagent writes it, or `other` for one this reader does not know.
    pub const fn name(self) -> &'static str {
        match self {
            Self::New => "new",
            Self::NewHead => "new-head",
            Self::Due => "due",
            Self::Reviewed => "reviewed",
            Self::PendingPost => "pending-post",
            Self::Backoff => "backoff",
            Self::Exhausted => "exhausted",
            Self::Cut => "cut",
            Self::Budget => "budget",
            Self::RecipeCap => "recipe-cap",
            Self::Settling => "settling",
            Self::CoverageOwed => "coverage-owed",
            Self::Unknown => "unknown",
            Self::Other => "other",
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_reason_reads_back_from_its_name_and_a_new_one_is_other() {
        for reason in QueueReason::ALL {
            let read: QueueReason = serde_json::from_value(reason.name().into()).unwrap();
            assert_eq!(read, reason);
        }
        let new: QueueReason = serde_json::from_value("moon-phase".into()).unwrap();
        assert_eq!(new, QueueReason::Other);
    }
}

//! `events --json`: the feed of stages, ticks, fix rounds and GitHub writes, paged by a cursor.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::status::{Counts, TickOutcome};
use crate::{ChainHash, Contract, Cursor, PrNumber, RequestId, RunId, Score, Timestamp};

#[cfg(test)]
use crate::strategy::{few, finite, maybe_finite, phases};
#[cfg(test)]
use proptest_derive::Arbitrary;

/// One page of events, oldest first.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Events {
    /// The shape this was read as.
    pub schema_version: u32,
    /// The events after the cursor asked with, or the newest ones without one.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub events: Vec<Event>,
    /// The cursor to ask with next.
    pub next: Cursor,
    /// Whether events after the cursor asked with were rotated away, or the feed restarted.
    #[serde(default)]
    pub lost: bool,
}

impl Contract for Events {
    const SCHEMA_VERSION: u32 = 1;
}

/// One event, with its time and its place in the feed.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Event {
    /// Its place in the feed, one more than the event before.
    pub seq: Cursor,
    /// When it was written.
    pub at: Timestamp,
    /// The event's data, keyed by its `kind`.
    #[serde(flatten)]
    pub kind: EventKind,
}

/// The data of an event; the variant is the event's `kind`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(tag = "kind", rename_all = "kebab-case")]
pub enum EventKind {
    /// A tick took the lock.
    TickStarted,
    /// A tick ended.
    TickEnded {
        /// How it ended.
        #[serde(flatten)]
        outcome: TickOutcome,
        /// Its review tallies, for a tick that finished.
        #[serde(default)]
        counts: Option<Counts>,
    },
    /// A stage began an attempt.
    StageStarted(Attempt),
    /// A stage's attempt ended.
    StageEnded {
        /// The attempt.
        #[serde(flatten)]
        attempt: Attempt,
        /// How it ended.
        outcome: StageOutcome,
        /// How long it took, in seconds, without the wait for a slot.
        #[serde(default)]
        #[cfg_attr(test, proptest(strategy = "finite()"))]
        secs: f64,
        /// How long it waited for a slot before it ran, in seconds; `None` from an oakagent
        /// that does not say.
        #[serde(default)]
        #[cfg_attr(test, proptest(strategy = "maybe_finite()"))]
        queued_secs: Option<f64>,
        /// Seconds its sandbox session spent in each phase, such as `create`, `upload` and
        /// `teardown`; empty from an oakagent or a sandbox that does not say.
        #[serde(default)]
        #[cfg_attr(test, proptest(strategy = "phases()"))]
        phases: BTreeMap<String, f64>,
    },
    /// A stage's attempt waits for a free sandbox slot.
    SlotWaiting(Attempt),
    /// A review of one pull request began.
    ReviewStarted {
        /// The repository, `owner/name`.
        repo: String,
        /// The pull request.
        number: PrNumber,
        /// The head reviewed.
        #[serde(default)]
        head: Option<String>,
    },
    /// A review of one pull request ended.
    ReviewEnded {
        /// The repository, `owner/name`.
        repo: String,
        /// The pull request.
        number: PrNumber,
        /// How it ended.
        outcome: ReviewOutcome,
        /// How long it took, in seconds.
        #[serde(default)]
        #[cfg_attr(test, proptest(strategy = "finite()"))]
        secs: f64,
    },
    /// A pull request was passed over because another process holds its lock.
    LockHeld {
        /// The repository, `owner/name`.
        #[serde(default)]
        repo: Option<String>,
        /// The pull request.
        #[serde(default)]
        number: Option<PrNumber>,
    },
    /// The tick reviewed fewer pull requests at once for want of memory.
    MemoryShed {
        /// The share of memory free, in percent.
        #[serde(default)]
        #[cfg_attr(test, proptest(strategy = "maybe_finite()"))]
        free_pct: Option<f64>,
        /// How many pull requests it reviews at once now.
        #[serde(default)]
        width: Option<u32>,
    },
    /// The token budget of a stage or of a pull request ran out.
    BudgetHit {
        /// The stage whose budget ran out.
        #[serde(default)]
        stage: Option<String>,
        /// The repository whose pull request's budget ran out.
        #[serde(default)]
        repo: Option<String>,
        /// That pull request.
        #[serde(default)]
        number: Option<PrNumber>,
    },
    /// The free disk fell to its floor, under which ticks stop.
    DiskFloor {
        /// The free space, in GB.
        #[serde(default)]
        #[cfg_attr(test, proptest(strategy = "maybe_finite()"))]
        free_gb: Option<f64>,
    },
    /// A fix round was judged.
    FixRound {
        /// The repository, `owner/name`.
        repo: String,
        /// The pull request or issue.
        number: PrNumber,
        /// The comment that asked for the fix.
        request: RequestId,
        /// The run's folder name.
        run: RunId,
        /// The round's number, from 1.
        round: u32,
        /// The lowest judge score; `None` when no judge ran.
        #[serde(default)]
        lowest: Option<Score>,
        /// Whether the gate passed the round.
        #[serde(default)]
        passed: bool,
    },
    /// A write was sent to GitHub, or failed.
    GithubWrite {
        /// The HTTP method.
        method: String,
        /// The request's path.
        path: String,
        /// Whether it was sent.
        outcome: WriteOutcome,
        /// The hash of its record in the audit log.
        record: ChainHash,
    },
    /// A kind this reader does not know.
    #[serde(other)]
    #[cfg_attr(test, proptest(skip))]
    Unknown,
}

/// One attempt of a stage.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Attempt {
    /// The stage, such as `review-curate` or `fix-judge`.
    pub stage: String,
    /// The model it runs with.
    #[serde(default)]
    pub model: Option<String>,
    /// The repository it works on.
    #[serde(default)]
    pub repo: Option<String>,
    /// The attempt's number, from 1.
    #[serde(default)]
    pub attempt: u32,
    /// The attempt's folder under the home.
    #[serde(default)]
    pub run: Option<String>,
}

/// How a stage's attempt ended.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(rename_all = "lowercase")]
pub enum StageOutcome {
    /// Its execution was recorded.
    Ok,
    /// It failed with a reason.
    Failed,
    /// It stopped without one, such as at a deadline.
    Cut,
    /// An outcome this reader does not know.
    #[serde(other)]
    #[cfg_attr(test, proptest(skip))]
    Unknown,
}

/// How a review of one pull request ended.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(rename_all = "kebab-case")]
pub enum ReviewOutcome {
    /// Its comments were posted.
    Published,
    /// A validated result waits to be posted.
    Pending,
    /// It found nothing to say.
    Clean,
    /// An earlier review already covers the head.
    Covered,
    /// It failed.
    Failed,
    /// Something outside the review put it off.
    Deferred,
    /// It was passed over.
    Skipped,
    /// It stopped at a deadline with parts left.
    Cut,
    /// Another review held a resource it needed.
    Busy,
    /// The provider was down.
    Outage,
    /// It crashed.
    Crashed,
    /// GitHub's rate limit stopped it.
    RateLimit,
    /// The tick stopped before it ended.
    Stopped,
    /// An outcome this reader does not know.
    #[serde(other)]
    #[cfg_attr(test, proptest(skip))]
    Unknown,
}

/// Whether a GitHub write was sent.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(rename_all = "lowercase")]
pub enum WriteOutcome {
    /// GitHub accepted it.
    Sent,
    /// It failed.
    Failed,
    /// An outcome this reader does not know.
    #[serde(other)]
    #[cfg_attr(test, proptest(skip))]
    Unknown,
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::parse;

    #[test]
    fn an_unknown_kind_is_read_as_unknown() {
        let page = r#"{"schema_version": 1, "next": 3, "events": [
            {"seq": 3, "at": "2026-11-22T10:00:00+00:00", "kind": "moon-landed", "crew": 3}
        ]}"#;
        let read: Events = parse(page).unwrap();
        assert_eq!(read.events[0].kind, EventKind::Unknown);
        assert_eq!(read.next, Cursor(3));
    }
}

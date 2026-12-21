//! `status --json`: the last tick, the tick lock and free disk space.

use serde::{Deserialize, Serialize};

use crate::{Contract, Timestamp};

#[cfg(test)]
use crate::strategy::finite;
#[cfg(test)]
use proptest_derive::Arbitrary;

/// The health of the home and the figures behind it.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(from = "raw::Status", into = "raw::Status")]
pub struct Status {
    /// The shape this was read as.
    pub schema_version: u32,
    /// Whether oakagent judged the home healthy.
    pub health: Health,
    /// How the last tick ended; `None` before the first.
    pub last_tick: Option<LastTick>,
    /// Who holds the tick lock.
    pub lock: TickLock,
    /// Free space on the home's disk, in GB.
    #[cfg_attr(test, proptest(strategy = "finite()"))]
    pub free_gb: f64,
    /// The free space under which the home is unhealthy, in GB.
    #[cfg_attr(test, proptest(strategy = "finite()"))]
    pub min_free_gb: f64,
    /// How long after the last tick ended the home counts as stale.
    pub stale_after_secs: u64,
    /// Pull requests whose head failed too often, waiting for a push.
    pub exhausted: Vec<String>,
}

impl Contract for Status {
    const SCHEMA_VERSION: u32 = 1;
}

/// oakagent's verdict on the home.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub enum Health {
    /// No problem found.
    Healthy,
    /// The problems found, one sentence each.
    Unhealthy(Vec<String>),
}

/// The tick lock, held by a tick or by another command that takes it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub enum TickLock {
    /// Nothing holds it.
    Free,
    /// Something holds it: a tick running since `since`, or another command when `since` is
    /// `None`.
    Held {
        /// When the running tick began.
        since: Option<Timestamp>,
        /// When the running tick last showed it is alive; `None` from an oakagent that does not
        /// say, or for a tick whose process is gone.
        heartbeat: Option<Timestamp>,
    },
}

/// How the last tick ended, and the ticks in a row that went wrong the same way.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct LastTick {
    /// When it began.
    pub started_at: Timestamp,
    /// When it ended.
    pub ended_at: Timestamp,
    /// How it ended.
    #[serde(flatten)]
    pub outcome: TickOutcome,
    /// The tick's review tallies, present once it finished.
    #[serde(default)]
    pub counts: Option<Counts>,
    /// Failed ticks in a row.
    #[serde(default)]
    pub consecutive_failures: u32,
    /// Ticks in a row that left reviews owed and started none.
    #[serde(default)]
    pub starved_ticks: u32,
    /// Ticks in a row that failed most of the reviews they finished.
    #[serde(default)]
    pub failing_ticks: u32,
    /// Ticks in a row where a check or a review crashed.
    #[serde(default)]
    pub crashing_ticks: u32,
    /// The checks the tick skipped on an error.
    #[serde(default)]
    pub skipped: Vec<String>,
    /// Ticks in a row whose feedback harvest did not finish.
    #[serde(default)]
    pub unharvested_ticks: u32,
    /// Ticks in a row that skipped a check.
    #[serde(default)]
    pub skipping_ticks: u32,
}

/// How a tick ended, read from its `outcome` field.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(tag = "outcome", rename_all = "lowercase")]
pub enum TickOutcome {
    /// It ran to its end.
    Ok,
    /// It raised; `error` is the error's text, cut short.
    Failed {
        /// The error's text.
        #[serde(default)]
        error: Option<String>,
    },
    /// It was stopped.
    Cancelled,
    /// An outcome this reader does not know.
    #[serde(other)]
    #[cfg_attr(test, proptest(skip))]
    Unknown,
}

/// The review tallies of a finished tick.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(default)]
pub struct Counts {
    /// The pull requests the tick queued.
    pub queued: u64,
    /// The reviews it started.
    pub attempted: u64,
    /// The reviews that finished.
    pub reviewed: u64,
    /// The reviews that failed.
    pub failed: u64,
    /// The reviews it posted.
    pub posted: u64,
    /// The reviews cut short.
    pub cut: u64,
    /// The reviews whose result waits to be posted.
    pub waiting: u64,
    /// The reviews that crashed.
    pub crashed: u64,
}

/// The flat shape oakagent prints, where the health and the lock are pairs of fields.
mod raw {
    use super::{Deserialize, Health, LastTick, Serialize, TickLock, Timestamp};

    #[derive(Clone, Serialize, Deserialize)]
    pub struct Status {
        schema_version: u32,
        healthy: bool,
        #[serde(default)]
        problems: Vec<String>,
        #[serde(default)]
        last_tick: Option<LastTick>,
        #[serde(default)]
        tick_lock_held: bool,
        #[serde(default)]
        running_since: Option<Timestamp>,
        #[serde(default)]
        heartbeat_at: Option<Timestamp>,
        free_gb: f64,
        min_free_gb: f64,
        stale_after_secs: u64,
        #[serde(default)]
        exhausted: Vec<String>,
    }

    impl From<Status> for super::Status {
        fn from(raw: Status) -> Self {
            Self {
                schema_version: raw.schema_version,
                health: if raw.healthy {
                    Health::Healthy
                } else {
                    Health::Unhealthy(raw.problems)
                },
                last_tick: raw.last_tick,
                lock: if raw.tick_lock_held {
                    TickLock::Held {
                        since: raw.running_since,
                        heartbeat: raw.heartbeat_at,
                    }
                } else {
                    TickLock::Free
                },
                free_gb: raw.free_gb,
                min_free_gb: raw.min_free_gb,
                stale_after_secs: raw.stale_after_secs,
                exhausted: raw.exhausted,
            }
        }
    }

    impl From<super::Status> for Status {
        fn from(status: super::Status) -> Self {
            let (healthy, problems) = match status.health {
                Health::Healthy => (true, Vec::new()),
                Health::Unhealthy(problems) => (false, problems),
            };
            let (tick_lock_held, running_since, heartbeat_at) = match status.lock {
                TickLock::Free => (false, None, None),
                TickLock::Held { since, heartbeat } => (true, since, heartbeat),
            };
            Self {
                schema_version: status.schema_version,
                healthy,
                problems,
                last_tick: status.last_tick,
                tick_lock_held,
                running_since,
                heartbeat_at,
                free_gb: status.free_gb,
                min_free_gb: status.min_free_gb,
                stale_after_secs: status.stale_after_secs,
                exhausted: status.exhausted,
            }
        }
    }
}

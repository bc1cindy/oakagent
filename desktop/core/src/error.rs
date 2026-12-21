use thiserror::Error;

/// Why a reading could not be shown, one case per state the dashboard tells apart.
#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum Error {
    /// oakagent could not be run or reached, or ended without printing anything.
    #[error("oakagent could not be reached: {0}")]
    Unreachable(String),
    /// oakagent printed something that is not the contract's JSON.
    #[error("oakagent printed what the contract does not describe: {0}")]
    Malformed(String),
    /// oakagent answered with an error object instead of the output, as `identity accept` does
    /// when it refuses.
    #[error("oakagent refused: {0}")]
    Refused(String),
    /// The output's `schema_version` is newer than this reader knows.
    #[error("schema version {schema_version} is newer than {known}, the newest this reader knows")]
    Unsupported {
        /// The version the output names.
        schema_version: u32,
        /// The newest version this reader knows.
        known: u32,
    },
    /// The audit record on 1-based `line` does not hash to itself or does not follow the one
    /// before.
    #[error("the audit log is broken at line {line}")]
    ChainBroken {
        /// The 1-based line of the first record that fails.
        line: usize,
    },
    /// The audit log does not begin with the `records` records an earlier reading held: it was
    /// cut short, or rewritten with every hash recomputed.
    #[error("the audit log lost or rewrote the {records} records an earlier reading held")]
    ChainRewritten {
        /// How many records the earlier reading held.
        records: usize,
    },
    /// The audit log starts with a link to `records` records moved aside, more than an earlier
    /// reading held, and oakagent did not check the link against the part it kept: those records
    /// may never have existed.
    #[error("the audit log claims {records} records moved aside, and nothing confirms the link")]
    LinkUnchecked {
        /// How many records the link claims were moved aside.
        records: usize,
    },
}

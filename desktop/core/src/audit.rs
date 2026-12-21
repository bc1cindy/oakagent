//! `audit --json --log`: the log of GitHub writes, with oakagent's own check of it.

use serde::Deserialize;

use crate::{ChainHash, Contract};

/// oakagent's verdict on its audit log.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum AuditState {
    /// Every record checks out, and so does the link to a part moved aside.
    Intact,
    /// A record does not check out.
    Broken,
    /// Every record kept checks out, but a write cut short left one nothing can check, or the link
    /// to a part moved aside and lost was not checked.
    Unverified,
    /// A verdict this reader does not know.
    #[serde(other)]
    Other,
}

/// How oakagent checked a rotated log's link to the part before it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum RotationLink {
    /// Against the part it kept.
    Kept,
    /// Against a pin it was given with `--pin`.
    Pinned,
    /// Not at all: the part before is gone and no pin reached it.
    Missing,
    /// A way this reader does not know.
    #[serde(other)]
    Other,
}

/// The link of a rotated log to the part before it.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct Rotated {
    /// The records before the current file's first.
    pub records: usize,
    /// The hash of the last of them.
    pub head: ChainHash,
    /// How oakagent checked the link; `None` from an oakagent that does not say.
    #[serde(default)]
    pub link: Option<RotationLink>,
}

/// The log's text, which `audit --json --log` adds so the chain is checked here, by
/// [`crate::chain::verify`], instead of trusted.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct AuditLog {
    /// The shape this was read as.
    pub schema_version: u32,
    /// The log as written, one record per line; empty when there is no log.
    pub log: String,
    /// oakagent's verdict on the same log.
    #[serde(default)]
    pub state: Option<AuditState>,
    /// The line oakagent found broken.
    #[serde(default)]
    pub broken_at: Option<usize>,
    /// Records of writes that landed and wait to be chained.
    #[serde(default)]
    pub pending: Option<u64>,
    /// Those of them a cut write left unreadable.
    #[serde(default)]
    pub unreadable: Option<u64>,
    /// Where the log links to the part moved aside, and how oakagent checked it.
    #[serde(default)]
    pub rotated: Option<Rotated>,
}

impl Contract for AuditLog {
    const SCHEMA_VERSION: u32 = 1;
}

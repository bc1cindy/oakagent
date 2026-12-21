//! `pr --json`: one pull request, its last review's findings posted, its ACK and its fix runs.

use serde::{Deserialize, Serialize};

use crate::fixes::FixRun;
use crate::reviews::Ack;
use crate::{Contract, PrNumber};

/// One pull request as the home knows it.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Pull {
    /// The shape this was read as.
    pub schema_version: u32,
    /// The repository, `owner/name`.
    pub repo: String,
    /// The pull request.
    pub number: PrNumber,
    /// Its last review; `None` when it was never reviewed.
    #[serde(default)]
    pub review: Option<PullReview>,
    /// The ACK on it.
    #[serde(default)]
    pub ack: Option<Ack>,
    /// Its fix runs, each request's latest.
    #[serde(default)]
    pub fixes: Vec<FixRun>,
}

impl Contract for Pull {
    const SCHEMA_VERSION: u32 = 1;
}

/// A pull request's last review and its findings.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct PullReview {
    /// The head it reviewed.
    pub head: Option<String>,
    /// How that head's commits changed identity, one sentence each, when that keeps their code
    /// from running and nobody accepted it yet.
    pub identity: Vec<String>,
    /// The findings posted.
    pub posted: Vec<Posted>,
}

/// A finding posted on the pull request.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct Posted {
    /// The finding's id, which the comment carrying it names.
    pub id: Option<String>,
    /// The finding's one-line title.
    pub title: Option<String>,
    /// The file commented on, relative to the repository.
    pub path: Option<String>,
    /// The line commented on.
    pub line: Option<u64>,
}

//! `comments --json`: every comment oakagent posted, with how its pull request's people took it.

use serde::{Deserialize, Serialize};

use crate::{Contract, PrNumber};

#[cfg(test)]
use crate::strategy::few;
#[cfg(test)]
use proptest_derive::Arbitrary;

/// The comments posted, newest first, on every pull request or on the one asked for.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Comments {
    /// The shape this was read as.
    pub schema_version: u32,
    /// The comments, up to `--limit`.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub comments: Vec<Comment>,
}

impl Contract for Comments {
    const SCHEMA_VERSION: u32 = 1;
}

/// One comment oakagent posted, with the replies and outcome it drew.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Comment {
    /// The comment's key in the ledger, such as `acme/widget#5:c123`.
    pub key: String,
    /// The repository, `owner/name`.
    pub repo: String,
    /// The pull request.
    pub number: PrNumber,
    /// The id of the finding it says, as the run's final list names it.
    #[serde(default)]
    pub finding: Option<String>,
    /// The file it is on.
    #[serde(default)]
    pub path: Option<String>,
    /// The line it is on.
    #[serde(default)]
    pub line: Option<u64>,
    /// How it was taken; `None` before it is labelled.
    #[serde(default)]
    pub outcome: Option<Outcome>,
    /// Whether its thread was resolved.
    #[serde(default)]
    pub resolved: Option<bool>,
    /// How many replies its thread got.
    #[serde(default)]
    pub replies: Option<u64>,
    /// The last reply in its thread.
    #[serde(default)]
    pub last_reply: Option<Reply>,
}

/// The last reply in a comment's thread.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Reply {
    /// Who wrote it.
    #[serde(default)]
    pub user: Option<String>,
    /// Its first 300 characters.
    #[serde(default)]
    pub body: Option<String>,
}

/// How the pull request's people took a comment.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(rename_all = "kebab-case")]
pub enum Outcome {
    /// Its thread was resolved.
    Resolved,
    /// Someone agreed with it.
    Ack,
    /// Someone objected to it.
    Pushback,
    /// Nobody said anything either way.
    NoSignal,
    /// Nobody answered it and the pull request moved on.
    StaleUnanswered,
    /// An outcome this reader does not know.
    #[serde(other)]
    #[cfg_attr(test, proptest(skip))]
    Other,
}

impl Outcome {
    /// Every outcome this reader knows.
    pub const ALL: [Self; 5] = [
        Self::Resolved,
        Self::Ack,
        Self::Pushback,
        Self::NoSignal,
        Self::StaleUnanswered,
    ];

    /// Returns the outcome as oakagent writes it.
    pub const fn name(self) -> &'static str {
        match self {
            Self::Resolved => "resolved",
            Self::Ack => "ack",
            Self::Pushback => "pushback",
            Self::NoSignal => "no-signal",
            Self::StaleUnanswered => "stale-unanswered",
            Self::Other => "other",
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::parse;

    #[test]
    fn unknown_labels_are_other_and_nulls_are_none() {
        let page = r#"{"schema_version": 1, "total": 1, "comments": [
            {"key": "acme/widget#5:c1", "repo": "acme/widget", "number": 5,
             "outcome": "shrugged", "resolved": null, "last_reply": null}
        ]}"#;
        let read: Comments = parse(page).unwrap();
        let comment = &read.comments[0];
        assert_eq!(comment.outcome, Some(Outcome::Other));
        assert_eq!((comment.resolved, comment.replies), (None, None));
    }
}

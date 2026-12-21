//! `mentions --json`: the recorded mentions of the bot, newest first, each `@bot fix` with the
//! state of the fix it asked for.

use serde::{Deserialize, Serialize};

use crate::fixes::LiveState;
use crate::{Contract, PrNumber, Timestamp};

#[cfg(test)]
use crate::strategy::few;
#[cfg(test)]
use proptest_derive::Arbitrary;

/// The mentions, newest first.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Mentions {
    /// The shape this was read as.
    pub schema_version: u32,
    /// The newest mentions the record holds, as many as `--limit` asked for.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub mentions: Vec<Mention>,
}

impl Contract for Mentions {
    const SCHEMA_VERSION: u32 = 1;
}

/// One comment that mentions the bot.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Mention {
    /// The repository, `owner/name`.
    #[serde(default)]
    pub repo: Option<String>,
    /// The pull request or issue it was made on.
    #[serde(default)]
    pub number: Option<PrNumber>,
    /// Where it was written, such as `comment` or `review`.
    #[serde(default)]
    pub kind: Option<String>,
    /// Its author's login.
    #[serde(default)]
    pub author: Option<String>,
    /// When it was written.
    #[serde(default)]
    pub at: Option<Timestamp>,
    /// Its page on GitHub.
    #[serde(default)]
    pub url: Option<String>,
    /// Its first spoken line, at most 140 characters.
    #[serde(default)]
    pub said: Option<String>,
    /// Whether the bot has read it.
    #[serde(default)]
    pub read: bool,
    /// The fix it asked for; `None` unless it says `@bot fix`.
    #[serde(default)]
    pub fix: Option<MentionFix>,
}

/// The fix a mention asked for. A fix no run took yet carries only `state` and `rounds`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct MentionFix {
    /// How far it got.
    pub state: FixState,
    /// How many rounds were judged.
    #[serde(default)]
    pub rounds: u32,
    /// Why its run stopped before the gate decided, such as `ceiling`.
    #[serde(default)]
    pub stop: Option<String>,
    /// The error that ended its run.
    #[serde(default)]
    pub error: Option<String>,
    /// How far its action on GitHub got.
    #[serde(default)]
    pub live: Option<LiveState>,
    /// The pull request it opened.
    #[serde(default)]
    pub pr_url: Option<String>,
    /// The reply it posted.
    #[serde(default)]
    pub reply_url: Option<String>,
}

/// How far a requested fix got, read from oakagent's `state`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(from = "String", into = "String")]
pub enum FixState {
    /// No run took it yet.
    Waiting,
    /// Its author may not start a fix.
    Untrusted,
    /// Its run goes on.
    Running,
    /// Its run ended with this decision, such as `not ready` or `question`.
    Decided(
        #[cfg_attr(
            test,
            proptest(
                filter = "|d| ![\"waiting\", \"untrusted\", \"running\"].contains(&d.as_str())"
            )
        )]
        String,
    ),
}

impl From<String> for FixState {
    fn from(state: String) -> Self {
        match state.as_str() {
            "waiting" => Self::Waiting,
            "untrusted" => Self::Untrusted,
            "running" => Self::Running,
            _ => Self::Decided(state),
        }
    }
}

impl From<FixState> for String {
    fn from(state: FixState) -> Self {
        match state {
            FixState::Waiting => "waiting".into(),
            FixState::Untrusted => "untrusted".into(),
            FixState::Running => "running".into(),
            FixState::Decided(decision) => decision,
        }
    }
}

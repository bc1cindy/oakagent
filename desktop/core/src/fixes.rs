//! `fixes --json`: each fix request's latest run, its stage while it runs, and its actions on
//! GitHub.

use serde::{Deserialize, Serialize};

use crate::{Contract, PrNumber, RequestId, RunId};

#[cfg(test)]
use crate::strategy::few;
#[cfg(test)]
use proptest_derive::Arbitrary;

/// The fix runs, the most recently started first.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub struct Fixes {
    /// The shape this was read as.
    pub schema_version: u32,
    /// One run per request: its latest. An older oakagent lists only the latest request per
    /// pull request.
    #[serde(default)]
    #[cfg_attr(test, proptest(strategy = "few()"))]
    pub fixes: Vec<FixRun>,
}

impl Contract for Fixes {
    const SCHEMA_VERSION: u32 = 1;
}

/// A request's latest fix run.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(from = "raw::FixRun", into = "raw::FixRun")]
pub struct FixRun {
    /// The repository, `owner/name`; `None` when the run kept no request.
    pub repo: Option<String>,
    /// The pull request or issue the request was made on.
    pub number: Option<PrNumber>,
    /// The comment that asked.
    pub request: Option<RequestId>,
    /// The run's folder name.
    pub run: RunId,
    /// The run's folder on the machine oakagent runs on.
    pub path: String,
    /// Whether the run goes on or how it ended.
    pub state: RunState,
    /// The stage a running run started last, such as `fix-generate-3`; `None` once it ended, or
    /// from an oakagent that does not say.
    pub stage: Option<String>,
    /// How many rounds were judged.
    pub rounds: u32,
    /// The fix's actions on GitHub; `None` when it never acted there, or from an oakagent that
    /// does not say.
    pub live: Option<Live>,
}

/// A fix's actions on GitHub. A value is `None` when oakagent did not give it.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(default)]
pub struct Live {
    /// How far the action got.
    pub state: Option<LiveState>,
    /// The pull request it opened or amended.
    pub pr: Option<LivePull>,
    /// The reply it posted.
    pub reply_url: Option<String>,
}

/// How far a fix's action on GitHub got.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(rename_all = "lowercase")]
pub enum LiveState {
    /// It is to be taken.
    Planned,
    /// It was taken.
    Done,
    /// GitHub or a check refused it.
    Refused,
    /// It was given up.
    Abandoned,
    /// A state this reader does not know.
    #[serde(other)]
    #[cfg_attr(test, proptest(skip))]
    Unknown,
}

/// The pull request a fix opened or amended.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
#[serde(default)]
pub struct LivePull {
    /// The repository, `owner/name`.
    pub repo: Option<String>,
    /// The pull request's number.
    pub number: Option<PrNumber>,
    /// The pull request's page on GitHub.
    pub url: Option<String>,
}

/// Whether a fix run goes on, or how it ended.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(Arbitrary))]
pub enum RunState {
    /// No outcome recorded yet.
    Running,
    /// The run recorded an outcome.
    Ended {
        /// The run's decision, such as `would open a draft PR` or `not ready`; never `running`.
        #[cfg_attr(test, proptest(filter = "|d| d != raw::RUNNING"))]
        decision: String,
        /// Why it stopped before deciding by the gate, such as `ceiling`.
        stop: Option<String>,
        /// The error that ended it, for a run that failed.
        error: Option<String>,
    },
}

/// The flat shape oakagent prints, where the state is `state`, `stop` and `error`.
mod raw {
    use super::{Deserialize, Live, PrNumber, RequestId, RunId, RunState, Serialize};

    /// The `state` of a run with no outcome yet.
    pub const RUNNING: &str = "running";

    #[derive(Clone, Serialize, Deserialize)]
    pub struct FixRun {
        #[serde(default)]
        repo: Option<String>,
        #[serde(default)]
        number: Option<PrNumber>,
        #[serde(default)]
        request: Option<RequestId>,
        run: RunId,
        #[serde(default)]
        path: String,
        #[serde(default)]
        state: Option<String>,
        #[serde(default)]
        stop: Option<String>,
        #[serde(default)]
        error: Option<String>,
        #[serde(default)]
        stage: Option<String>,
        #[serde(default)]
        rounds: u32,
        #[serde(default)]
        live: Option<Live>,
    }

    impl From<FixRun> for super::FixRun {
        fn from(raw: FixRun) -> Self {
            let state = match raw.state {
                Some(state) if state == RUNNING => RunState::Running,
                decision => RunState::Ended {
                    decision: decision.unwrap_or_default(),
                    stop: raw.stop,
                    error: raw.error,
                },
            };
            Self {
                repo: raw.repo,
                number: raw.number,
                request: raw.request,
                run: raw.run,
                path: raw.path,
                state,
                stage: raw.stage,
                rounds: raw.rounds,
                live: raw.live,
            }
        }
    }

    impl From<super::FixRun> for FixRun {
        fn from(run: super::FixRun) -> Self {
            let (state, stop, error) = match run.state {
                RunState::Running => (RUNNING.to_owned(), None, None),
                RunState::Ended {
                    decision,
                    stop,
                    error,
                } => (decision, stop, error),
            };
            Self {
                repo: run.repo,
                number: run.number,
                request: run.request,
                run: run.run,
                path: run.path,
                state: Some(state),
                stop,
                error,
                stage: run.stage,
                rounds: run.rounds,
                live: run.live,
            }
        }
    }
}

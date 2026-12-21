//! Reads and checks oakagent's reports on its home, from the `--json` output of its commands.
//!
//! Each output is one JSON object whose `schema_version` names its shape. The version goes up only
//! when a field changes meaning or goes away, so [`parse`] reads any version up to the one a type
//! knows, ignores fields it does not know, and refuses a newer version instead of misreading it.
//! A command that refuses may print `{"schema_version": 1, "error": "..."}`, which reads as
//! [`Error::Refused`] whatever the type asked for.

pub mod audit;
pub mod chain;
pub mod comments;
pub mod config;
mod error;
pub mod events;
pub mod fixes;
pub mod history;
mod ids;
pub mod logs;
pub mod mentions;
pub mod operation;
pub mod pins;
pub mod poll;
pub mod pull;
pub mod rejudged;
pub mod reviews;
pub mod runs;
pub mod source;
pub mod status;

use serde::de::DeserializeOwned;
use serde_json::Value;

pub use chain::Chain;
pub use comments::Comments;
pub use config::Config;
pub use error::Error;
pub use events::{Event, EventKind, Events};
pub use fixes::Fixes;
pub use history::History;
pub use ids::{
    ChainHash, Cursor, PrNumber, RepoName, RequestId, RunId, Score, Timestamp, days_from_civil,
};
pub use logs::Logs;
pub use mentions::Mentions;
pub use operation::Operation;
pub use pins::Pins;
pub use poll::{Pinning, Poller, Update};
pub use pull::Pull;
pub use rejudged::Rejudged;
pub use reviews::{Accepted, Reviews};
pub use runs::{Flows, RunFlow, Runs};
pub use source::{Local, Oakagent, Source, Ssh};
pub use status::Status;

/// An output of the contract, with the newest shape this crate reads.
pub trait Contract: DeserializeOwned {
    /// The newest `schema_version` this type reads.
    const SCHEMA_VERSION: u32;
}

/// Reads one contract output.
///
/// # Errors
///
/// [`Error::Malformed`] when `text` is not a JSON object with an integer `schema_version` in
/// the shape of `T`, [`Error::Unsupported`] when its version is newer than
/// [`Contract::SCHEMA_VERSION`], and [`Error::Refused`] with oakagent's message when it holds an
/// `error`.
pub fn parse<T: Contract>(text: &str) -> Result<T, Error> {
    let value: Value = serde_json::from_str(text).map_err(|error| malformed(&error))?;
    let version = value
        .get("schema_version")
        .and_then(Value::as_u64)
        .ok_or_else(|| Error::Malformed("no integer schema_version".into()))?;
    if version > u64::from(T::SCHEMA_VERSION) {
        return Err(Error::Unsupported {
            schema_version: u32::try_from(version).unwrap_or(u32::MAX),
            known: T::SCHEMA_VERSION,
        });
    }
    if let Some(error) = value.get("error").and_then(Value::as_str) {
        return Err(Error::Refused(error.to_owned()));
    }
    T::deserialize(value).map_err(|error| malformed(&error))
}

/// Returns a JSON error as the contract's.
fn malformed(error: &serde_json::Error) -> Error {
    Error::Malformed(error.to_string())
}

/// Value generators for the property tests, kept small: the contract's lists nest three deep.
#[cfg(test)]
pub(crate) mod strategy {
    use proptest::prelude::*;

    /// Generates finite floats only: JSON has no NaN or infinity.
    pub fn finite() -> impl Strategy<Value = f64> {
        proptest::num::f64::NORMAL | proptest::num::f64::ZERO | proptest::num::f64::SUBNORMAL
    }

    /// Generates an absent value or a finite float.
    pub fn maybe_finite() -> impl Strategy<Value = Option<f64>> {
        proptest::option::of(finite())
    }

    /// Generates an absent interval or one with finite ends.
    pub fn maybe_interval() -> impl Strategy<Value = Option<[f64; 2]>> {
        proptest::option::of([finite(), finite()])
    }

    /// Generates at most two phases of a sandbox session, each with its seconds.
    pub fn phases() -> impl Strategy<Value = std::collections::BTreeMap<String, f64>> {
        proptest::collection::btree_map("[a-z]{1,8}", finite(), 0..3)
    }

    /// Generates a list of at most three items.
    pub fn few<T: Arbitrary>() -> impl Strategy<Value = Vec<T>> {
        proptest::collection::vec(any::<T>(), 0..4)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_newer_schema_is_refused_and_an_older_one_read() {
        let newer = r#"{"schema_version": 2, "files": []}"#;
        assert_eq!(
            parse::<Logs>(newer).unwrap_err(),
            Error::Unsupported {
                schema_version: 2,
                known: 1
            }
        );
        let older = r#"{"schema_version": 0, "files": []}"#;
        assert_eq!(parse::<Logs>(older).unwrap().schema_version, 0);
    }

    #[test]
    fn an_error_object_is_a_refusal_once_its_version_is_known() {
        let refused = r#"{"schema_version": 1, "error": "no GitHub token"}"#;
        assert_eq!(
            parse::<Logs>(refused).unwrap_err(),
            Error::Refused("no GitHub token".into())
        );
        let newer = r#"{"schema_version": 2, "error": "a newer refusal"}"#;
        assert!(matches!(
            parse::<Logs>(newer),
            Err(Error::Unsupported { .. })
        ));
        assert!(parse::<Logs>(r#"{"schema_version": 1, "files": []}"#).is_ok());
    }

    #[test]
    fn output_without_a_schema_version_is_malformed() {
        assert!(matches!(
            parse::<Logs>(r#"{"files": []}"#),
            Err(Error::Malformed(_))
        ));
        assert!(matches!(
            parse::<Logs>("not json"),
            Err(Error::Malformed(_))
        ));
    }

    mod round_trip {
        use proptest::prelude::*;
        use serde::Serialize;
        use serde::de::DeserializeOwned;

        use crate::{
            Accepted, Comments, Events, Fixes, Logs, Mentions, Operation, Rejudged, Reviews, Status,
        };

        fn same<T: Serialize + DeserializeOwned + PartialEq + std::fmt::Debug>(value: &T) {
            let text = serde_json::to_string(value).unwrap();
            assert_eq!(&serde_json::from_str::<T>(&text).unwrap(), value, "{text}");
        }

        proptest! {
            #[test]
            fn status(value: Status) { same(&value); }

            #[test]
            fn fixes(value: Fixes) { same(&value); }

            #[test]
            fn events(value: Events) { same(&value); }

            #[test]
            fn logs(value: Logs) { same(&value); }

            #[test]
            fn mentions(value: Mentions) { same(&value); }

            #[test]
            fn reviews(value: Reviews) { same(&value); }

            #[test]
            fn comments(value: Comments) { same(&value); }

            #[test]
            fn accepted(value: Accepted) { same(&value); }

            #[test]
            fn operation(value: Operation) { same(&value); }

            #[test]
            fn rejudged(value: Rejudged) { same(&value); }

            #[test]
            fn runs(value: crate::runs::Runs) { same(&value); }

            #[test]
            fn run_flow(value: crate::runs::RunFlow) { same(&value); }

            #[test]
            fn flows(value: crate::runs::Flows) { same(&value); }

            #[test]
            fn history(value: crate::history::History) { same(&value); }
        }
    }
}

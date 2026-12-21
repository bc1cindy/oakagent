//! `config --json`: the configuration in use, with every default filled in.

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

use crate::Contract;

/// The configuration, section by section, as oakagent loaded it.
///
/// The sections and keys are oakagent's to add, so they stay JSON instead of fields this crate
/// would have to follow.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Config {
    /// The shape this was read as.
    pub schema_version: u32,
    /// Each section of `config.json` under its name, such as `ack` or `review`; `mode` is text.
    #[serde(default)]
    pub config: Map<String, Value>,
}

impl Contract for Config {
    const SCHEMA_VERSION: u32 = 1;
}

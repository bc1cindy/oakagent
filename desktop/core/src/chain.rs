//! The audit log's hash chain, checked here instead of trusted from `audit --json`.
//!
//! oakagent appends one JSON record per line to `state/audit.jsonl` for every write it sends to
//! GitHub, and `audit --json --log` prints that text.
//! Each record holds `prev`, the `hash` of the record before ([`ChainHash::genesis`] for the
//! first), and `hash`, the SHA-256 of the record without `hash` in canonical JSON: Python's
//! `json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`, which
//! [`canonical`] reproduces byte for byte.
//!
//! The chain shows a record changed, removed or moved, but not records cut from the end or a log
//! rewritten with every hash recomputed. An earlier [`Chain`] pins its records: checked against
//! it, a log that does not begin with the same records fails too.
//!
//! Past 16 MiB oakagent moves the log aside and starts it again with a link record: its `rotated`
//! counts the records before it and its `prev` is the hash of the last of them, so the text starts
//! there instead of at [`ChainHash::genesis`]. A pin that ends where the link begins checks it.
//!
//! The check's trust boundary: once a pin is saved, it detects an edit to the log by anything
//! other than the oakagent binary. It trusts the first reading, made with no pin, and oakagent's
//! answer of `kept` or `pinned` for a rotation's link (`rotated.link`), which only oakagent can
//! check against the part it moved aside. Deleting the pin resets it to trusting the next first
//! reading.

use std::fmt::Write as _;

use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest as _, Sha256};

use crate::audit::AuditState;
use crate::{ChainHash, Error};

/// A log whose every record checked out: how many there are and the hash of the last.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Chain {
    /// The records in the log since the first, those rotated away included.
    pub records: usize,
    /// The last record's hash, [`ChainHash::genesis`] for an empty log.
    pub head: ChainHash,
    /// Where the log starts after a rotation; `None` for a log never rotated.
    pub rotated: Option<Rotation>,
    /// The 1-based lines a write cut short left, whose records no hash can check.
    pub torn: Vec<usize>,
    /// Whether the last line is torn and waits for the append that closes it. It is counted in
    /// `records` but has no hash, so `head` is the record's before it and the chain is no pin.
    pub open: bool,
    /// oakagent's own verdict on the same log, when it gave one.
    pub reported: Option<AuditState>,
    /// Records of writes that landed and wait to be chained, as oakagent counted them.
    pub pending: Option<u64>,
    /// Those of them a cut write left unreadable, as oakagent counted them.
    pub unreadable: Option<u64>,
}

impl Chain {
    /// Returns a chain of `records` whose last has the hash `head`, never rotated nor torn.
    pub const fn new(records: usize, head: ChainHash) -> Self {
        Self {
            records,
            head,
            rotated: None,
            torn: Vec::new(),
            open: false,
            reported: None,
            pending: None,
            unreadable: None,
        }
    }
}

/// The link a rotated log starts with.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Rotation {
    /// The records moved aside before the link.
    pub records: usize,
    /// The hash of the last of them, the link's `prev`.
    pub head: ChainHash,
    /// How far the link was checked.
    pub link: Link,
}

/// How far a rotation's link was checked against the records an earlier reading held.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Link {
    /// An earlier reading ended where the link begins, at the hash it carries.
    Pinned,
    /// No earlier reading: the link starts the chain as first read.
    First,
    /// oakagent checked it against the part it kept.
    Kept,
    /// The earlier reading held fewer records than were moved aside, so those between were
    /// rotated away unread and the link could not be checked here; only oakagent's check of the
    /// part it kept can vouch for it.
    Unseen,
}

/// Checks every record of `log`, the audit log's text, and that it begins with `pinned`, or
/// carries on from it through a rotation's link.
///
/// A line that is not JSON is a write cut short, in the log or while it waited to be added, as
/// oakagent leaves it: it passes when the next record carries `"torn": true`, or when it is the
/// last line and has no newline yet.
///
/// # Errors
///
/// [`Error::ChainBroken`] at the first line that is not a JSON object with a string `hash` nor a
/// line cut short as above, whose `prev` is not the hash of the record before, or whose `hash` is
/// not its own digest, and at a link whose `prev` is not the head of a pin that ends where it
/// begins; and
/// [`Error::ChainRewritten`] when `log` is intact but holds fewer records than `pinned`, or another
/// record or a line cut short where `pinned` ends.
pub fn verify(log: &str, pinned: Option<&Chain>) -> Result<Chain, Error> {
    let rotated = match (log.lines().next().and_then(link), pinned) {
        (None, _) => None,
        (Some((records, head)), pin) => {
            let link = match pin {
                None => Link::First,
                Some(pin) if pin.records == records && pin.head != head => {
                    return Err(Error::ChainBroken { line: 1 });
                }
                Some(pin) if pin.records == records => Link::Pinned,
                Some(pin) if pin.records < records => Link::Unseen,
                Some(pin) => pin
                    .rotated
                    .as_ref()
                    .filter(|before| before.records == records)
                    .map_or(Link::Pinned, |before| before.link),
            };
            Some(Rotation {
                records,
                head,
                link,
            })
        }
    };
    let base = rotated.as_ref().map_or(0, |rotation| rotation.records);
    let mut head = rotated
        .as_ref()
        .map_or_else(ChainHash::genesis, |rotation| rotation.head.clone());
    let mut records = base;
    // The line of a write cut short, which the next record must close with `torn`.
    let mut cut: Option<usize> = None;
    let mut torn = Vec::new();
    let pinned_at = |records: usize, head: &ChainHash| match pinned {
        Some(pin) if pin.records == records && pin.head != *head => {
            Err(Error::ChainRewritten { records })
        }
        _ => Ok(()),
    };
    for (index, line) in log.lines().enumerate() {
        records = base + index + 1;
        let Ok(record) = serde_json::from_str::<Value>(line) else {
            if let Some(line) = cut {
                return Err(Error::ChainBroken { line });
            }
            cut = Some(index + 1);
            pinned_at(records, &head)?;
            continue;
        };
        if let Some(line) = cut.take() {
            if record.get("torn") != Some(&Value::Bool(true)) {
                return Err(Error::ChainBroken { line });
            }
            torn.push(line);
        }
        head = next(record, &head).ok_or(Error::ChainBroken { line: index + 1 })?;
        pinned_at(records, &head)?;
    }
    // A last line cut short waits for the append that closes it only while it has no newline.
    if let Some(line) = cut.filter(|_| log.ends_with('\n')) {
        return Err(Error::ChainBroken { line });
    }
    torn.extend(cut);
    match pinned {
        Some(pin) if pin.records > records => Err(Error::ChainRewritten {
            records: pin.records,
        }),
        _ => Ok(Chain {
            rotated,
            torn,
            open: cut.is_some(),
            ..Chain::new(records, head)
        }),
    }
}

/// Returns the count of records before a rotation's link on `line`, and their last hash, when
/// `line` is one.
fn link(line: &str) -> Option<(usize, ChainHash)> {
    let Ok(Value::Object(record)) = serde_json::from_str(line) else {
        return None;
    };
    let records = usize::try_from(record.get("rotated")?.as_u64()?).ok()?;
    let head = ChainHash::try_from(record.get("prev")?.as_str()?.to_owned()).ok()?;
    Some((records, head))
}

/// Returns the hash of `record` when it is an object that follows `prev` and hashes to itself.
fn next(record: Value, prev: &ChainHash) -> Option<ChainHash> {
    let Value::Object(mut record) = record else {
        return None;
    };
    let Some(Value::String(claimed)) = record.remove("hash") else {
        return None;
    };
    let follows = record.get("prev").and_then(Value::as_str) == Some(prev.as_str());
    let hash = digest(&Value::Object(record));
    (follows && hash.as_str() == claimed).then_some(hash)
}

/// Returns the SHA-256 of `value`'s [`canonical`] JSON.
pub fn digest(value: &Value) -> ChainHash {
    ChainHash::of_sha256(Sha256::digest(canonical(value).as_bytes()).into())
}

/// Returns `value` as Python's `json.dumps` writes it with sorted keys, no spaces and
/// `ensure_ascii` off.
///
/// Integers that fit 64 bits print as they are and other numbers as Python's `repr` of a float.
/// An integer past 64 bits, which Python keeps exact, reads here as a float, so a record holding
/// one does not hash the same; oakagent writes none.
pub fn canonical(value: &Value) -> String {
    let mut out = String::new();
    write_value(&mut out, value);
    out
}

fn write_value(out: &mut String, value: &Value) {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(true) => out.push_str("true"),
        Value::Bool(false) => out.push_str("false"),
        Value::Number(number) => match (number.as_i64(), number.as_u64(), number.as_f64()) {
            (Some(int), _, _) => out.push_str(&int.to_string()),
            (_, Some(int), _) => out.push_str(&int.to_string()),
            (_, _, Some(float)) => out.push_str(&python_float(float)),
            _ => unreachable!("a JSON number is an i64, a u64 or an f64"),
        },
        Value::String(text) => write_string(out, text),
        Value::Array(items) => {
            out.push('[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                write_value(out, item);
            }
            out.push(']');
        }
        Value::Object(map) => {
            // Rust orders strings by their UTF-8 bytes, which is Python's order by code point.
            let mut entries: Vec<_> = map.iter().collect();
            entries.sort_unstable_by_key(|(key, _)| *key);
            out.push('{');
            for (index, (key, item)) in entries.into_iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                write_string(out, key);
                out.push(':');
                write_value(out, item);
            }
            out.push('}');
        }
    }
}

/// Writes `text` quoted, with Python's escapes when `ensure_ascii` is off: the quote, the
/// backslash and the control characters below U+0020, and nothing else.
fn write_string(out: &mut String, text: &str) {
    out.push('"');
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if c < ' ' => {
                let _ = write!(out, "\\u{:04x}", u32::from(c));
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// Returns `float` as Python's `repr` writes it: the shortest digits that read back the same,
/// positional when the exponent is from -4 to 15, otherwise as `1.5e+16`.
fn python_float(float: f64) -> String {
    // `{:e}` gives the same shortest digits, as in `-1.5e16`.
    let scientific = format!("{float:e}");
    let (mantissa, exponent) = scientific
        .split_once('e')
        .expect("`{:e}` writes an exponent");
    let exponent: i32 = exponent.parse().expect("the exponent is an integer");
    let (sign, mantissa) = match mantissa.strip_prefix('-') {
        Some(rest) => ("-", rest),
        None => ("", mantissa),
    };
    let digits: String = mantissa.chars().filter(char::is_ascii_digit).collect();
    if !(-4..16).contains(&exponent) {
        let (first, rest) = digits.split_at(1);
        let rest = if rest.is_empty() {
            String::new()
        } else {
            format!(".{rest}")
        };
        let mark = if exponent < 0 { '-' } else { '+' };
        return format!("{sign}{first}{rest}e{mark}{:02}", exponent.unsigned_abs());
    }
    let point = usize::try_from(exponent + 1).unwrap_or(0);
    if exponent < 0 {
        let zeros = "0".repeat(exponent.unsigned_abs() as usize - 1);
        format!("{sign}0.{zeros}{digits}")
    } else if digits.len() <= point {
        format!("{sign}{digits:0<point$}.0")
    } else {
        let (whole, fraction) = digits.split_at(point);
        format!("{sign}{whole}.{fraction}")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn floats_print_as_python_repr() {
        let cases = [
            (0.1, "0.1"),
            (1e16, "1e+16"),
            (1.5e16, "1.5e+16"),
            (1e15, "1000000000000000.0"),
            (1e-5, "1e-05"),
            (0.0001, "0.0001"),
            (-2.5, "-2.5"),
            (100.0, "100.0"),
            (-0.0, "-0.0"),
            (0.0, "0.0"),
            (123_456_789.125, "123456789.125"),
            (5e-324, "5e-324"),
            (1.797_693_134_862_315_7e308, "1.7976931348623157e+308"),
            (2.0f64.powi(70), "1.1805916207174113e+21"),
        ];
        for (float, python) in cases {
            assert_eq!(python_float(float), python, "{float:e}");
        }
    }

    #[test]
    fn canonical_json_sorts_keys_by_code_point_and_escapes_as_python() {
        let value = json!({"é": 1, "Z": [true, null, 2.0], "a": "q\"\\\n\u{1}\u{7f}\u{2028}ã"});
        assert_eq!(
            canonical(&value),
            "{\"Z\":[true,null,2.0],\"a\":\"q\\\"\\\\\\n\\u0001\u{7f}\u{2028}ã\",\"é\":1}"
        );
    }

    #[test]
    fn an_empty_log_is_intact_at_genesis() {
        let chain = verify("", None).unwrap();
        assert_eq!((chain.records, chain.head), (0, ChainHash::genesis()));
    }
}

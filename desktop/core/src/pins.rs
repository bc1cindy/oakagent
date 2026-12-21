//! The audit pin kept across launches, so a dashboard opened again checks the log against the
//! records it last found instead of trusting its first reading.

use std::ffi::OsString;
use std::fs;
use std::io::{self, Write as _};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use serde::{Deserialize, Serialize};
use sha2::{Digest as _, Sha256};

use crate::chain::Rotation;
use crate::{Chain, ChainHash};

/// Where the pin of one home is kept: a file of its own, readable only by this user.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Pins {
    path: PathBuf,
}

/// The file's contents: the count of records the last check found, the hash of the last, and
/// the rotation's link as that check found it; pins saved before the link was kept lack it.
#[derive(Serialize, Deserialize)]
struct Pin {
    records: usize,
    head: ChainHash,
    #[serde(default)]
    rotated: Option<Rotation>,
}

impl Pins {
    /// Returns the pins of the home `home`, read on `host` or, with `None`, on this machine,
    /// under `folder`.
    pub fn new(folder: &Path, host: Option<&str>, home: &str) -> Self {
        let key = serde_json::json!([host, home]).to_string();
        let name = ChainHash::of_sha256(Sha256::digest(key.as_bytes()).into());
        Self {
            path: folder.join(format!("{name}.json")),
        }
    }

    /// Returns this user's folder of pins: `oakdash/pins` under `state_home`, the
    /// `XDG_STATE_HOME` variable, else under `.local/state` in `home`, the `HOME` variable.
    pub fn folder(state_home: Option<OsString>, home: Option<OsString>) -> Option<PathBuf> {
        let state = state_home
            .filter(|dir| !dir.is_empty())
            .map(PathBuf::from)
            .or_else(|| home.map(|home| PathBuf::from(home).join(".local/state")))?;
        Some(state.join("oakdash/pins"))
    }

    /// Returns the chain the last check found, with only its records, head and rotation, so a
    /// link first seen before a relaunch still reads as first; `None` before the first check.
    ///
    /// # Errors
    ///
    /// When the file is there and cannot be read as a pin. A caller that then goes on without a
    /// pin trusts its first reading of the log, which a missing file alone should allow.
    pub fn load(&self) -> io::Result<Option<Chain>> {
        let held = match fs::read(&self.path) {
            Ok(held) => held,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(error),
        };
        let pin: Pin = serde_json::from_slice(&held)
            .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
        Ok(Some(Chain {
            rotated: pin.rotated,
            ..Chain::new(pin.records, pin.head)
        }))
    }

    /// Keeps the records, head and rotation of `chain`, replacing the file whole.
    ///
    /// # Errors
    ///
    /// When the folder or the file cannot be written.
    pub fn save(&self, chain: &Chain) -> io::Result<()> {
        // Each save writes a file of its own, so two pollers on one home never write the same one.
        static SAVES: AtomicU64 = AtomicU64::new(0);
        let folder = self.path.parent().unwrap_or(Path::new("."));
        private_folder(folder)?;
        let pin = Pin {
            records: chain.records,
            head: chain.head.clone(),
            rotated: chain.rotated.clone(),
        };
        let count = SAVES.fetch_add(1, Ordering::Relaxed);
        let written = self
            .path
            .with_extension(format!("json.{}.{count}.new", std::process::id()));
        let saved = private_file(&written)
            .and_then(|mut file| {
                file.write_all(&serde_json::to_vec(&pin).map_err(io::Error::other)?)?;
                file.sync_all()
            })
            .and_then(|()| fs::rename(&written, &self.path));
        if saved.is_err() {
            let _ = fs::remove_file(&written);
        }
        saved
    }
}

#[cfg(unix)]
fn private_folder(folder: &Path) -> io::Result<()> {
    use std::os::unix::fs::DirBuilderExt as _;
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(folder)
}

#[cfg(not(unix))]
fn private_folder(folder: &Path) -> io::Result<()> {
    fs::create_dir_all(folder)
}

#[cfg(unix)]
fn private_file(path: &Path) -> io::Result<fs::File> {
    use std::os::unix::fs::{OpenOptionsExt as _, PermissionsExt as _};
    let file = fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(path)?;
    file.set_permissions(fs::Permissions::from_mode(0o600))?;
    Ok(file)
}

#[cfg(not(unix))]
fn private_file(path: &Path) -> io::Result<fs::File> {
    fs::File::create(path)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn chain(records: usize) -> Chain {
        Chain::new(records, ChainHash::of_sha256([7; 32]))
    }

    #[test]
    fn a_pin_comes_back_for_its_own_home_only() {
        let folder = tempfile::tempdir().unwrap();
        let pins = Pins::new(folder.path(), Some("box"), "/srv/oak");
        assert_eq!(pins.load().unwrap(), None);
        pins.save(&chain(6)).unwrap();
        assert_eq!(pins.load().unwrap(), Some(chain(6)));
        pins.save(&chain(9)).unwrap();
        assert_eq!(pins.load().unwrap(), Some(chain(9)));
        let other = Pins::new(folder.path(), None, "/srv/oak");
        assert_eq!(other.load().unwrap(), None);
        let other = Pins::new(folder.path(), Some("box"), "/srv/other");
        assert_eq!(other.load().unwrap(), None);
    }

    #[cfg(unix)]
    #[test]
    fn only_this_user_reads_the_pins() {
        use std::os::unix::fs::PermissionsExt as _;
        let state = tempfile::tempdir().unwrap();
        let folder = state.path().join("oakdash/pins");
        let pins = Pins::new(&folder, None, "/srv/oak");
        pins.save(&chain(1)).unwrap();
        let mode = |path: &Path| fs::metadata(path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode(&folder), 0o700);
        assert_eq!(mode(&pins.path), 0o600);
    }

    #[test]
    fn a_rotation_first_seen_reads_as_first_after_a_relaunch() {
        let folder = tempfile::tempdir().unwrap();
        let pins = Pins::new(folder.path(), None, "/srv/oak");
        let rotated = Chain {
            rotated: Some(Rotation {
                records: 4,
                head: ChainHash::of_sha256([3; 32]),
                link: crate::chain::Link::First,
            }),
            ..chain(6)
        };
        pins.save(&rotated).unwrap();
        assert_eq!(pins.load().unwrap(), Some(rotated));
        let head = ChainHash::of_sha256([7; 32]);
        fs::write(
            &pins.path,
            format!("{{\"records\": 6, \"head\": \"{head}\"}}"),
        )
        .unwrap();
        assert_eq!(pins.load().unwrap(), Some(chain(6)));
    }

    #[test]
    fn saves_at_once_leave_one_whole_pin_and_no_other_file() {
        let folder = tempfile::tempdir().unwrap();
        let pins = Pins::new(folder.path(), None, "/srv/oak");
        std::thread::scope(|scope| {
            for records in 1..=8 {
                let pins = &pins;
                scope.spawn(move || pins.save(&chain(records)).unwrap());
            }
        });
        assert!(
            pins.load()
                .unwrap()
                .is_some_and(|pin| (1..=8).contains(&pin.records))
        );
        assert_eq!(fs::read_dir(folder.path()).unwrap().count(), 1);
    }

    #[test]
    fn a_file_that_is_not_a_pin_is_an_error_and_not_a_first_launch() {
        let folder = tempfile::tempdir().unwrap();
        let pins = Pins::new(folder.path(), None, "/srv/oak");
        fs::write(&pins.path, "{\"records\": 3}").unwrap();
        assert_eq!(pins.load().unwrap_err().kind(), io::ErrorKind::InvalidData);
    }

    #[test]
    fn the_folder_is_the_users_state_folder() {
        let folder = |state: Option<&str>, home: Option<&str>| {
            Pins::folder(state.map(OsString::from), home.map(OsString::from))
        };
        assert_eq!(
            folder(Some("/x/state"), Some("/home/me")),
            Some(PathBuf::from("/x/state/oakdash/pins"))
        );
        assert_eq!(
            folder(Some(""), Some("/home/me")),
            Some(PathBuf::from("/home/me/.local/state/oakdash/pins"))
        );
        assert_eq!(folder(None, None), None);
    }
}

//! oakagent on another machine, run with `ssh` over one shared connection when it takes one.

use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::sync::OnceLock;
use std::sync::atomic::{AtomicU8, Ordering};
use std::time::Duration;

use super::process::output;
use super::{Oakagent, Source, TIMEOUT, Via, contract, stdout};
use crate::Error;

/// The exit code of `ssh` when it cannot connect, whatever the remote command did.
pub(super) const SSH_FAILED: i32 = 255;

/// oakagent on another machine, run with `ssh`.
///
/// `ssh` runs in batch mode, so a host that asks for a password or an unknown host key fails
/// instead of waiting for an answer no one gives.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct Ssh {
    /// The host as `ssh` takes it: a name from `~/.ssh/config` or `user@host`.
    pub host: String,
    /// How to run oakagent there.
    pub oakagent: Oakagent,
}

impl Ssh {
    /// Returns `ssh` set to run oakagent with `args`, each quoted for the remote shell, sharing
    /// one connection when `mux` holds the socket folder.
    fn oakagent_command(&self, args: &[String], mux: Option<&Path>) -> Command {
        let remote: Vec<String> = self.oakagent.argv(args).map(quote).collect();
        self.command(&remote.join(" "), mux)
    }

    /// Returns `ssh` set to run `remote`, a command for the remote shell, through a master
    /// connection whose socket is in `mux`, which lingers a minute after its last use, so a round
    /// of readings costs one handshake instead of one each.
    fn command(&self, remote: &str, mux: Option<&Path>) -> Command {
        let mut command = Command::new("ssh");
        command
            .args(["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"])
            .args([
                "-o",
                "ServerAliveInterval=15",
                "-o",
                "ServerAliveCountMax=2",
            ]);
        if let Some(folder) = mux {
            command
                .args(["-o", "ControlMaster=auto", "-o"])
                .arg(format!("ControlPath={}/oakdash-%C", folder.display()))
                .args(["-o", "ControlPersist=60"]);
        }
        command.args(["--", &self.host, remote]);
        command
    }

    /// Runs oakagent with `args` for at most `timeout`, over a shared connection when `ssh`
    /// takes one. The command runs once whatever happens, since it may write.
    fn output(&self, args: &[String], timeout: Duration) -> Result<Output, Error> {
        let mux = mux_folder().filter(|folder| {
            shares(&MUX, || {
                output(self.command("true", Some(folder)), timeout.min(PROBE))
            })
        });
        output(self.oakagent_command(args, mux), timeout)
    }
}

/// Whether `ssh` shares connections: [`MUX_UNKNOWN`] until a probe answers.
static MUX: AtomicU8 = AtomicU8::new(MUX_UNKNOWN);
const MUX_UNKNOWN: u8 = 0;
const MUX_SHARED: u8 = 1;
const MUX_REFUSED: u8 = 2;

/// The longest a probe of the shared connection may take.
const PROBE: Duration = Duration::from_secs(15);

/// Returns whether to share the connection, running `probe`, a harmless command over it, until
/// one answers: a probe `ssh` refused on the options turns sharing off for the rest of the run,
/// one that ran turns it on, and one that failed on the host leaves the next call to probe again.
fn shares(state: &AtomicU8, probe: impl FnOnce() -> Result<Output, Error>) -> bool {
    match state.load(Ordering::Relaxed) {
        MUX_SHARED => return true,
        MUX_REFUSED => return false,
        _ => {}
    }
    let probed = probe();
    if refused_mux(&probed) {
        state.store(MUX_REFUSED, Ordering::Relaxed);
        return false;
    }
    if probed.is_ok_and(|output| output.status.success()) {
        state.store(MUX_SHARED, Ordering::Relaxed);
    }
    true
}

/// Returns whether `ran` is `ssh` failing on the options that share its connection, as an `ssh`
/// that does not know them does, rather than on the host.
fn refused_mux(ran: &Result<Output, Error>) -> bool {
    let Ok(output) = ran else {
        return false;
    };
    let said = String::from_utf8_lossy(&output.stderr).to_lowercase();
    output.status.code() == Some(SSH_FAILED)
        && [
            "option",
            "controlpath",
            "controlmaster",
            "controlpersist",
            "control socket",
            "mux",
        ]
        .iter()
        .any(|word| said.contains(word))
}

/// Returns the private folder that holds the shared connections' sockets, made once: `oakdash`
/// in `$XDG_RUNTIME_DIR` where there is one, else `oakdash-<uid>` in `/tmp`. `None` when it
/// cannot be made private to this user or its sockets' paths would be too long, and the
/// connections are not shared.
fn mux_folder() -> Option<&'static Path> {
    static FOLDER: OnceLock<Option<PathBuf>> = OnceLock::new();
    FOLDER
        .get_or_init(|| {
            let runtime = std::env::var_os("XDG_RUNTIME_DIR").filter(|dir| !dir.is_empty());
            let home = std::env::var_os("HOME")?;
            let uid = owner(Path::new(&home))?;
            match runtime {
                Some(runtime) => private_folder(&Path::new(&runtime).join("oakdash"), uid),
                None => private_folder(Path::new(&format!("/tmp/oakdash-{uid}")), uid),
            }
        })
        .as_deref()
}

/// The longest socket path `ssh` can make: unix sockets take 104 bytes on macOS, and `ssh` adds
/// a 17-character suffix while it makes one.
const SOCKET_PATH_MOST: usize = 103 - 17;

/// Returns `folder`, made or found as a folder, not a link, that `uid` owns with mode 0700,
/// and short enough for a socket named `oakdash-%C` in it.
#[cfg(unix)]
fn private_folder(folder: &Path, uid: u32) -> Option<PathBuf> {
    use std::os::unix::fs::{DirBuilderExt as _, MetadataExt as _, PermissionsExt as _};
    if folder.as_os_str().len() + "/oakdash-".len() + 40 > SOCKET_PATH_MOST {
        return None;
    }
    match std::fs::DirBuilder::new().mode(0o700).create(folder) {
        Ok(()) => {}
        Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {}
        Err(_) => return None,
    }
    let found = std::fs::symlink_metadata(folder).ok()?;
    let private =
        found.is_dir() && found.uid() == uid && found.permissions().mode() & 0o777 == 0o700;
    private.then(|| folder.to_owned())
}

#[cfg(not(unix))]
fn private_folder(_: &Path, _: u32) -> Option<PathBuf> {
    None
}

/// Returns the user id that owns `path`.
#[cfg(unix)]
fn owner(path: &Path) -> Option<u32> {
    use std::os::unix::fs::MetadataExt as _;
    std::fs::metadata(path).ok().map(|found| found.uid())
}

#[cfg(not(unix))]
fn owner(_: &Path) -> Option<u32> {
    None
}

impl Source for Ssh {
    fn run(&self, args: &[String]) -> Result<String, Error> {
        stdout(self.output(args, TIMEOUT), Via::Ssh).and_then(contract)
    }
}

/// Returns `arg` quoted for a POSIX shell, which `ssh` hands the remote command to.
fn quote(arg: &str) -> String {
    format!("'{}'", arg.replace('\'', r"'\''"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::source::tests::{line, owned};

    #[test]
    fn a_remote_argument_reaches_the_shell_as_one_word() {
        assert_eq!(quote("it's a home"), r"'it'\''s a home'");
    }

    #[test]
    fn ssh_runs_the_same_command_line_quoted() {
        let ssh = Ssh {
            host: "oakbox".into(),
            oakagent: Oakagent::new("/srv/oak home"),
        };
        let found = line(&ssh.oakagent_command(&owned(&["status", "--json"]), None));
        assert_eq!(
            found[found.len() - 3..],
            [
                "--",
                "oakbox",
                "'oakagent' '--home' '/srv/oak home' 'status' '--json'"
            ]
        );
    }

    #[test]
    fn ssh_shares_one_connection_through_a_private_socket_folder() {
        let ssh = Ssh {
            host: "oakbox".into(),
            oakagent: Oakagent::new("/srv/oak"),
        };
        let found = line(&ssh.oakagent_command(&owned(&["status"]), Some(Path::new("/run/x"))));
        let shared = [
            "-o",
            "ControlMaster=auto",
            "-o",
            "ControlPath=/run/x/oakdash-%C",
            "-o",
            "ControlPersist=60",
            "--",
            "oakbox",
        ];
        assert_eq!(found[found.len() - 9..found.len() - 1], shared);
        let base = tempfile::tempdir_in("/tmp").unwrap();
        let uid = owner(base.path()).unwrap();
        let folder = base.path().join("oakdash");
        assert_eq!(private_folder(&folder, uid), Some(folder.clone()));
        assert_eq!(private_folder(&folder, uid), Some(folder.clone()));
        assert_eq!(private_folder(&folder, uid + 1), None);
        let open = base.path().join("open");
        std::fs::create_dir(&open).unwrap();
        std::fs::set_permissions(&open, std::os::unix::fs::PermissionsExt::from_mode(0o755))
            .unwrap();
        assert_eq!(private_folder(&open, uid), None);
        let link = base.path().join("link");
        std::os::unix::fs::symlink(&folder, &link).unwrap();
        assert_eq!(private_folder(&link, uid), None);
        assert_eq!(private_folder(&base.path().join("x".repeat(60)), uid), None);
    }

    #[test]
    fn an_ssh_that_refuses_the_shared_connection_is_run_without() {
        let failed = |code: i32, said: &str| {
            let mut sh = Command::new("sh");
            sh.args(["-c", &format!("echo '{said}' >&2; exit {code}")]);
            output(sh, Duration::from_secs(5))
        };
        assert!(refused_mux(&failed(
            255,
            "command-line line 0: Bad configuration option: controlpersist"
        )));
        assert!(refused_mux(&failed(
            255,
            "unix_listener: path \"/tmp/x\" too long for Unix domain socket; ControlPath"
        )));
        assert!(!refused_mux(&failed(
            255,
            "ssh: connect to host 192.0.2.10 port 22: No route to host"
        )));
        assert!(!refused_mux(&failed(
            1,
            "Bad configuration option in the remote command"
        )));
    }

    #[test]
    fn the_shared_connection_is_probed_until_it_answers_and_nothing_runs_twice() {
        let sh = |code: i32, said: &str| {
            let mut sh = Command::new("sh");
            sh.args(["-c", &format!("echo '{said}' >&2; exit {code}")]);
            move || output(sh, Duration::from_secs(5))
        };
        let unasked = || -> Result<Output, Error> { panic!("probed again") };
        let state = AtomicU8::new(MUX_UNKNOWN);
        assert!(shares(
            &state,
            sh(255, "connect to host x port 22: No route to host")
        ));
        assert!(shares(&state, sh(0, "")));
        assert!(shares(&state, unasked));
        let refused = AtomicU8::new(MUX_UNKNOWN);
        assert!(!shares(
            &refused,
            sh(255, "Bad configuration option: controlpersist")
        ));
        assert!(!shares(&refused, unasked));
    }

    #[test]
    fn an_argument_reaches_the_remote_command_as_one_word() {
        let odd = r#"["alice", "o'brien"] $HOME `x` \ ; *"#;
        let args = owned(&["comments", "--json", "--", odd]);
        let ssh = Ssh {
            host: "oakbox".into(),
            oakagent: Oakagent {
                program: owned(&["printf", "%s\n"]),
                home: "/srv/oak home".into(),
            },
        };
        let found = line(&ssh.oakagent_command(&args, None));
        let remote = found.last().unwrap();
        let shell = Command::new("sh").args(["-c", remote]).output().unwrap();
        let words: Vec<&str> = std::str::from_utf8(&shell.stdout)
            .unwrap()
            .lines()
            .collect();
        let mut expected = vec!["--home", "/srv/oak home"];
        expected.extend(args.iter().map(String::as_str));
        assert_eq!(words, expected);
    }
}

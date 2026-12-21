//! Running a command with a timeout and a cap on its output, and killing what is left when
//! oakdash quits.

use std::collections::BTreeSet;
use std::io::Read;
use std::process::{Child, Command, Output, Stdio};
use std::sync::Mutex;
use std::sync::mpsc::{self, Receiver};
use std::thread;
use std::time::{Duration, Instant};

use crate::Error;

/// How long one command may run before it is killed and its reading fails.
pub const TIMEOUT: Duration = Duration::from_secs(60);

/// The most bytes kept of each of a command's outputs. The largest the contract describes is the
/// audit log, which oakagent starts again past 16 MiB; a source that prints more than this is
/// not answering with the contract.
pub const MOST: usize = 64 * 1024 * 1024;

/// Runs `command` with nothing on its standard input and returns its output, killing it and every
/// process it started once it has run for `timeout`.
///
/// On unix the command leads a process group of its own, so the kill reaches its children, and
/// its pipes are read only until `timeout` too: a process it left behind holding them open does
/// not keep the reading waiting.
///
/// # Errors
///
/// [`Error::Unreachable`] when it could not be started or ran out of time, and
/// [`Error::Malformed`] when either output is longer than [`MOST`].
pub(super) fn output(mut command: Command, timeout: Duration) -> Result<Output, Error> {
    let unreachable = |error: std::io::Error| Error::Unreachable(error.to_string());
    #[cfg(unix)]
    std::os::unix::process::CommandExt::process_group(&mut command, 0);
    let mut child = command
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(unreachable)?;
    let _running = Running::hold(&child);
    let stdout = drain(child.stdout.take(), MOST);
    let stderr = drain(child.stderr.take(), MOST);
    let deadline = Instant::now() + timeout;
    let timed_out = |child: &mut Child| {
        kill(child);
        Error::Unreachable(format!("timed out after {}", took(timeout)))
    };
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) => {}
            Err(error) => {
                // The guard only forgets the group, so a failed wait kills it here.
                kill(&mut child);
                return Err(unreachable(error));
            }
        }
        if Instant::now() >= deadline {
            return Err(timed_out(&mut child));
        }
        thread::sleep(Duration::from_millis(20));
    };
    let left = || deadline.saturating_duration_since(Instant::now());
    let (Ok(stdout), Ok(stderr)) = (stdout.recv_timeout(left()), stderr.recv_timeout(left()))
    else {
        return Err(timed_out(&mut child));
    };
    Ok(Output {
        status,
        stdout: within(stdout, MOST)?,
        stderr: within(stderr, MOST)?,
    })
}

/// Returns `bytes`, an output drained with the limit `most`.
///
/// # Errors
///
/// [`Error::Malformed`] when the output was longer than `most`.
fn within(bytes: Vec<u8>, most: usize) -> Result<Vec<u8>, Error> {
    if bytes.len() > most {
        return Err(Error::Malformed(format!("more than {most} bytes")));
    }
    Ok(bytes)
}

/// Returns `timeout` in whole seconds, or in milliseconds below a second, which whole seconds
/// would show as 0.
fn took(timeout: Duration) -> String {
    if timeout < Duration::from_secs(1) {
        format!("{} ms", timeout.as_millis())
    } else {
        format!("{} s", timeout.as_secs())
    }
}

/// The process groups of the commands running, by their leader's id, so none outlives the app.
static RUNNING: Mutex<BTreeSet<u32>> = Mutex::new(BTreeSet::new());

/// Holds a command's process group in [`RUNNING`] until it is dropped.
struct Running(u32);

impl Running {
    /// Returns `child`'s process group, held in [`RUNNING`].
    fn hold(child: &Child) -> Self {
        let group = child.id();
        RUNNING
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .insert(group);
        Self(group)
    }
}

impl Drop for Running {
    fn drop(&mut self) {
        RUNNING
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .remove(&self.0);
    }
}

/// Kills every command still running and, on unix, every process it started, as an app does when
/// it exits: a command or an `ssh` left behind would run on with no one to read it.
pub fn kill_running() {
    let groups = std::mem::take(
        &mut *RUNNING
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner),
    );
    #[cfg(unix)]
    if !groups.is_empty() {
        let _ = Command::new("kill")
            .args(["-s", "KILL", "--"])
            .args(groups.iter().map(|group| format!("-{group}")))
            .stderr(Stdio::null())
            .status();
    }
    #[cfg(not(unix))]
    drop(groups);
}

/// Kills `child` and, on unix, the process group it leads.
fn kill(child: &mut Child) {
    #[cfg(unix)]
    let _ = Command::new("kill")
        .args(["-s", "KILL", "--", &format!("-{}", child.id())])
        .stderr(Stdio::null())
        .status();
    let _ = child.kill();
    let _ = child.wait();
}

/// Reads all of `pipe` on a thread of its own, so a full pipe never stalls the child writing it,
/// and sends the bytes read once the pipe closes. It keeps one byte more than `most` at most,
/// which tells [`within`] the output was too long, and reads the rest without keeping it.
fn drain(pipe: Option<impl Read + Send + 'static>, most: usize) -> Receiver<Vec<u8>> {
    let (sender, read) = mpsc::channel();
    thread::spawn(move || {
        let mut bytes = Vec::new();
        if let Some(mut pipe) = pipe {
            let kept = u64::try_from(most).map_or(u64::MAX, |most| most.saturating_add(1));
            let _ = pipe.by_ref().take(kept).read_to_end(&mut bytes);
            let _ = std::io::copy(&mut pipe, &mut std::io::sink());
        }
        let _ = sender.send(bytes);
    });
    read
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_command_that_hangs_is_killed_at_its_timeout() {
        let mut hung = Command::new("sh");
        hung.args(["-c", "echo begun; exec sleep 30"]);
        let began = Instant::now();
        let found = output(hung, Duration::from_millis(300)).unwrap_err();
        assert_eq!(found, Error::Unreachable("timed out after 300 ms".into()));
        assert!(began.elapsed() < Duration::from_secs(5));
        let mut spawner = Command::new("sh");
        spawner.args(["-c", "sleep 30 & wait"]);
        let began = Instant::now();
        assert!(output(spawner, Duration::from_millis(300)).is_err());
        assert!(began.elapsed() < Duration::from_secs(5));
        let mut quick = Command::new("sh");
        quick.args(["-c", "echo done"]);
        let done = output(quick, Duration::from_secs(5)).unwrap();
        assert_eq!(done.stdout, b"done\n");
    }

    #[test]
    fn an_output_longer_than_the_limit_is_read_to_its_end_and_refused() {
        let drained = |length: usize| {
            let read = drain(Some(std::io::Cursor::new(vec![b'x'; length])), 4);
            within(read.recv().unwrap(), 4)
        };
        assert_eq!(drained(4), Ok(b"xxxx".to_vec()));
        assert_eq!(
            drained(4096),
            Err(Error::Malformed("more than 4 bytes".into()))
        );
    }

    #[test]
    fn a_process_left_holding_the_pipes_does_not_outlast_the_timeout() {
        // The left process is told apart by its own PID, so a second run of this test at the
        // same time does not count.
        let folder = tempfile::tempdir().unwrap();
        let pid = folder.path().join("pid");
        let mut leaver = Command::new("sh");
        leaver.args(["-c", r#"sleep 31 & echo $! > "$1"; echo left"#, "sh"]);
        leaver.arg(&pid);
        let began = Instant::now();
        assert!(output(leaver, Duration::from_millis(300)).is_err());
        assert!(began.elapsed() < Duration::from_secs(5));
        thread::sleep(Duration::from_millis(100));
        let pid = std::fs::read_to_string(&pid).unwrap();
        let alive = Command::new("kill").args(["-0", pid.trim()]).status();
        assert!(alive.is_ok_and(|status| !status.success()));
    }

    #[test]
    fn a_timeout_of_a_second_or_more_reads_in_seconds() {
        assert_eq!(took(Duration::from_secs(60)), "60 s");
        assert_eq!(took(Duration::from_millis(999)), "999 ms");
    }
}

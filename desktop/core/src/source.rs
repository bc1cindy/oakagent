//! Where the readings come from: oakagent run on this machine, or on another over SSH.
//!
//! Both run `oakagent --home <home> <command>`, with `--json` where the command takes it, and
//! parse its output. Nothing here reads the home's files, and the one command that writes to the
//! home, `identity accept`, runs only when asked for.

use std::process::{Command, Output};

mod process;
mod ssh;

use process::output;
pub use process::{MOST, TIMEOUT, kill_running};
use ssh::SSH_FAILED;
pub use ssh::Ssh;

use crate::audit::{AuditLog, AuditState, RotationLink};
use crate::chain::{self, Chain, Link};
use crate::{
    Accepted, Comments, Config, Contract, Cursor, Error, Events, Fixes, Flows, History, Logs,
    Mentions, Operation, PrNumber, Pull, Rejudged, RepoName, Reviews, RunFlow, Runs, Status, parse,
};

/// How to run oakagent and which home it reads.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct Oakagent {
    /// The program and the arguments before `--home`, such as `["oakagent"]` or
    /// `["python", "-m", "oakagent"]`.
    pub program: Vec<String>,
    /// The home, on the machine oakagent runs on.
    pub home: String,
}

impl Oakagent {
    /// Returns the `oakagent` on the `PATH`, reading `home`.
    pub fn new(home: impl Into<String>) -> Self {
        Self {
            program: vec!["oakagent".into()],
            home: home.into(),
        }
    }

    /// Returns the whole command line for `args`.
    fn argv<'a>(&'a self, args: &'a [String]) -> impl Iterator<Item = &'a str> {
        let home = ["--home", self.home.as_str()];
        let program = self.program.iter().map(String::as_str);
        program.chain(home).chain(args.iter().map(String::as_str))
    }
}

/// A place oakagent's readings come from.
pub trait Source {
    /// Runs `oakagent --home <home> <args>` and returns its output.
    ///
    /// # Errors
    ///
    /// [`Error::Unreachable`] when oakagent could not be run or reached, or printed nothing.
    fn run(&self, args: &[String]) -> Result<String, Error>;

    /// Returns the health of the home.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`].
    fn status(&self) -> Result<Status, Error> {
        call(self, &["status"])
    }

    /// Returns each fix request's latest run with its last `rounds` rounds.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`].
    fn fixes(&self, rounds: u32) -> Result<Fixes, Error> {
        call(self, &["fixes", "--rounds", &rounds.to_string()])
    }

    /// Returns the `limit` latest reviews, their ACKs and the queue.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`].
    fn reviews(&self, limit: u32) -> Result<Reviews, Error> {
        call(self, &["reviews", "--limit", &limit.to_string()])
    }

    /// Returns the `limit` newest mentions of the bot, each fix asked for with its state.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`]; an oakagent older than the command fails to run it.
    fn mentions(&self, limit: u32) -> Result<Mentions, Error> {
        call(self, &["mentions", "--limit", &limit.to_string()])
    }

    /// Returns everything the home holds on one pull request; read when asked for, not polled.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`].
    fn pull(&self, repo: &RepoName, number: PrNumber) -> Result<Pull, Error> {
        call_on(self, &["pr"], &[repo.as_str(), &number.0.to_string()])
    }

    /// Returns every comment oakagent posted on one pull request; read when asked for.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`].
    fn pull_comments(&self, repo: &RepoName, number: PrNumber) -> Result<Comments, Error> {
        call_on(self, &["comments"], &[repo.as_str(), &number.0.to_string()])
    }

    /// Returns one pull request's newest `limit` review runs; read when asked for.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`].
    fn runs(&self, repo: &RepoName, number: PrNumber, limit: u32) -> Result<Runs, Error> {
        let limit = limit.to_string();
        call_on(
            self,
            &["runs", "--limit", &limit],
            &[repo.as_str(), &number.0.to_string()],
        )
    }

    /// Returns how each finding of one review run went through its steps, `run` being the path
    /// `runs` names; read when asked for.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`].
    fn run_flow(&self, run: &str) -> Result<RunFlow, Error> {
        call_on(self, &["run"], &[run])
    }

    /// Returns how the work ran over the last `days` days; read when asked for.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`].
    fn operation(&self, days: u32) -> Result<Operation, Error> {
        call_on(self, &["operation", "--days", &days.to_string()], &[])
    }

    /// Returns the sample of dropped findings judged again, kept in `folder` on the machine
    /// oakagent runs on; read when asked for. It draws no sample and runs no model.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`].
    fn rejudged(&self, folder: &str) -> Result<Rejudged, Error> {
        call_on(self, &["rejudge", "--report"], &[folder])
    }

    /// Returns the comments posted on lines of `repo`, or of every repository, week by week with
    /// their outcomes, and the dates each recipe began; read when asked for.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`].
    fn history(&self, repo: Option<&RepoName>) -> Result<History, Error> {
        let mut flags = vec!["history"];
        if let Some(repo) = repo {
            flags.extend(["--repo", repo.as_str()]);
        }
        call_on(self, &flags, &[])
    }

    /// Returns where the findings of the runs of the last `days` days
    /// went, of `repo` or of every repository, with up to `examples` findings of each drop and
    /// outcome; read when asked for.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`].
    fn flows(&self, days: u32, repo: Option<&RepoName>, examples: u32) -> Result<Flows, Error> {
        let (days, examples) = (days.to_string(), examples.to_string());
        let mut flags = vec!["flows", "--days", &days, "--examples", &examples];
        if let Some(repo) = repo {
            flags.extend(["--repo", repo.as_str()]);
        }
        call_on(self, &flags, &[])
    }

    /// Accepts the change of identity that keeps the code of one pull request's head from running,
    /// through `identity accept`, which records the head's commits as seen so later heads are
    /// compared with them, and sets the review aside so the next tick reviews the head again. Run only
    /// when asked for. With `head`, oakagent refuses when the last review is of another head, so a
    /// push reviewed since the person looked is not accepted unseen.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`]; a pull request with no such hold is refused.
    fn accept_identity(
        &self,
        repo: &RepoName,
        number: PrNumber,
        head: Option<&str>,
    ) -> Result<Accepted, Error> {
        let number = number.0.to_string();
        let mut flags = vec!["identity", "accept"];
        if let Some(head) = head {
            flags.extend(["--head", head]);
        }
        call_on(self, &flags, &[repo.as_str(), &number])
    }

    /// Returns the configuration in use; read when asked for, not polled.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`].
    fn config(&self) -> Result<Config, Error> {
        call(self, &["config"])
    }

    /// Returns at most `limit` events after `since`, or the newest `limit` without it.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`].
    fn events(&self, since: Option<Cursor>, limit: u32) -> Result<Events, Error> {
        let limit = limit.to_string();
        match since {
            Some(Cursor(seq)) => call(
                self,
                &["events", "--since", &seq.to_string(), "--limit", &limit],
            ),
            None => call(self, &["events", "--limit", &limit]),
        }
    }

    /// Returns the last `tail` lines of each log file in the home.
    ///
    /// # Errors
    ///
    /// As [`Source::run`] and [`parse`].
    fn logs(&self, tail: u32) -> Result<Logs, Error> {
        call(self, &["logs", "--tail", &tail.to_string()])
    }

    /// Checks the audit log's chain here, from the text `audit --json --log` prints, and that it
    /// begins with `pinned`, which oakagent is given with `--pin` to check a rotation by too. A
    /// rotation past the pin passes only when oakagent checked its link against the part it kept.
    ///
    /// # Errors
    ///
    /// As [`Source::run`], [`parse`] and [`chain::verify`]; [`Error::ChainBroken`] when oakagent
    /// finds the log broken, and [`Error::LinkUnchecked`] for a rotation past the pin that
    /// nothing confirms.
    fn verify_audit(&self, pinned: Option<&Chain>) -> Result<Chain, Error> {
        let pin = pinned.map(|pin| format!("{}:{}", pin.records, pin.head));
        let mut args = vec!["audit", "--log"];
        if let Some(pin) = &pin {
            args.extend(["--pin", pin]);
        }
        let logged: AuditLog = call(self, &args)?;
        let mut chain = chain::verify(&logged.log, pinned)?;
        if logged.state == Some(AuditState::Broken) {
            return Err(Error::ChainBroken {
                line: logged.broken_at.unwrap_or(1),
            });
        }
        let checked = logged.rotated.as_ref().and_then(|rotated| rotated.link);
        if let Some(rotation) = chain.rotated.as_mut() {
            rotation.link = match (rotation.link, checked) {
                (Link::Unseen | Link::First, Some(RotationLink::Kept)) => Link::Kept,
                (Link::Unseen, Some(RotationLink::Pinned)) => Link::Pinned,
                (Link::Unseen, _) => {
                    return Err(Error::LinkUnchecked {
                        records: rotation.records,
                    });
                }
                (link, _) => link,
            };
        }
        chain.reported = logged.state;
        chain.pending = logged.pending;
        chain.unreadable = logged.unreadable;
        Ok(chain)
    }
}

/// Runs `oakagent <args> --json` on `source` and reads its output.
fn call<T: Contract, S: Source + ?Sized>(source: &S, args: &[&str]) -> Result<T, Error> {
    call_on(source, args, &[])
}

/// Runs `oakagent <flags> --json -- <positionals>` on `source` and reads its output; after `--`,
/// a positional that starts with `-` is still a positional.
fn call_on<T: Contract, S: Source + ?Sized>(
    source: &S,
    flags: &[&str],
    positionals: &[&str],
) -> Result<T, Error> {
    let end: &[&str] = if positionals.is_empty() { &[] } else { &["--"] };
    let args: Vec<String> = [flags, &["--json"], end, positionals]
        .concat()
        .into_iter()
        .map(str::to_owned)
        .collect();
    parse(&source.run(&args)?)
}

/// oakagent on this machine.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct Local(pub Oakagent);

impl Local {
    /// Returns the command that runs oakagent with `args`.
    fn command(&self, args: &[String]) -> Result<Command, Error> {
        let mut line = self.0.argv(args);
        let program = line
            .next()
            .ok_or_else(|| Error::Unreachable("no program".into()))?;
        let mut command = Command::new(program);
        command.args(line);
        Ok(command)
    }
}

impl Source for Local {
    fn run(&self, args: &[String]) -> Result<String, Error> {
        self.command(args)
            .and_then(|command| stdout(output(command, TIMEOUT), Via::Here))
            .and_then(contract)
    }
}

/// Returns `text`, oakagent's output, which is never empty when it answers: every contract
/// output is a JSON object.
fn contract(text: String) -> Result<String, Error> {
    if text.is_empty() {
        Err(Error::Unreachable("oakagent printed nothing".into()))
    } else {
        Ok(text)
    }
}

/// Returns how to lift the block when ssh failed because macOS denied the local network.
fn hint(reason: &str) -> &'static str {
    if cfg!(target_os = "macos") && reason.contains("No route to host") {
        " (macOS may be blocking the local network: turn oakdash on in System Settings, Privacy \
         and Security, Local Network)"
    } else {
        ""
    }
}

/// Where a command ran. Over SSH one exit code is `ssh` failing, not the command.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Via {
    /// On this machine.
    Here,
    /// Through `ssh`, whose own failure is exit [`SSH_FAILED`].
    Ssh,
}

/// Returns the standard output of a command that succeeded or printed something.
///
/// A command may exit 1 and still print the contract: `status` does when the home is unhealthy
/// and `audit` when the log is broken. Over SSH, exit 255 is the connection failing.
fn stdout(output: Result<Output, Error>, via: Via) -> Result<String, Error> {
    let output = output?;
    let code = output.status.code();
    let stderr = String::from_utf8_lossy(&output.stderr);
    let reason = || {
        stderr
            .lines()
            .last()
            .unwrap_or("no message")
            .trim()
            .to_owned()
    };
    if via == Via::Ssh && code == Some(SSH_FAILED) {
        return Err(Error::Unreachable(format!(
            "ssh: {}{}",
            reason(),
            hint(&reason())
        )));
    }
    if output.status.success() || !output.stdout.is_empty() {
        String::from_utf8(output.stdout).map_err(|error| Error::Malformed(error.to_string()))
    } else {
        Err(Error::Unreachable(format!(
            "exit {}: {}",
            code.unwrap_or(-1),
            reason()
        )))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_macos_hints_at_the_local_network() {
        let said = hint("ssh: connect to host 192.0.2.10 port 22: No route to host");
        assert_eq!(said.is_empty(), !cfg!(target_os = "macos"));
        assert_eq!(hint("Permission denied (publickey)"), "");
    }

    pub(super) fn line(command: &Command) -> Vec<String> {
        let program = command.get_program().to_string_lossy().into_owned();
        let args = command
            .get_args()
            .map(|arg| arg.to_string_lossy().into_owned());
        [program].into_iter().chain(args).collect()
    }

    pub(super) fn owned(args: &[&str]) -> Vec<String> {
        args.iter().map(|&arg| arg.to_owned()).collect()
    }

    #[test]
    fn a_local_command_line_is_the_program_the_home_and_the_args() {
        let local = Local(Oakagent {
            program: owned(&["python", "-m", "oakagent"]),
            home: "/srv/oak".into(),
        });
        let found = line(&local.command(&owned(&["status", "--json"])).unwrap());
        assert_eq!(
            found,
            [
                "python", "-m", "oakagent", "--home", "/srv/oak", "status", "--json"
            ]
        );
    }
}

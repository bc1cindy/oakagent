//! The command line: where oakagent runs and which home it reads.

use std::path::Path;

use anyhow::{Context as _, bail};
use oakdash_core::{Error, Local, Oakagent, Pins, Source, Ssh};

/// How to call the dashboard.
pub const USAGE: &str = "usage: oakdash [--ssh HOST] [--home DIR] [--oakagent PROGRAM] [--rejudged DIR]

  --ssh HOST         run oakagent on HOST through ssh, which needs --home
  --home DIR         the home to read; by default $OAKAGENT_HOME, else ~/.local/share/oakagent
  --oakagent PROGRAM how to run oakagent, such as \"python -m oakagent\"; by default oakagent.
                     It is split on whitespace, so no word of it can hold a space
  --rejudged DIR     the folder of `oakagent rejudge`, on the same machine, whose sample the
                     Findings page shows
  -h, --help         print this and exit

With no arguments, as when opened from a file manager, the arguments come from ~/.config/oakdash/args,
one per line.";

/// The file that holds the arguments of a dashboard opened without any, under `HOME`.
pub const SAVED: &str = ".config/oakdash/args";

/// Returns the arguments `text` saves: one per line, so a value keeps its spaces, with blank lines
/// and lines that start with `#` left out.
pub fn saved(text: &str) -> Vec<String> {
    text.lines()
        .map(str::trim)
        .filter(|line| !line.is_empty() && !line.starts_with('#'))
        .map(str::to_owned)
        .collect()
}

/// Where the readings come from, chosen on the command line.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub enum Place {
    /// oakagent on this machine.
    Local(Local),
    /// oakagent on another machine.
    Ssh(Ssh),
}

impl Source for Place {
    fn run(&self, args: &[String]) -> Result<String, Error> {
        match self {
            Self::Local(local) => local.run(args),
            Self::Ssh(ssh) => ssh.run(args),
        }
    }
}

impl Place {
    /// Returns where the audit pin of this home is kept under `folder`, keyed by its host and
    /// home.
    pub fn pins(&self, folder: &Path) -> Pins {
        match self {
            Self::Local(Local(oakagent)) => Pins::new(folder, None, &oakagent.home),
            Self::Ssh(ssh) => Pins::new(folder, Some(&ssh.host), &ssh.oakagent.home),
        }
    }
}

/// Returns whether `args`, the arguments after the program's name, ask for the usage with
/// `--help` or `-h` where a flag goes, so a value such as a home named `-h` does not.
pub fn asks_help(args: &[String]) -> bool {
    let mut args = args.iter();
    while let Some(flag) = args.next() {
        match flag.as_str() {
            "--help" | "-h" => return true,
            "--ssh" | "--home" | "--oakagent" | "--rejudged" => {
                args.next();
            }
            _ => return false,
        }
    }
    false
}

/// Takes `--rejudged DIR` out of `args`, the arguments after the program's name, and returns
/// `DIR`, so [`parse`] reads the rest.
///
/// # Errors
///
/// When `--rejudged` has no value.
pub fn rejudged(args: &mut Vec<String>) -> anyhow::Result<Option<String>> {
    let Some(at) = args.iter().position(|arg| arg == "--rejudged") else {
        return Ok(None);
    };
    if at + 1 >= args.len() {
        bail!("--rejudged needs a value");
    }
    let dir = args.remove(at + 1);
    args.remove(at);
    Ok(Some(dir))
}

/// Reads the arguments after the program's name. `oakagent_home` and `home` are the
/// `OAKAGENT_HOME` and `HOME` variables, which give the default home on this machine.
///
/// A remote home has no default here, since the variables that give it live on the other
/// machine, so `--ssh` needs `--home`.
pub fn parse(
    args: impl IntoIterator<Item = String>,
    oakagent_home: Option<String>,
    home: Option<String>,
) -> anyhow::Result<Place> {
    let (mut host, mut dir, mut program) = (None, None, None);
    let mut args = args.into_iter();
    while let Some(flag) = args.next() {
        let slot = match flag.as_str() {
            "--ssh" => &mut host,
            "--home" => &mut dir,
            "--oakagent" => &mut program,
            _ => bail!("unknown argument {flag}\n{USAGE}"),
        };
        *slot = Some(
            args.next()
                .with_context(|| format!("{flag} needs a value"))?,
        );
    }
    let program: Vec<String> = match program {
        Some(line) => line.split_whitespace().map(str::to_owned).collect(),
        None => vec!["oakagent".into()],
    };
    if program.is_empty() {
        bail!("--oakagent needs a program");
    }
    let Some(host) = host else {
        let home = dir
            .or(oakagent_home)
            .or_else(|| home.map(|home| format!("{home}/.local/share/oakagent")))
            .context("no home: pass --home")?;
        return Ok(Place::Local(Local(Oakagent { program, home })));
    };
    if host.trim().is_empty() {
        bail!("--ssh needs a host");
    }
    let home = dir.context("--ssh needs --home, the home on that machine")?;
    Ok(Place::Ssh(Ssh {
        host,
        oakagent: Oakagent { program, home },
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parsed(args: &[&str]) -> anyhow::Result<Place> {
        parse(
            args.iter().map(|&arg| arg.to_owned()),
            None,
            Some("/home/me".into()),
        )
    }

    #[test]
    fn the_local_home_defaults_to_oakagents() {
        let Place::Local(Local(oakagent)) = parsed(&[]).unwrap() else {
            panic!("not local");
        };
        assert_eq!(oakagent.home, "/home/me/.local/share/oakagent");
        assert_eq!(oakagent.program, ["oakagent"]);
    }

    #[test]
    fn a_remote_home_must_be_named() {
        assert!(parsed(&["--ssh", "oakbox"]).is_err());
        assert!(parsed(&["--ssh", " ", "--home", "/srv/oak"]).is_err());
        let place = parsed(&[
            "--ssh",
            "oakbox",
            "--home",
            "/srv/oak",
            "--oakagent",
            "python -m oakagent",
        ])
        .unwrap();
        let Place::Ssh(ssh) = place else {
            panic!("not ssh");
        };
        assert_eq!(ssh.host, "oakbox");
        assert_eq!(ssh.oakagent.program, ["python", "-m", "oakagent"]);
    }

    #[test]
    fn saved_arguments_are_one_per_line_and_keep_their_spaces() {
        let text = "# my home\n--ssh\noakbox\n\n--oakagent\n  python -m oakagent  \n";
        assert_eq!(
            saved(text),
            ["--ssh", "oakbox", "--oakagent", "python -m oakagent"]
        );
    }

    #[test]
    fn help_is_asked_for_only_where_a_flag_goes() {
        let asks =
            |args: &[&str]| asks_help(&args.iter().map(|&arg| arg.to_owned()).collect::<Vec<_>>());
        assert!(asks(&["--help"]) && asks(&["-h"]));
        assert!(asks(&["--ssh", "oakbox", "--help"]));
        assert!(!asks(&["--home", "-h"]) && !asks(&[]));
    }

    #[test]
    fn an_unknown_or_unfinished_argument_is_refused() {
        assert!(parsed(&["--watch"]).is_err());
        assert!(parsed(&["--home"]).is_err());
        assert!(parsed(&["--oakagent", " "]).is_err());
    }

    #[test]
    fn each_home_and_host_keeps_its_own_audit_pin() {
        let folder = Path::new("/state");
        let local = parsed(&["--home", "/srv/oak"]).unwrap().pins(folder);
        let remote = parsed(&["--ssh", "box", "--home", "/srv/oak"]).unwrap();
        assert_eq!(local, Pins::new(folder, None, "/srv/oak"));
        assert_eq!(
            remote.pins(folder),
            Pins::new(folder, Some("box"), "/srv/oak")
        );
        assert_ne!(local, remote.pins(folder));
    }

    #[test]
    fn the_rejudged_folder_is_taken_out_before_the_place_is_read() {
        let mut given: Vec<String> = [
            "--ssh",
            "box",
            "--rejudged",
            "/srv/rj",
            "--home",
            "/srv/oak",
        ]
        .map(str::to_owned)
        .to_vec();

        assert_eq!(rejudged(&mut given).unwrap().as_deref(), Some("/srv/rj"));
        assert_eq!(given, ["--ssh", "box", "--home", "/srv/oak"]);
        assert!(parse(given, None, None).is_ok());
        let mut none: Vec<String> = vec!["--home".to_owned(), "/srv/oak".to_owned()];
        assert_eq!(rejudged(&mut none).unwrap(), None);
        assert!(rejudged(&mut vec!["--rejudged".to_owned()]).is_err());
        assert!(asks_help(&[
            "--rejudged".to_owned(),
            "-h".to_owned(),
            "--help".to_owned()
        ]));
        assert!(!asks_help(&["--rejudged".to_owned(), "-h".to_owned()]));
    }
}

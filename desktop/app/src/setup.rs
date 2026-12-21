//! The first run's setup: where oakagent runs, which home it reads and how to run it, saved to
//! the app's own arguments file so the next opening starts reading at once.

use iced::widget::{Column, button, column, container, row, text, text_input};
use iced::{Alignment, Element, Fill};

use crate::style::{self, Role, Tone};
use crate::widgets::panel;

/// The ways to run oakagent offered, the first the default.
const PROGRAMS: [&str; 2] = ["oakagent", "python -m oakagent"];

/// The setup form as typed so far.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Setup {
    /// Whether oakagent runs on another machine, reached with `ssh`.
    pub ssh: bool,
    /// The host as `ssh` takes it.
    pub host: String,
    /// The home, on the machine oakagent runs on.
    pub home: String,
    /// The command line that runs oakagent.
    pub program: String,
    /// Why the last start was refused.
    pub error: Option<String>,
}

impl Setup {
    /// Returns the form with this machine's default home filled in. On macOS, where oakagent does
    /// not run, it starts on SSH.
    pub fn new(home: String) -> Self {
        Self {
            ssh: cfg!(target_os = "macos"),
            host: String::new(),
            home,
            program: PROGRAMS[0].to_owned(),
            error: None,
        }
    }

    /// Returns the arguments the form stands for, as the command line takes them.
    pub fn args(&self) -> Vec<String> {
        let mut args = Vec::new();
        if self.ssh {
            args.extend(["--ssh".to_owned(), self.host.trim().to_owned()]);
        }
        if !self.home.trim().is_empty() {
            args.extend(["--home".to_owned(), self.home.trim().to_owned()]);
        }
        args.extend(["--oakagent".to_owned(), self.program.trim().to_owned()]);
        args
    }
}

/// A change to the form.
#[derive(Debug, Clone)]
pub enum Change {
    /// Run oakagent over `ssh`, or here.
    Ssh(bool),
    /// The host typed.
    Host(String),
    /// The home typed.
    Home(String),
    /// The command line typed or picked.
    Program(String),
    /// Save the arguments and start reading.
    Start,
}

/// Returns the arguments file's text for `args`: one per line, as [`crate::args::saved`] reads
/// it.
pub fn saved_text(args: &[String]) -> String {
    let mut said = String::from("# written by oakdash's first run\n");
    for arg in args {
        said.push_str(arg);
        said.push('\n');
    }
    said
}

/// Returns a labelled field.
pub fn field<'a, M: Clone + 'a>(
    label: &'a str,
    hint: &'a str,
    value: &str,
    change: impl Fn(String) -> M + 'a,
) -> Element<'a, M> {
    column![
        text(label).size(13).color(style::role(Role::Dim)),
        text_input(hint, value)
            .on_input(change)
            .style(style::input)
            .size(13)
            .padding([6, 10]),
    ]
    .spacing(4)
    .into()
}

/// Returns a chip, lit when `chosen`.
pub fn chip<'a, M: Clone + 'a>(said: &'a str, chosen: bool, pick: M) -> Element<'a, M> {
    button(text(said).size(12))
        .padding([4, 10])
        .style(style::tab(chosen))
        .on_press(pick)
        .into()
}

/// Returns the setup screen: here or over SSH, the host, the home and the program, and the button
/// that saves them and starts.
pub fn screen<'a, M: Clone + 'a>(setup: &'a Setup, send: fn(Change) -> M) -> Element<'a, M> {
    let mut form = Column::new().spacing(style::SPACING);
    form = form.push(
        row![
            chip("on this machine", !setup.ssh, send(Change::Ssh(false))),
            chip("over SSH", setup.ssh, send(Change::Ssh(true))),
        ]
        .spacing(4),
    );
    if setup.ssh {
        form = form.push(field("host", "user@host", &setup.host, move |host| {
            send(Change::Host(host))
        }));
    }
    form = form.push(field("home", "", &setup.home, move |home| {
        send(Change::Home(home))
    }));
    form = form.push(field("program", "", &setup.program, move |program| {
        send(Change::Program(program))
    }));
    form = form.push(
        row(PROGRAMS.map(|program| {
            chip(
                program,
                setup.program == program,
                send(Change::Program(program.to_owned())),
            )
        }))
        .spacing(4),
    );
    if let Some(error) = &setup.error {
        form = form.push(text(error.as_str()).size(13).color(style::color(Tone::Bad)));
    }
    form = form.push(
        button(text("start").size(13))
            .padding([6, 14])
            .style(style::tab(true))
            .on_press(send(Change::Start)),
    );
    container(container(panel("oakagent", None, form)).max_width(560))
        .center_x(Fill)
        .padding(style::PADDING * 3.0)
        .align_y(Alignment::Start)
        .into()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::args::{Place, parse, saved};

    #[test]
    fn the_form_saves_arguments_the_next_opening_reads_back() {
        let mut setup = Setup::new("/home/me/.local/share/oakagent".into());
        setup.ssh = false;
        let local = setup.args();
        assert_eq!(
            local,
            [
                "--home",
                "/home/me/.local/share/oakagent",
                "--oakagent",
                "oakagent"
            ]
        );
        setup.ssh = true;
        setup.host = " oakbox ".into();
        setup.home = "/srv/oak home".into();
        setup.program = "oakagent".into();
        let read = saved(&saved_text(&setup.args()));
        let Place::Ssh(ssh) = parse(read, None, None).unwrap() else {
            panic!("not ssh");
        };
        assert_eq!(
            (ssh.host.as_str(), ssh.oakagent.home.as_str()),
            ("oakbox", "/srv/oak home")
        );
    }
}

//! A desktop dashboard that watches an oakagent home, locally or over SSH, and writes to it only
//! through `oakagent identity accept`, on request.

mod ack_waits;
mod active;
mod alerts;
mod areas;
mod args;
mod brand;
mod browser;
mod clock;
mod draw;
mod fit;
mod flow;
mod format;
mod header;
mod landed;
mod list;
mod model;
mod now;
mod past;
mod posted;
mod pull;
mod queue;
mod rates;
mod recipes;
mod rejudged;
mod requests;
mod reviewed;
mod rows;
mod services;
mod setup;
mod side;
mod style;
mod summed;
mod tasks;
mod tick;
mod trails;
mod view;
mod weeks;
mod widgets;
mod work;

use std::collections::HashMap;
use std::time::Instant;

use anyhow::Context as _;
use iced::widget::operation::{self, AbsoluteOffset};
use iced::{Element, Subscription, Task, keyboard};
use oakdash_core::poll::Settings;
use oakdash_core::{
    Accepted, Config, Error, Flows, History, Operation, PrNumber, Rejudged, RepoName, Source as _,
    Update,
};

use args::Place;
use list::{ListKind, Listing};
use model::{Dashboard, Found, IdentityAccept, Opened};
use past::Past;
use setup::{Change, Setup};
use side::{Go, Side};
use summed::Summed;
use tasks::{blocking, for_page, readings, seconds};
use view::Tab;
use work::Work;

fn main() -> anyhow::Result<()> {
    let home = std::env::var("HOME").ok();
    let mut given: Vec<String> = std::env::args().skip(1).collect();
    let mut first_run = false;
    if given.is_empty()
        && let Some(home) = &home
    {
        let path = format!("{home}/{}", args::SAVED);
        match std::fs::read_to_string(&path) {
            Ok(text) => given = args::saved(&text),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => first_run = true,
            Err(error) => return Err(error).with_context(|| format!("cannot read {path}")),
        }
    }
    if args::asks_help(&given) {
        println!("{}", args::USAGE);
        return Ok(());
    }
    let rejudged = args::rejudged(&mut given)?;
    let place = args::parse(given, std::env::var("OAKAGENT_HOME").ok(), home)?;
    let setup = first_run.then(|| {
        let Place::Local(local) = &place else {
            unreachable!("no arguments read the home on this machine");
        };
        Setup::new(local.0.home.clone())
    });
    let _reaper = Reaper;
    let window = iced::window::Settings {
        size: iced::Size::new(WIDTH, 860.0),
        min_size: Some(iced::Size::new(1000.0, 700.0)),
        ..iced::window::Settings::default()
    };
    iced::application(
        move || App::new(place.clone(), setup.clone()).rejudging(rejudged.clone()),
        App::update,
        App::view,
    )
    .title(App::title)
    .subscription(App::subscription)
    .window(window)
    .theme(|_: &App| style::theme())
    .font(style::SANS_BYTES)
    .font(style::SANS_SEMI_BYTES)
    .font(style::MONO_BYTES)
    .font(style::MONO_BOLD_BYTES)
    .default_font(style::SANS)
    .run()?;
    Ok(())
}

/// Kills the oakagent and `ssh` commands still running when the app ends, however `main` returns.
struct Reaper;

impl Drop for Reaper {
    fn drop(&mut self) {
        oakdash_core::source::kill_running();
    }
}

/// An event the app reacts to: a reading or a command's answer arriving, or the user acting.
/// Each answer carries its question, so an answer to an earlier question is told apart.
#[derive(Debug, Clone)]
enum Message {
    /// A reading of the poller arrived.
    Read(Update),
    /// A second passed, so the age of the last reading is drawn again.
    Second,
    /// Show this tab.
    Show(Tab),
    /// Open the page of this repository's pull request.
    Open(String, PrNumber),
    /// Open a page on GitHub in the browser.
    Browse(String),
    /// The readings of that pull request's page.
    Opened(String, PrNumber, Found),
    /// Accept the change of identity of the pull request's head.
    AcceptIdentity(String, PrNumber, Option<String>),
    /// The answer of `identity accept` for the pull request.
    IdentityAccepted(String, PrNumber, Result<Accepted, Error>),
    /// The answer of `config`.
    Configured(Result<Config, Error>),
    /// A change to the first run's setup.
    Setup(Change),
    /// The shown tab was scrolled to this offset, kept for when it is shown again.
    Scrolled(f32),
    /// Open every row of a section on its own page.
    SeeAll(ListKind),
    /// Show this page of the full list.
    Turn(usize),
    /// A drop or an outcome was clicked in the shown flow, or clicked again.
    Picked(Option<flow::Pick>),
    /// Open, or read again, where the findings of the last days went, of a repository or all.
    Sum(u32, Option<String>),
    /// The answer of `flows` for those days and that repository.
    Summed(u32, Option<String>, Result<Flows, Error>),
    /// The answer of `rejudge`.
    Rejudged(Result<Rejudged, Error>),
    /// The history of a repository, or of all, was asked for.
    Recall(Option<String>),
    /// The answer of `history` for that repository.
    Recalled(Option<String>, Result<History, Error>),
    /// A page of the side column was picked, by a click or its key.
    Side(Side),
    /// How the work ran over a span of days was asked for.
    Operate(u32),
    /// The answer of `operation` for those days.
    Operated(u32, Result<Operation, Error>),
    /// Show the keys, or hide them.
    Help,
    /// Escape was pressed: it hides the keys when they show, and otherwise shows Now.
    Escape,
}

/// The width the window opens at.
const WIDTH: f32 = 1280.0;

/// How many findings of each drop and outcome the summed flows name.
const EXAMPLES: u32 = 8;

struct App {
    place: Place,
    /// The first run's setup, shown instead of the dashboard until it is saved; nothing is read
    /// meanwhile.
    setup: Option<Setup>,
    dashboard: Dashboard,
    tab: Tab,
    /// How far down each tab was left.
    offsets: HashMap<Tab, f32>,
    /// The folder of `oakagent rejudge` whose sample the Findings page shows.
    rejudged: Option<String>,
}

impl App {
    fn new(place: Place, setup: Option<Setup>) -> Self {
        Self {
            place,
            setup,
            dashboard: Dashboard::default(),
            tab: Tab::default(),
            offsets: HashMap::new(),
            rejudged: None,
        }
    }

    /// Returns the app with the Findings page showing the sample kept in `folder`.
    fn rejudging(self, folder: Option<String>) -> Self {
        Self {
            rejudged: folder,
            ..self
        }
    }

    fn title(&self) -> String {
        if self.setup.is_some() {
            return "oakdash: setup".into();
        }
        format!("oakdash: {}", self.where_read())
    }

    /// Returns the home read, as `host:home` over SSH.
    fn where_read(&self) -> String {
        match &self.place {
            Place::Local(local) => local.0.home.clone(),
            Place::Ssh(ssh) => format!("{}:{}", ssh.host, ssh.oakagent.home),
        }
    }

    fn update(&mut self, message: Message) -> Task<Message> {
        if self.setup.is_some() {
            if let Message::Setup(change) = message {
                return self.on_setup(change);
            }
            return Task::none();
        }
        match message {
            Message::Read(update) => self.dashboard.apply(update),
            Message::Second if self.tab == Tab::Now => return self.ask_tick(),
            Message::Show(tab) => {
                self.tab = tab;
                self.dashboard.confirming = None;
                return self.back();
            }
            Message::Scrolled(y) => {
                self.offsets.insert(self.tab, y);
            }
            Message::Open(repo, number) => return self.open_pull(&repo, number),
            Message::Browse(url) => browser::browse(&url),
            Message::Opened(repo, number, found) => self.opened(&repo, number, found),
            Message::Configured(found) => self.dashboard.config.take(found),
            Message::AcceptIdentity(repo, number, head) => {
                // The acceptance writes to the home, so it takes a second press, on a button
                // that names the head, and not so soon that it is the same click.
                let asked = self.dashboard.confirming.as_ref();
                match asked {
                    Some(asked) if asked.of(&repo, number, head.as_deref()) => {
                        if asked.at.elapsed() >= model::Confirming::PAUSE {
                            self.dashboard.confirming = None;
                            return self.accept_identity(repo, number, head);
                        }
                    }
                    _ => {
                        self.dashboard.confirming = Some(model::Confirming {
                            repo,
                            number,
                            head,
                            at: Instant::now(),
                        });
                    }
                }
            }
            Message::IdentityAccepted(repo, number, found) => {
                return self.identity_accepted(&repo, number, found);
            }
            Message::SeeAll(kind) => return self.see_all(kind),
            Message::Turn(page) => return self.turn(page),
            Message::Picked(pick) => {
                if let Some(summed) = &mut self.dashboard.summed {
                    summed.picked = pick;
                }
            }
            Message::Sum(days, repo) => return self.sum(days, repo),
            Message::Summed(days, repo, found) => {
                if let Some(summed) = &mut self.dashboard.summed {
                    summed.take(days, repo.as_deref(), found);
                }
            }
            Message::Rejudged(found) => {
                if let Some(summed) = &mut self.dashboard.summed {
                    summed.rejudged = Some(found.map(|found| rejudged::of_rejudged(&found)));
                }
            }
            Message::Side(side) => {
                return match side.go(&self.dashboard) {
                    Go::Show(tab) => self.update(Message::Show(tab)),
                    Go::Sum(days, repo) => self.sum(days, repo),
                    Go::Recall(repo) => self.recall(repo),
                    Go::Operate(days) => self.operate(days),
                };
            }
            Message::Operate(days) => return self.operate(days),
            Message::Operated(days, found) => {
                if let Some(work) = &mut self.dashboard.work {
                    work.take(days, found);
                }
            }
            Message::Recall(repo) => return self.recall(repo),
            Message::Recalled(repo, found) => {
                if let Some(past) = &mut self.dashboard.past {
                    past.take(repo.as_deref(), found);
                }
            }
            Message::Second | Message::Setup(_) => {}
            Message::Help => self.dashboard.help = !self.dashboard.help,
            Message::Escape if self.dashboard.help => self.dashboard.help = false,
            Message::Escape => return self.update(Message::Show(Tab::Now)),
        }
        Task::none()
    }

    /// Opens every row of `kind` on the full-list page, returning the task that puts the page at
    /// its top.
    fn see_all(&mut self, kind: ListKind) -> Task<Message> {
        self.dashboard.listing = Some(Listing::new(kind));
        self.tab = Tab::List;
        self.offsets.remove(&Tab::List);
        self.back()
    }

    /// Opens where the findings of the last `days` went, of `repo` or all, and reads it.
    fn sum(&mut self, days: u32, repo: Option<String>) -> Task<Message> {
        let repos = self
            .dashboard
            .summed
            .take()
            .map(|summed| summed.repos)
            .unwrap_or_default();
        self.dashboard.summed = Some(Summed::new(days, repo.clone(), repos));
        self.tab = Tab::Summed;
        let (place, asked) = (self.place.clone(), repo.clone());
        let read = blocking(
            move || {
                let asked = asked.as_deref().map(RepoName::new).transpose()?;
                place.flows(days, asked.as_ref(), EXAMPLES)
            },
            move |found| Message::Summed(days, repo, found),
        );
        let Some(folder) = self.rejudged.clone() else {
            return Task::batch([self.back(), read]);
        };
        let place = self.place.clone();
        let judged = blocking(move || place.rejudged(&folder), Message::Rejudged);
        Task::batch([self.back(), read, judged])
    }

    /// Opens how the work ran over the last `days` days, and reads it.
    fn operate(&mut self, days: u32) -> Task<Message> {
        self.dashboard.work = Some(Work::new(days));
        self.tab = Tab::Work;
        let place = self.place.clone();
        let read = blocking(
            move || place.operation(days),
            move |found| Message::Operated(days, found),
        );
        Task::batch([self.back(), read])
    }

    /// Opens the whole history of `repo`, or of all, and reads it.
    fn recall(&mut self, repo: Option<String>) -> Task<Message> {
        let repos = self
            .dashboard
            .past
            .take()
            .map(|past| past.repos)
            .unwrap_or_default();
        self.dashboard.past = Some(Past::new(repo.clone(), repos));
        self.tab = Tab::Past;
        let (place, asked) = (self.place.clone(), repo.clone());
        let read = blocking(
            move || {
                let asked = asked.as_deref().map(RepoName::new).transpose()?;
                place.history(asked.as_ref())
            },
            move |found| Message::Recalled(repo, found),
        );
        Task::batch([self.back(), read])
    }

    /// Shows `page` of the open full list, returning the task that puts the page at its top.
    fn turn(&mut self, page: usize) -> Task<Message> {
        let total = self
            .dashboard
            .listing
            .as_ref()
            .map_or(0, |listing| list::total(&self.dashboard, &listing.kind));
        if let Some(listing) = self.dashboard.listing.as_mut() {
            listing.turn(page, total);
        }
        self.offsets.remove(&Tab::List);
        self.back()
    }

    /// Opens the page of `repo` and `number`, returning the tasks that read it and its comments.
    fn open_pull(&mut self, repo: &str, number: PrNumber) -> Task<Message> {
        self.dashboard.pull = Some(Opened::new(repo.to_owned(), number));
        self.dashboard.confirming = None;
        self.tab = Tab::Pull;
        self.offsets.remove(&Tab::Pull);
        let named = RepoName::new(repo);
        let (place, asked, back) = (self.place.clone(), named.clone(), self.back());
        let pull = for_page(
            repo,
            number,
            move || asked.and_then(|asked| place.pull(&asked, number).map(Box::new)),
            Found::Pull,
        );
        let (place, asked) = (self.place.clone(), named);
        let comments = for_page(
            repo,
            number,
            move || asked.and_then(|asked| place.pull_comments(&asked, number)),
            Found::Comments,
        );
        let (place, asked) = (self.place.clone(), RepoName::new(repo));
        let flow = for_page(
            repo,
            number,
            move || {
                let asked = asked?;
                let Some(newest) = place.runs(&asked, number, 1)?.runs.into_iter().next() else {
                    return Ok(None);
                };
                Ok(Some(trails::of_run(&place.run_flow(&newest.run)?)))
            },
            Found::Flow,
        );
        Task::batch([back, pull, comments, flow])
    }

    /// Handles a change to the first run's setup; a start that parses saves the arguments and
    /// starts reading the home.
    fn on_setup(&mut self, change: Change) -> Task<Message> {
        let Some(setup) = self.setup.as_mut() else {
            return Task::none();
        };
        match change {
            Change::Ssh(ssh) => setup.ssh = ssh,
            Change::Host(host) => setup.host = host,
            Change::Home(home) => setup.home = home,
            Change::Program(program) => setup.program = program,
            Change::Start => {
                let given = setup.args();
                let saved = std::env::var("HOME")
                    .map_err(anyhow::Error::from)
                    .and_then(|home| {
                        let place = args::parse(given.clone(), None, Some(home.clone()))?;
                        let path = std::path::Path::new(&home).join(args::SAVED);
                        if let Some(folder) = path.parent() {
                            std::fs::create_dir_all(folder)?;
                        }
                        std::fs::write(&path, setup::saved_text(&given))?;
                        Ok(place)
                    });
                match saved {
                    Ok(place) => {
                        self.place = place;
                        self.setup = None;
                    }
                    Err(error) => setup.error = Some(format!("{error:#}")),
                }
            }
        }
        Task::none()
    }

    /// Takes a reading of the pull request open on its own page; a reading of one left
    /// behind is dropped.
    fn opened(&mut self, repo: &str, number: PrNumber, found: Found) {
        if let Some(opened) = self
            .dashboard
            .pull
            .as_mut()
            .filter(|opened| (opened.repo.as_str(), opened.number) == (repo, number))
        {
            opened.take(found);
        }
    }

    /// Returns the task that accepts the change of identity of the pull request's head,
    /// marking the acceptance as out.
    fn accept_identity(
        &mut self,
        repo: String,
        number: PrNumber,
        head: Option<String>,
    ) -> Task<Message> {
        let named = RepoName::new(&repo);
        let accepting = self.dashboard.accepting.insert(IdentityAccept {
            repo,
            number,
            result: model::Reading::Waiting,
        });
        match named {
            Ok(named) => {
                let (place, repo) = (self.place.clone(), accepting.repo.clone());
                blocking(
                    move || place.accept_identity(&named, number, head.as_deref()),
                    move |found| Message::IdentityAccepted(repo, number, found),
                )
            }
            Err(error) => {
                accepting.result = Err(error).into();
                Task::none()
            }
        }
    }

    /// Takes the answer of `identity accept`, reading the reviews again once it went through;
    /// the answer to an acceptance a later one replaced is dropped.
    fn identity_accepted(
        &mut self,
        repo: &str,
        number: PrNumber,
        found: Result<Accepted, Error>,
    ) -> Task<Message> {
        let asked =
            |asked: &&mut IdentityAccept| (asked.repo.as_str(), asked.number) == (repo, number);
        let Some(asked) = self.dashboard.accepting.as_mut().filter(asked) else {
            return Task::none();
        };
        let done = found.is_ok();
        asked.result = found.into();
        if !done {
            return Task::none();
        }
        let place = self.place.clone();
        blocking(
            move || {
                place
                    .reviews(Settings::default().reviews_limit)
                    .map(Box::new)
            },
            |found| Message::Read(Update::Reviews(found)),
        )
    }

    /// Returns the task that reads the configuration once, for the tick line's `tick.max_prs`.
    fn ask_tick(&mut self) -> Task<Message> {
        if std::mem::replace(&mut self.dashboard.config_asked, true) {
            return Task::none();
        }
        let place = self.place.clone();
        blocking(move || place.config(), Message::Configured)
    }

    /// Returns the task that puts the open tab's page back where it was left, or at the top.
    fn back(&self) -> Task<Message> {
        let y = self.offsets.get(&self.tab).copied().unwrap_or(0.0);
        operation::scroll_to(
            view::PAGE,
            AbsoluteOffset {
                x: None,
                y: Some(y),
            },
        )
    }

    fn view(&self) -> Element<'_, Message> {
        if let Some(setup) = &self.setup {
            return setup::screen(setup, Message::Setup);
        }
        view::window(
            &self.dashboard,
            self.tab,
            view::Sends {
                show: Message::Show,
                open: Message::Open,
                browse: Message::Browse,
                accept_identity: Message::AcceptIdentity,
                scrolled: Message::Scrolled,
                see_all: Message::SeeAll,
                turn: Message::Turn,
                pick: Message::Picked,
                sum: Message::Sum,
                recall: Message::Recall,
                operate: Message::Operate,
                side: Message::Side,
            },
        )
    }

    fn subscription(&self) -> Subscription<Message> {
        if self.setup.is_some() {
            return Subscription::none();
        }
        Subscription::batch([
            Subscription::run_with(self.place.clone(), readings),
            Subscription::run(seconds),
            keyboard::listen().filter_map(shortcut),
        ])
    }
}

/// Returns the message a key press no widget took stands for: `1` to `4` open the pages of the
/// side column, `?` shows the keys, and Escape hides them or goes back to the Now page.
fn shortcut(event: keyboard::Event) -> Option<Message> {
    let keyboard::Event::KeyPressed {
        key, modified_key, ..
    } = event
    else {
        return None;
    };
    // `key` drops Shift on some layouts, so a shifted symbol is read from `modified_key`.
    if modified_key.as_ref() == keyboard::Key::Character("?") {
        return Some(Message::Help);
    }
    match key.as_ref() {
        keyboard::Key::Named(keyboard::key::Named::Escape) => Some(Message::Escape),
        keyboard::Key::Character(digit) => {
            let at = digit.parse::<usize>().ok()?.checked_sub(1)?;
            side::ALL.get(at).copied().map(Message::Side)
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_identity_answer_meets_its_own_pull_request() {
        let place = args::parse(Vec::new(), None, Some("/home/someone".into())).unwrap();
        let mut app = App::new(place, None);
        let widget = |number, head: &str| {
            Message::AcceptIdentity("acme/widget".into(), PrNumber(number), Some(head.into()))
        };
        // The second press confirms only once the pause has passed since the first.
        let paused = |app: &mut App| {
            if let Some(asked) = app.dashboard.confirming.as_mut() {
                asked.at = Instant::now()
                    .checked_sub(model::Confirming::PAUSE)
                    .unwrap();
            }
        };
        // The first press only asks to confirm, and a press for another pull request starts over.
        let _ = app.update(widget(1, "a1"));
        assert!(app.dashboard.accepting.is_none());
        let _ = app.update(widget(2, "b1"));
        assert!(app.dashboard.accepting.is_none());
        // A double click is one press.
        let _ = app.update(widget(1, "a1"));
        let _ = app.update(widget(1, "a1"));
        assert!(app.dashboard.accepting.is_none() && app.dashboard.confirming.is_some());
        // A press for a head read since starts over too.
        paused(&mut app);
        let _ = app.update(widget(1, "a2"));
        assert!(app.dashboard.accepting.is_none());
        paused(&mut app);
        let _ = app.update(widget(1, "a2"));
        let _ = app.update(widget(2, "b1"));
        paused(&mut app);
        let _ = app.update(widget(2, "b1"));
        assert!(app.dashboard.confirming.is_none());
        let answer = |number| {
            Message::IdentityAccepted(
                "acme/widget".into(),
                PrNumber(number),
                Err(Error::Refused("no identity hold".into())),
            )
        };
        let _ = app.update(answer(1));
        let pending = app.dashboard.accepting.as_ref().unwrap();
        assert_eq!(
            (pending.number, &pending.result),
            (PrNumber(2), &model::Reading::Waiting)
        );
        let _ = app.update(answer(2));
        let done = app.dashboard.accepting.as_ref().unwrap();
        assert!(matches!(
            &done.result,
            model::Reading::Failed {
                error: Error::Refused(_),
                ..
            }
        ));
    }

    #[test]
    fn back_from_a_full_list_restores_now_and_its_scroll() {
        let place = args::parse(Vec::new(), None, Some("/home/someone".into())).unwrap();
        let mut app = App::new(place, None);
        let _ = app.update(Message::Scrolled(420.0));
        let _ = app.update(Message::SeeAll(ListKind::Queue));
        assert_eq!(app.tab, Tab::List);
        assert_eq!(app.offsets.get(&Tab::List), None);
        let _ = app.update(Message::Scrolled(90.0));
        let _ = app.update(Message::Escape);
        assert_eq!(app.tab, Tab::Now);
        assert_eq!(app.offsets.get(&Tab::Now), Some(&420.0));
        let _ = app.update(Message::SeeAll(ListKind::Mentions));
        assert_eq!(app.offsets.get(&Tab::List), None);
    }
}

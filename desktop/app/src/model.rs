//! The dashboard's state: the latest reading of each kind and the newest events.

use std::collections::VecDeque;
use std::time::Instant;

use crate::alerts::broken;
use crate::list::Listing;
use crate::past::Past;
use crate::summed::Summed;
use crate::trails::Trails;
use crate::work::Work;

use oakdash_core::{
    Accepted, Chain, Comments, Config, Error, Event, EventKind, Events, Fixes, Logs, Mentions,
    Pinning, PrNumber, Pull, Reviews, Status, Update,
};

/// How many of the newest events the dashboard keeps, a busy day of them.
pub const KEPT_EVENTS: usize = 3000;

/// One change of identity asked of `identity accept`: the pull request and oakagent's answer,
/// waiting while it is out.
#[derive(Debug, Clone, PartialEq)]
pub struct IdentityAccept {
    /// The repository, `owner/name`.
    pub repo: String,
    /// The pull request.
    pub number: PrNumber,
    /// The answer of `identity accept`.
    pub result: Reading<Accepted>,
}

/// The state of one kind of reading.
#[derive(Debug, Clone, PartialEq, Default)]
pub enum Reading<T> {
    /// Nothing read yet.
    #[default]
    Waiting,
    /// The last reading.
    Read(T),
    /// The last reading failed. `last` is the latest that succeeded, shown as stale.
    Failed {
        /// Why it failed.
        error: Error,
        /// The latest reading that succeeded.
        last: Option<T>,
    },
}

impl<T> From<Result<T, Error>> for Reading<T> {
    /// Returns `result` as a first reading, with no earlier one to keep.
    fn from(result: Result<T, Error>) -> Self {
        match result {
            Ok(value) => Self::Read(value),
            Err(error) => Self::Failed { error, last: None },
        }
    }
}

impl<T> Reading<T> {
    /// Takes a new reading, keeping the latest good one when it failed.
    pub fn take(&mut self, result: Result<T, Error>) {
        *self = match (result, std::mem::take(self)) {
            (Ok(value), _) => Self::Read(value),
            (
                Err(error),
                Self::Read(last)
                | Self::Failed {
                    last: Some(last), ..
                },
            ) => Self::Failed {
                error,
                last: Some(last),
            },
            (Err(error), _) => Self::Failed { error, last: None },
        };
    }

    /// Returns the latest reading that succeeded.
    pub fn latest(&self) -> Option<&T> {
        match self {
            Self::Read(value)
            | Self::Failed {
                last: Some(value), ..
            } => Some(value),
            _ => None,
        }
    }

    /// Returns why the last reading failed.
    pub fn error(&self) -> Option<&Error> {
        match self {
            Self::Failed { error, .. } => Some(error),
            _ => None,
        }
    }
}

/// Every reading the dashboard shows.
#[derive(Debug, Default)]
pub struct Dashboard {
    /// `status`.
    pub status: Reading<Box<Status>>,
    /// `fixes`.
    pub fixes: Reading<Fixes>,
    /// `reviews`.
    pub reviews: Reading<Box<Reviews>>,
    /// The audit chain as checked here; a break stays until a check finds the log whole.
    pub audit: Reading<Chain>,
    /// Why the latest audit check failed without a verdict while `audit` holds a break.
    pub audit_unread: Option<Error>,
    /// Why the audit pin kept on this machine could not be read when the poller started. The
    /// checks since then trust their first reading of the log, so this stays until a relaunch.
    pub pin_unread: Option<String>,
    /// Why the latest audit pin could not be kept on this machine.
    pub pin_unkept: Option<String>,
    /// `logs`.
    pub logs: Reading<Logs>,
    /// `mentions`; an oakagent without the command fails every reading of it.
    pub mentions: Reading<Mentions>,
    /// The events read so far.
    pub feed: Feed,
    /// The pull request open on its own page, read when it was opened.
    pub pull: Option<Opened>,
    /// `config`, read once for `tick.max_prs`.
    pub config: Reading<Config>,
    /// Whether `config` was asked for.
    pub config_asked: bool,
    /// The last change of identity accepted from a pull request's page.
    pub accepting: Option<IdentityAccept>,
    /// The pull request whose change of identity was asked to be accepted once, and is accepted
    /// when asked again for the same head; leaving its page forgets it.
    pub confirming: Option<Confirming>,
    /// The full list open on its own page, opened from a section's `+N`.
    pub listing: Option<Listing>,
    /// The page of where the findings of recent reviews went, once opened.
    pub summed: Option<Summed>,
    /// The page of the whole history of the comments posted, once opened.
    pub past: Option<Past>,
    /// The page of how the work ran, once opened.
    pub work: Option<Work>,
    /// Whether the keyboard's shortcuts are shown.
    pub help: bool,
    /// When `status` was last read without failing.
    pub read_at: Option<Instant>,
}

impl Dashboard {
    /// Returns the configuration's `tick.max_prs`, the reviews a tick takes at most; `None` until
    /// the configuration is read.
    pub fn review_cap(&self) -> Option<u64> {
        self.config
            .latest()?
            .config
            .get("tick")?
            .get("max_prs")?
            .as_u64()
    }
}

/// A pull request opened on its own page.
#[derive(Debug)]
pub struct Opened {
    /// Its repository.
    pub repo: String,
    /// Its number.
    pub number: PrNumber,
    /// The reading of `pr`, `Waiting` until it is back.
    pub found: Reading<Box<Pull>>,
    /// The comments oakagent posted on it.
    pub comments: Reading<Comments>,
    /// Where the findings of its newest review run went; `None` when it has no run.
    pub flow: Reading<Option<Trails>>,
    /// When `pr` was last read without failing.
    pub read_at: Option<Instant>,
}

/// One reading taken for the pull request's page.
#[derive(Debug, Clone)]
pub enum Found {
    /// `pr`.
    Pull(Result<Box<Pull>, Error>),
    /// `comments REPO NUMBER`.
    Comments(Result<Comments, Error>),
    /// `runs REPO NUMBER`, then `run` on the newest.
    Flow(Result<Option<Trails>, Error>),
}

impl Opened {
    /// Returns the page of `repo` and `number`, with nothing read yet.
    pub fn new(repo: String, number: PrNumber) -> Self {
        Self {
            repo,
            number,
            found: Reading::default(),
            comments: Reading::default(),
            flow: Reading::default(),
            read_at: None,
        }
    }

    /// Takes one reading for the page.
    pub fn take(&mut self, found: Found) {
        match found {
            Found::Pull(found) => {
                if found.is_ok() {
                    self.read_at = Some(Instant::now());
                }
                self.found.take(found);
            }
            Found::Comments(found) => self.comments.take(found),
            Found::Flow(found) => self.flow.take(found),
        }
    }
}

impl Dashboard {
    /// Takes an audit check, keeping a break reported through checks that could not read the log,
    /// since only a chain that checks out says the log is whole again.
    fn take_audit(&mut self, found: Result<Chain, Error>) {
        match found {
            Err(error) if !broken(&error) && self.audit.error().is_some_and(broken) => {
                self.audit_unread = Some(error);
            }
            found => {
                self.audit_unread = None;
                self.audit.take(found);
            }
        }
    }

    /// Takes one reading from the poller.
    pub fn apply(&mut self, update: Update) {
        match update {
            Update::Status(found) => {
                if found.is_ok() {
                    self.read_at = Some(Instant::now());
                }
                self.status.take(found);
            }
            Update::Fixes(found) => self.fixes.take(found),
            Update::Reviews(found) => self.reviews.take(found),
            Update::Audit(found) => self.take_audit(found),
            Update::Pin(Pinning::Unread(why)) => self.pin_unread = Some(why),
            Update::Pin(Pinning::Unkept(why)) => self.pin_unkept = Some(why),
            Update::Pin(Pinning::Kept) => self.pin_unkept = None,
            Update::Logs(found) => self.logs.take(found),
            Update::Mentions(found) => self.mentions.take(found),
            Update::Events(found) => self.feed.take(found),
        }
    }
}

/// The newest events, oldest first.
#[derive(Debug, Default)]
pub struct Feed {
    events: VecDeque<Event>,
    /// Why the last reading of events failed.
    pub error: Option<Error>,
    /// Whether events were lost before the latest reading, so the reviews in flight may be
    /// wrong.
    pub gap: bool,
}

impl Feed {
    /// Returns the events held, oldest first.
    pub fn events(&self) -> impl Iterator<Item = &Event> {
        self.events.iter()
    }

    /// Takes a page of events. Events already held are skipped, so a page read twice adds
    /// nothing. A lost page that begins at or before the newest event held, or that is empty with
    /// its `next` below the newest held, is the feed restarted, and replaces the events held. `gap`
    /// holds whether the latest page was lost.
    pub fn take(&mut self, found: Result<Events, Error>) {
        match found {
            Ok(page) => {
                self.error = None;
                self.gap = page.lost;
                let restarted = page.lost
                    && self.events.back().is_some_and(|newest| {
                        page.events
                            .first()
                            .map_or(page.next < newest.seq, |first| first.seq <= newest.seq)
                    });
                if restarted {
                    self.events.clear();
                }
                let newest = self.events.back().map(|event| event.seq);
                self.events.extend(
                    page.events
                        .into_iter()
                        .filter(|event| newest.is_none_or(|seq| event.seq > seq)),
                );
                let extra = self.events.len().saturating_sub(KEPT_EVENTS);
                self.events.drain(..extra);
            }
            Err(error) => self.error = Some(error),
        }
    }

    /// Returns the events of the tick running, from its start; `None` while no tick runs, or
    /// when its start is older than the events held.
    pub fn open_tick(&self) -> Option<Vec<&Event>> {
        let start = self
            .events
            .iter()
            .rposition(|event| matches!(event.kind, EventKind::TickStarted))?;
        let since: Vec<&Event> = self.events.range(start..).collect();
        let ended = since
            .iter()
            .any(|event| matches!(event.kind, EventKind::TickEnded { .. }));
        (!ended).then_some(since)
    }
}

#[cfg(test)]
mod tests {
    use oakdash_core::{ChainHash, Cursor, Timestamp};

    use super::*;

    #[test]
    fn a_break_stays_until_a_check_finds_the_log_whole() {
        let mut dashboard = Dashboard::default();
        dashboard.apply(Update::Audit(Err(Error::ChainBroken { line: 3 })));
        dashboard.apply(Update::Audit(Err(Error::Unreachable("down".into()))));
        assert_eq!(
            dashboard.audit.error(),
            Some(&Error::ChainBroken { line: 3 })
        );
        assert_eq!(
            dashboard.audit_unread,
            Some(Error::Unreachable("down".into()))
        );
        let chain = Chain::new(4, ChainHash::genesis());
        dashboard.apply(Update::Audit(Ok(chain.clone())));
        assert_eq!(dashboard.audit.latest(), Some(&chain));
        assert_eq!(dashboard.audit_unread, None);
        dashboard.apply(Update::Audit(Err(Error::Unreachable("down".into()))));
        assert_eq!(dashboard.audit_unread, None);
        assert!(dashboard.audit.error().is_some_and(|error| !broken(error)));
    }

    fn page(kinds: impl IntoIterator<Item = (u64, EventKind)>) -> Events {
        let events: Vec<Event> = kinds
            .into_iter()
            .map(|(seq, kind)| Event {
                seq: Cursor(seq),
                at: Timestamp::new(format!("2026-11-23T00:00:{seq:02}+00:00")),
                kind,
            })
            .collect();
        let next = events.last().map_or(Cursor(0), |event| event.seq);
        Events {
            schema_version: 1,
            events,
            next,
            lost: false,
        }
    }

    fn seqs(feed: &Feed) -> Vec<u64> {
        feed.events().map(|event| event.seq.0).collect()
    }

    #[test]
    fn a_failed_reading_keeps_the_last_good_one() {
        let mut reading = Reading::default();
        reading.take(Err(Error::Unreachable("down".into())));
        assert_eq!(reading.latest(), None::<&u32>);
        reading.take(Ok(7));
        reading.take(Err(Error::Unreachable("down".into())));
        assert_eq!(reading.latest(), Some(&7));
        assert!(reading.error().is_some());
        reading.take(Ok(8));
        assert_eq!((reading.latest(), reading.error()), (Some(&8), None));
    }

    #[test]
    fn the_open_tick_runs_from_its_start_until_it_ends() {
        let mut feed = Feed::default();
        feed.take(Ok(page([(1, EventKind::TickStarted)])));
        assert_eq!(feed.open_tick().map(|events| events.len()), Some(1));
        feed.take(Ok(page([(
            2,
            EventKind::TickEnded {
                outcome: oakdash_core::status::TickOutcome::Ok,
                counts: None,
            },
        )])));
        assert!(feed.open_tick().is_none());
        feed.take(Ok(page([(3, EventKind::TickStarted)])));
        let open: Vec<u64> = feed.open_tick().unwrap().iter().map(|e| e.seq.0).collect();
        assert_eq!(open, [3]);
    }

    #[test]
    fn a_restarted_feed_replaces_the_events_and_the_gap_clears() {
        let mut feed = Feed::default();
        feed.take(Ok(page([
            (7, EventKind::TickStarted),
            (8, EventKind::TickStarted),
        ])));
        let mut restarted = page([(1, EventKind::TickStarted)]);
        restarted.lost = true;
        feed.take(Ok(restarted));
        assert!(feed.gap);
        assert_eq!(seqs(&feed), [1]);
        feed.take(Ok(page([(2, EventKind::TickStarted)])));
        assert!(!feed.gap);
        assert_eq!(seqs(&feed), [1, 2]);
    }

    #[test]
    fn an_empty_lost_page_behind_the_newest_event_restarts_the_feed() {
        let mut feed = Feed::default();
        feed.take(Ok(page([
            (7, EventKind::TickStarted),
            (8, EventKind::TickStarted),
        ])));
        let mut emptied = page([]);
        emptied.next = Cursor(2);
        emptied.lost = true;
        feed.take(Ok(emptied));
        assert!(feed.gap && feed.events().next().is_none());
        feed.take(Ok(page([(3, EventKind::TickStarted)])));
        assert_eq!(seqs(&feed), [3]);
    }

    #[test]
    fn a_page_read_again_adds_nothing_and_the_oldest_events_go() {
        let mut feed = Feed::default();
        feed.take(Ok(page((1..=3).map(|n| (n, EventKind::TickStarted)))));
        feed.take(Ok(page((2..=4).map(|n| (n, EventKind::TickStarted)))));
        assert_eq!(seqs(&feed), [1, 2, 3, 4]);
        let total = u64::try_from(KEPT_EVENTS).unwrap() + 10;
        feed.take(Ok(page((5..=total).map(|n| (n, EventKind::TickStarted)))));
        assert_eq!(feed.events().count(), KEPT_EVENTS);
        assert_eq!(seqs(&feed)[0], 11);
    }
}

/// A first press to accept a change of identity, waiting for the second.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Confirming {
    /// The pull request's repository.
    pub repo: String,
    /// The pull request's number.
    pub number: PrNumber,
    /// The head the confirming button names.
    pub head: Option<String>,
    /// When the first press came; a second press sooner is taken as the same click.
    pub at: Instant,
}

impl Confirming {
    /// The shortest wait between the two presses, so a double click does not confirm.
    pub const PAUSE: std::time::Duration = std::time::Duration::from_millis(500);

    /// Returns whether this asks for `repo`, `number` and `head`.
    pub fn of(&self, repo: &str, number: PrNumber, head: Option<&str>) -> bool {
        (self.repo.as_str(), self.number, self.head.as_deref()) == (repo, number, head)
    }
}

//! Readings taken on a background thread and sent over a channel, for a UI that must not block.

use std::sync::mpsc::{self, RecvTimeoutError, Sender};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use crate::chain::Chain;
use crate::pins::Pins;
use crate::source::Source;
use crate::{Cursor, Error, Events, Fixes, Logs, Mentions, Reviews, Status};

/// How often to read and how much.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Settings {
    /// The pause between one round of readings and the next.
    pub every: Duration,
    /// The rounds each fix run reports, as `fixes --rounds`.
    pub fix_rounds: u32,
    /// The most events one reading returns, as `events --limit`.
    pub events_limit: u32,
    /// The lines each log file reports, as `logs --tail`.
    pub log_tail: u32,
    /// The reviews one reading returns, as `reviews --limit`.
    pub reviews_limit: u32,
    /// The mentions one reading returns, as `mentions --limit`.
    pub mentions_limit: u32,
    /// How far back before the newest event the first events reading reaches.
    pub history: Duration,
    /// The events held at which the first reading stops reaching back; the last page may pass
    /// it.
    pub history_most: usize,
    /// The rounds from one audit check to the next, the first round's included: `audit --log`
    /// prints the whole log, which no command offers from a record on, so it is read seldom.
    pub audit_every: u32,
    /// Where the audit pin is kept across launches; `None` keeps it only while the poller runs.
    pub pins: Option<Pins>,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            every: Duration::from_secs(10),
            fix_rounds: 3,
            events_limit: 100,
            log_tail: 100,
            reviews_limit: 50,
            mentions_limit: 50,
            history: Duration::from_hours(6),
            history_most: 1000,
            audit_every: 10,
            pins: None,
        }
    }
}

/// One reading, sent as soon as it is taken.
#[derive(Debug, Clone, PartialEq)]
pub enum Update {
    /// `status --json`, boxed for being the largest by far.
    Status(Result<Box<Status>, Error>),
    /// `fixes --json`.
    Fixes(Result<Fixes, Error>),
    /// `reviews --json`, boxed for being the next largest.
    Reviews(Result<Box<Reviews>, Error>),
    /// `mentions --json`.
    Mentions(Result<Mentions, Error>),
    /// The audit chain as checked here, pinned to the last chain that checked out, every
    /// `Settings::audit_every` rounds.
    Audit(Result<Chain, Error>),
    /// The events after the last reading's cursor, or on the first reading the newest ones
    /// reaching back `Settings::history`.
    Events(Result<Events, Error>),
    /// `logs --json`.
    Logs(Result<Logs, Error>),
    /// The state of the audit pin kept on this machine, sent when it could not be read at the
    /// start and after each attempt to keep one.
    Pin(Pinning),
}

/// The state of the audit pin kept on this machine.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Pinning {
    /// The pin was there and could not be read, for the reason given, so the checks of this
    /// launch start from no pin and trust their first reading of the log.
    Unread(String),
    /// The latest pin could not be kept, for the reason given. It is tried again at each check.
    Unkept(String),
    /// The latest pin was kept.
    Kept,
}

/// The audit pin a poller carries from one check to the next.
#[derive(Default)]
struct Carried {
    /// The last chain that checked out.
    chain: Option<Chain>,
    /// Whether `chain` has yet to be kept, after an attempt that failed.
    unkept: bool,
}

/// A thread that reads from a [`Source`] until stopped or until no one receives its updates.
#[derive(Debug)]
pub struct Poller {
    stop: Sender<()>,
    thread: JoinHandle<()>,
}

impl Poller {
    /// Starts a thread that reads from `source` at once and then every `settings.every`, sending
    /// each reading to `updates`.
    ///
    /// The events cursor and the audit pin carry from one round to the next: each events reading
    /// asks for the events after the previous page, and each audit check must find the records
    /// the previous check found. A failed check keeps the old pin, so a break stays reported
    /// until the log is whole again, and so does a check that finds the last line torn. With `settings.pins` the first check starts from the pin
    /// kept there, and each pin that checks out is kept there. Dropping the poller stops it after
    /// the round under way.
    pub fn spawn<S>(source: S, settings: Settings, updates: Sender<Update>) -> Self
    where
        S: Source + Send + 'static,
    {
        let (stop, stopped) = mpsc::channel();
        let thread = thread::spawn(move || {
            let mut cursor = None;
            let mut pin = Carried::default();
            let read = settings.pins.as_ref().map(Pins::load).transpose();
            match read {
                Ok(chain) => pin.chain = chain.flatten(),
                Err(error) => {
                    let unread = Update::Pin(Pinning::Unread(error.to_string()));
                    if updates.send(unread).is_err() {
                        return;
                    }
                }
            }
            for count in 0_u64.. {
                let audit = count % u64::from(settings.audit_every.max(1)) == 0;
                if !round(
                    &source,
                    &settings,
                    &mut cursor,
                    audit.then_some(&mut pin),
                    &updates,
                ) {
                    return;
                }
                match stopped.recv_timeout(settings.every) {
                    Err(RecvTimeoutError::Timeout) => {}
                    Ok(()) | Err(RecvTimeoutError::Disconnected) => return,
                }
            }
        });
        Self { stop, thread }
    }

    /// Stops the thread and waits for the round under way to end.
    pub fn stop(self) {
        drop(self.stop);
        let _ = self.thread.join();
    }
}

/// Takes each reading and sends it as soon as it is taken, carrying the events cursor and, when
/// the audit is checked this round, its pin forward; returns whether every update was received.
fn round<S: Source>(
    source: &S,
    settings: &Settings,
    cursor: &mut Option<Cursor>,
    pin: Option<&mut Carried>,
    updates: &Sender<Update>,
) -> bool {
    let send = |update| updates.send(update).is_ok();
    send(Update::Status(source.status().map(Box::new)))
        && send(Update::Fixes(source.fixes(settings.fix_rounds)))
        && send(Update::Reviews(
            source.reviews(settings.reviews_limit).map(Box::new),
        ))
        && send(Update::Mentions(source.mentions(settings.mentions_limit)))
        && send(Update::Logs(source.logs(settings.log_tail)))
        && send(Update::Events(
            match *cursor {
                Some(since) => source.events(Some(since), settings.events_limit),
                None => first_events(source, settings),
            }
            .inspect(|page| {
                *cursor = Some(page.next);
            }),
        ))
        && pin.is_none_or(|pin| {
            let checked = source.verify_audit(pin.chain.as_ref());
            let mut kept = None;
            // A log read in the middle of a write has no hash for its last line, so the pin stays.
            if let Ok(chain) = &checked
                && !chain.open
            {
                let moved = pin
                    .chain
                    .as_ref()
                    .is_none_or(|old| (old.records, &old.head) != (chain.records, &chain.head));
                if let Some(pins) = settings.pins.as_ref().filter(|_| moved || pin.unkept) {
                    // A pin not kept leaves the next launch to trust its first reading, so the
                    // failure is sent on and the pin is tried again at the next check.
                    let saved = pins.save(chain);
                    pin.unkept = saved.is_err();
                    kept = Some(saved.map_or_else(
                        |error| Pinning::Unkept(error.to_string()),
                        |()| Pinning::Kept,
                    ));
                }
                pin.chain = Some(chain.clone());
            }
            send(Update::Audit(checked)) && kept.is_none_or(|kept| send(Update::Pin(kept)))
        })
}

/// Returns the newest page of events with the pages before it put in front, reaching back until
/// the oldest event held is `settings.history` older than the newest, the first event of the
/// feed is held, `settings.history_most` events are held or a page fails or comes back lost.
///
/// `events` pages only forward, so each earlier page is asked for from a cursor `limit` events
/// before the oldest held.
fn first_events<S: Source>(source: &S, settings: &Settings) -> Result<Events, Error> {
    let limit = settings.events_limit;
    let mut page = source.events(None, limit)?;
    let newest = page.events.last().and_then(|event| event.at.seconds());
    while let (Some(newest), Some(oldest)) = (newest, page.events.first()) {
        let reached = oldest
            .at
            .seconds()
            .is_none_or(|at| newest - at >= settings.history.as_secs_f64());
        if reached || oldest.seq.0 <= 1 || page.events.len() >= settings.history_most {
            break;
        }
        let first = oldest.seq;
        let since = Cursor(first.0.saturating_sub(1 + u64::from(limit)));
        let Ok(earlier) = source.events(Some(since), limit) else {
            break;
        };
        let before: Vec<_> = earlier
            .events
            .into_iter()
            .filter(|event| event.seq < first)
            .collect();
        if before.is_empty() {
            break;
        }
        page.events.splice(..0, before);
        if earlier.lost {
            break;
        }
    }
    Ok(page)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A feed of `count` events, one a minute, paged as `events` pages it.
    struct Minutes(u64);

    impl Source for Minutes {
        fn run(&self, args: &[String]) -> Result<String, Error> {
            let value = |flag: &str| {
                let at = args.iter().position(|arg| arg == flag)?;
                args[at + 1].parse::<u64>().ok()
            };
            let limit = value("--limit").unwrap_or(100);
            let seqs: Vec<u64> = match value("--since") {
                Some(since) => (since + 1..=self.0)
                    .take(usize::try_from(limit).unwrap())
                    .collect(),
                None => (self.0.saturating_sub(limit) + 1..=self.0).collect(),
            };
            let events: Vec<_> = seqs
                .iter()
                .map(|seq| {
                    let at = format!("2026-11-24T{:02}:{:02}:00Z", seq / 60, seq % 60);
                    serde_json::json!({"seq": seq, "at": at, "kind": "tick-started"})
                })
                .collect();
            let next = seqs.last().copied().unwrap_or(0);
            Ok(
                serde_json::json!({"schema_version": 1, "events": events, "next": next})
                    .to_string(),
            )
        }
    }

    #[test]
    fn the_first_reading_reaches_back_the_hours_asked_for() {
        let page = first_events(&Minutes(500), &Settings::default()).unwrap();
        let seqs: Vec<u64> = page.events.iter().map(|event| event.seq.0).collect();
        assert_eq!(seqs, (101..=500).collect::<Vec<_>>());
        assert_eq!(page.next, Cursor(500));
    }

    #[test]
    fn the_first_reading_stops_at_the_feed_start_or_the_most_events() {
        let all = first_events(&Minutes(150), &Settings::default()).unwrap();
        assert_eq!(all.events.len(), 150);
        let capped = Settings {
            history_most: 150,
            ..Settings::default()
        };
        assert_eq!(
            first_events(&Minutes(500), &capped).unwrap().events.len(),
            200
        );
    }
}

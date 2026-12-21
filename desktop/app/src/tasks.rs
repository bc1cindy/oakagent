//! The work that runs off the interface thread: one reading on a thread of its own, the poller's
//! readings and a tick each second, each handed back as a [`Message`].

use std::sync::mpsc;
use std::thread;
use std::time::Duration;

use iced::Task;
use iced::futures::channel::mpsc::Sender;
use iced::futures::channel::oneshot;
use iced::futures::{SinkExt as _, Stream, executor};
use oakdash_core::poll::{Poller, Settings};
use oakdash_core::{Error, Pins, PrNumber};

use crate::Message;
use crate::args::Place;
use crate::model::{self, Found};

/// The pause between the poller's rounds of readings, which the header measures staleness by.
pub const READ_EVERY: Duration = Duration::from_secs(5);

/// How far back the first events reading reaches: the day the Now page's posts cover, past the
/// start of a long tick.
const HISTORY: Duration = Duration::from_hours(24);
/// The events the first reading holds at most, as many as the dashboard keeps.
const HISTORY_MOST: usize = model::KEPT_EVENTS;

/// Returns the task that takes one reading for the page of `repo` and `number`, handing it back
/// as `found`.
pub fn for_page<T: Send + 'static>(
    repo: &str,
    number: PrNumber,
    read: impl FnOnce() -> Result<T, Error> + Send + 'static,
    found: fn(Result<T, Error>) -> Found,
) -> Task<Message> {
    let repo = repo.to_owned();
    blocking(read, move |read| Message::Opened(repo, number, found(read)))
}

/// Returns a task that runs `read` on a thread of its own, since running oakagent blocks, and
/// hands its result to `done`.
pub fn blocking<T: Send + 'static>(
    read: impl FnOnce() -> Result<T, Error> + Send + 'static,
    done: impl FnOnce(Result<T, Error>) -> Message + Send + 'static,
) -> Task<Message> {
    Task::future(async move {
        let (sender, receiver) = oneshot::channel();
        thread::spawn(move || {
            let _ = sender.send(read());
        });
        let found = receiver
            .await
            .unwrap_or_else(|_| Err(Error::Unreachable("the reading was lost".into())));
        done(found)
    })
}

/// Returns the poller's readings of `place` as messages.
///
/// The poller blocks between readings, so a thread of its own forwards them. Dropping the
/// stream makes the next forward fail, which drops the poller and ends its thread.
pub fn readings(place: &Place) -> impl Stream<Item = Message> + use<> {
    let place = place.clone();
    iced::stream::channel(16, async move |output: Sender<Message>| {
        thread::spawn(move || forward(place, output));
    })
}

/// Returns a message each second, from a thread of its own, since the executor has no timer.
pub fn seconds() -> impl Stream<Item = Message> {
    iced::stream::channel(1, async move |mut output: Sender<Message>| {
        thread::spawn(move || {
            while executor::block_on(output.send(Message::Second)).is_ok() {
                thread::sleep(Duration::from_secs(1));
            }
        });
    })
}

fn forward(place: Place, mut output: Sender<Message>) {
    let (sender, updates) = mpsc::channel();
    let folder = Pins::folder(std::env::var_os("XDG_STATE_HOME"), std::env::var_os("HOME"));
    let settings = Settings {
        every: READ_EVERY,
        history: HISTORY,
        history_most: HISTORY_MOST,
        pins: folder.map(|folder| place.pins(&folder)),
        ..Settings::default()
    };
    let _poller = Poller::spawn(place, settings, sender);
    for update in updates {
        if executor::block_on(output.send(Message::Read(update))).is_err() {
            return;
        }
    }
}

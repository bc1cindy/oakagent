//! The Now page: the queue, the fix requests, the mentions, the ACKs that wait on the author and
//! the latest posts, one line each and only the sections that hold something.

use iced::Element;
use iced::widget::Column;
use oakdash_core::mentions::Mention;
use oakdash_core::reviews::Queued;
use oakdash_core::{PrNumber, Timestamp};

use crate::ack_waits::{Party, Wait, waits};
use crate::active::{active, jobs};
use crate::format::{now, pull_url, span};
use crate::list::ListKind;
use crate::model::Dashboard;
use crate::posted::{Post, posts};
use crate::requests::{Progress, Request, requests};
use crate::reviewed::{outcome, recent};
use crate::rows::{Line, line, place, section};
use crate::services::{SERVICES, lately, phase_line, sandbox};
use crate::style::{self, Tone};
use crate::view::Sends;
use crate::widgets::empty;
use crate::{clock, fit, queue, tick};

/// How many lines each section shows before its `+N`.
const SHOWN: Shown = Shown {
    running: 8,
    queue: 3,
    requests: 4,
    mentions: 3,
    waiting: 3,
    posted: 6,
    reviewed: 4,
};

/// The lines each section shows.
struct Shown {
    running: usize,
    queue: usize,
    requests: usize,
    mentions: usize,
    waiting: usize,
    posted: usize,
    reviewed: usize,
}

/// The most characters of a mention's words or a wait's reasons a line keeps.
const WORDS: usize = 56;

/// Returns the Now page.
pub fn page<'a, M: Clone + 'a>(dashboard: &'a Dashboard, sends: Sends<M>) -> Element<'a, M> {
    let sections: Vec<Element<'a, M>> = [
        tick::line(dashboard),
        running(dashboard, sends),
        last_hour(dashboard),
        queued(dashboard, sends),
        fix_requests(dashboard, sends),
        mentioned(dashboard, sends),
        waiting(dashboard, sends, ListKind::OnOperator, "ON YOU"),
        on_author(dashboard, sends),
        reviewed(dashboard, sends),
        posted(dashboard, sends),
    ]
    .into_iter()
    .flatten()
    .collect();
    if sections.is_empty() && dashboard.reviews.latest().is_some() {
        return empty("nothing to do");
    }
    Column::with_children(sections)
        .spacing(style::SPACING * 2.0)
        .into()
}

/// Returns the message that opens the page of `repo` and `number`, when both are known.
fn opens<M>(sends: Sends<M>, repo: Option<&str>, number: Option<PrNumber>) -> Option<M> {
    Some((sends.open)(repo?.to_owned(), number?))
}

/// Returns `lines` with at most `most` drawn, and the `+N` that sends `more` for the rest.
fn capped<'a, M: Clone + 'a>(
    lines: Vec<Line<M>>,
    most: usize,
    more: M,
) -> (Vec<Element<'a, M>>, Option<(usize, M)>) {
    let left = lines.len().saturating_sub(most);
    let shown = lines.into_iter().take(most).map(|l| line(l)).collect();
    (shown, (left > 0).then_some((left, more)))
}

/// Returns each service's work in the last hour: its stage attempts and where they worked, and on
/// one faint line the services that did nothing.
fn last_hour<'a, M: Clone + 'a>(dashboard: &'a Dashboard) -> Option<Element<'a, M>> {
    let did = lately(dashboard.feed.events(), now());
    if did.is_empty() {
        return None;
    }
    let mut shown: Vec<Element<'a, M>> = SERVICES
        .iter()
        .filter_map(|name| Some((name, did.get(name)?)))
        .map(|(name, did)| {
            let places: Vec<&str> = did.places.iter().map(String::as_str).collect();
            line(Line {
                aside: fit::clipped(&places.join(", "), WORDS),
                ..Line::new(*name, format!("{} stages", did.attempts))
            })
        })
        .collect();
    let idle: Vec<&str> = SERVICES
        .into_iter()
        .filter(|name| !did.contains_key(name))
        .collect();
    if !idle.is_empty() {
        shown.push(line(Line {
            dim: true,
            ..Line::new("nothing", idle.join(", "))
        }));
    }
    let (medians, sessions) = sandbox(dashboard.feed.events(), now());
    if sessions > 0 {
        shown.push(line(Line {
            aside: format!("median of {sessions}"),
            ..Line::new("sandbox", phase_line(&medians))
        }));
    }
    Some(section("LAST HOUR", None, None, shown, None))
}

/// Returns the pull requests that need a review, the listing's age once it is stale.
fn queued<'a, M: Clone + 'a>(dashboard: &'a Dashboard, sends: Sends<M>) -> Option<Element<'a, M>> {
    let reviews = dashboard.reviews.latest()?;
    let found = queue::needing(&reviews.queue);
    if found.is_empty() {
        return None;
    }
    let total = found.len();
    let lines = queue_lines(&found, sends);
    let (shown, more) = capped(lines, SHOWN.queue, (sends.see_all)(ListKind::Queue));
    let age = queue::listed_ago(reviews.open.as_ref(), now());
    Some(section("QUEUE", Some(total), age, shown, more))
}

/// Returns the jobs in flight, the oldest first: the service that runs each, its place, its newest stage with
/// how many more attempts run beside it, and how long it has run.
fn running<'a, M: Clone + 'a>(dashboard: &'a Dashboard, sends: Sends<M>) -> Option<Element<'a, M>> {
    let at = now();
    let found = jobs(&active(dashboard.feed.events(), at));
    if found.is_empty() {
        return None;
    }
    let total = found.len();
    let shown = found
        .iter()
        .take(SHOWN.running)
        .map(|run| {
            let ran = run
                .began
                .seconds()
                .map_or_else(String::new, |began| span(at - began));
            let more = if run.attempts > 1 {
                format!(" +{}", run.attempts - 1)
            } else {
                String::new()
            };
            line(Line {
                tone: Some(Tone::Busy),
                aside: format!("{}{more} {ran}", run.stage),
                open: opens(sends, run.repo, run.number),
                ..Line::new(place(run.repo, run.number), run.kind.to_owned())
            })
        })
        .collect();
    Some(section("RUNNING", Some(total), None, shown, None))
}

/// Returns `found` as lines, each opening its pull request's page.
pub fn queue_lines<M>(found: &[&Queued], sends: Sends<M>) -> Vec<Line<M>> {
    let offset = clock::offset();
    found
        .iter()
        .map(|queued| {
            let open = opens(sends, queued.repo.as_deref(), queued.number);
            queue::line(queued, offset, open)
        })
        .collect()
}

/// Returns the fix requests, newest first.
fn fix_requests<'a, M: Clone + 'a>(
    dashboard: &'a Dashboard,
    sends: Sends<M>,
) -> Option<Element<'a, M>> {
    let found = requests(dashboard.mentions.latest(), dashboard.fixes.latest());
    if found.is_empty() {
        return None;
    }
    let lines = found
        .iter()
        .map(|request| request_line(request, sends))
        .collect();
    let (shown, more) = capped(
        lines,
        SHOWN.requests,
        (sends.see_all)(ListKind::FixRequests),
    );
    Some(section("FIX REQUESTS", None, None, shown, more))
}

/// Returns a fix request as a line: its place, its progress, linking where it leads, and who
/// asked when.
pub fn request_line<M>(request: &Request<'_>, sends: Sends<M>) -> Line<M> {
    let aside = [request.author.map(str::to_owned), request.at.map(local)]
        .into_iter()
        .flatten()
        .collect::<Vec<_>>()
        .join(" ");
    Line {
        tone: Some(request.progress.tone()),
        aside,
        open: opens(sends, request.repo, request.number),
        link: request
            .progress
            .link()
            .map(|url| (sends.browse)(url.to_owned())),
        dim: request.progress == Progress::Untrusted,
        ..Line::new(
            place(request.repo, request.number),
            request.progress.label(),
        )
    }
}

/// Returns `at` as `HH:MM` in local time.
fn local(at: &Timestamp) -> String {
    clock::hour_minute(at, clock::offset())
}

/// Returns the unread mentions that ask for no fix, newest first.
pub fn unread(dashboard: &Dashboard) -> Vec<&Mention> {
    dashboard.mentions.latest().map_or_else(Vec::new, |found| {
        found
            .mentions
            .iter()
            .filter(|mention| mention.fix.is_none() && !mention.read)
            .collect()
    })
}

/// Returns the latest unread mentions, or a quiet note when they cannot be read.
fn mentioned<'a, M: Clone + 'a>(
    dashboard: &'a Dashboard,
    sends: Sends<M>,
) -> Option<Element<'a, M>> {
    if dashboard.mentions.latest().is_none() && dashboard.mentions.error().is_some() {
        let note = Some("unavailable".to_owned());
        return Some(section("MENTIONS", None, note, Vec::new(), None));
    }
    let found = unread(dashboard);
    if found.is_empty() {
        return None;
    }
    let lines = found
        .iter()
        .map(|mention| mention_line(mention, sends))
        .collect();
    let (shown, more) = capped(lines, SHOWN.mentions, (sends.see_all)(ListKind::Mentions));
    Some(section("MENTIONS", None, None, shown, more))
}

/// Returns a mention as a line: its place, its author and its first words, opening it on GitHub.
pub fn mention_line<M>(mention: &Mention, sends: Sends<M>) -> Line<M> {
    Line {
        aside: fit::clipped(mention.said.as_deref().unwrap_or(""), WORDS),
        open: mention.url.clone().map(sends.browse),
        ..Line::new(
            place(mention.repo.as_deref(), mention.number),
            mention.author.clone().unwrap_or_default(),
        )
    }
}

/// Returns the ACKs that wait first on `party`, in the order the tick gave them.
pub fn on(dashboard: &Dashboard, party: Party) -> Vec<Wait<'_>> {
    dashboard.reviews.latest().map_or_else(Vec::new, |reviews| {
        waits(reviews)
            .into_iter()
            .filter(|wait| wait.party == party)
            .collect()
    })
}

/// Returns the ACKs that wait first on the author, each linking its pull request on GitHub.
fn on_author<'a, M: Clone + 'a>(
    dashboard: &'a Dashboard,
    sends: Sends<M>,
) -> Option<Element<'a, M>> {
    waiting(dashboard, sends, ListKind::OnAuthor, "ON THE AUTHOR")
}

/// Returns the section of the ACKs `kind` lists, with their count.
fn waiting<'a, M: Clone + 'a>(
    dashboard: &'a Dashboard,
    sends: Sends<M>,
    kind: ListKind,
    title: &'static str,
) -> Option<Element<'a, M>> {
    let found = on(dashboard, kind.party()?);
    if found.is_empty() {
        return None;
    }
    let total = found.len();
    let lines = found.iter().map(|wait| wait_line(wait, sends)).collect();
    let (shown, more) = capped(lines, SHOWN.waiting, (sends.see_all)(kind));
    Some(section(title, Some(total), None, shown, more))
}

/// Returns a held ACK as a line: its place, the short name of its first reason, and every reason
/// it waits on, those of other parties included. The author's line links its pull request on GitHub.
pub fn wait_line<M>(wait: &Wait<'_>, sends: Sends<M>) -> Line<M> {
    let first = wait.why.first().copied().unwrap_or("");
    let link = match (wait.party, wait.repo, wait.number) {
        (Party::Author, Some(repo), Some(number)) => Some((sends.browse)(pull_url(repo, number))),
        _ => None,
    };
    Line {
        tone: Some(Tone::Busy),
        aside: fit::clipped(&wait.reasons().collect::<Vec<_>>().join("; "), WORDS * 2),
        open: opens(sends, wait.repo, wait.number),
        link,
        ..Line::new(place(wait.repo, wait.number), short(first))
    }
}

/// Returns the few words a line gives a reason.
fn short(reason: &str) -> String {
    let said = match reason {
        "the pull request changes an entry point a reviewer must read" => "entry point changed",
        "a comment or the description dismissed a finding" => "finding dismissed",
        "a dropped finding is not judged yet" => "finding not judged yet",
        "the pull request adds possible hidden code" => "possible hidden code",
        "an entry point the pull request changes does what the bot runs only when watched" => {
            "entry point needs watching"
        }
        "an entry point the pull request changes has an effect out of policy" => {
            "entry point out of policy"
        }
        "a dependency moved to a source the rule does not accept" => "dependency source refused",
        "the pull request changes where a dependency comes from" => "dependency source changed",
        "the bot opened this pull request" => "opened by the bot",
        "a verification was inconclusive" => "verification inconclusive",
        "the check of the branch's history failed" => "history check failed",
        "a confirmed defect could not be worded" => "defect not worded",
        "a finding could not be placed on its line" => "finding not placed",
        "a reviewer requested changes without saying which" => "changes requested",
        "the review posted findings on this head: it waits for a push" => "findings posted",
        "earlier comments already say this head's findings: it waits for a push" => {
            "findings already said"
        }
        "the review of this head kept failing: it waits for a push" => "review kept failing",
        "this head is not reviewed yet under the current recipe" => "not reviewed yet",
        other if other.contains("changed identity") => "identity changed",
        other => return fit::clipped(other, 28),
    };
    said.to_owned()
}

/// Returns the reviews that ended in the last day, the latest first, each with how it ended.
fn reviewed<'a, M: Clone + 'a>(
    dashboard: &'a Dashboard,
    sends: Sends<M>,
) -> Option<Element<'a, M>> {
    let found = recent(&dashboard.reviews.latest()?.reviews, now());
    if found.is_empty() {
        return None;
    }
    let total = found.len();
    let shown = found
        .iter()
        .take(SHOWN.reviewed)
        .map(|review| {
            let (what, tone) = outcome(review, short);
            let line_of = Line {
                tone: Some(tone),
                aside: review.reviewed_at.as_ref().map(local).unwrap_or_default(),
                open: opens(sends, review.repo.as_deref(), review.number),
                ..Line::new(place(review.repo.as_deref(), review.number), what)
            };
            line(line_of)
        })
        .collect();
    Some(section("REVIEWED", Some(total), None, shown, None))
}

/// Returns the writes to GitHub of the last day, the newest first, failures in red.
fn posted<'a, M: Clone + 'a>(dashboard: &'a Dashboard, sends: Sends<M>) -> Option<Element<'a, M>> {
    let found = posts(dashboard.feed.events(), now());
    if found.is_empty() {
        return None;
    }
    let total = found.len();
    let shown = found
        .iter()
        .take(SHOWN.posted)
        .map(|post| line(post_line(post, sends)))
        .collect();
    Some(section("POSTED", Some(total), None, shown, None))
}

/// Returns a write as a line: its place, its kind, and when.
fn post_line<M>(post: &Post<'_>, sends: Sends<M>) -> Line<M> {
    let (what, tone) = if post.failed {
        (format!("{} failed", post.what), Tone::Bad)
    } else {
        (post.what.to_owned(), Tone::Good)
    };
    Line {
        tone: Some(tone),
        aside: local(post.at),
        open: opens(sends, Some(post.repo), post.number),
        ..Line::new(place(Some(post.repo), post.number), what)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_reason_gets_a_short_name_or_is_cut() {
        assert_eq!(
            short("the pull request changes an entry point a reviewer must read"),
            "entry point changed"
        );
        assert_eq!(
            short("the pull request's commits changed identity since the last review"),
            "identity changed"
        );
        assert!(short(&"x".repeat(60)).chars().count() <= 28);
    }
}

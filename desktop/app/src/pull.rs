//! The page of one pull request: its link, its ACK or the reasons the ACK waits on, the change of
//! identity to accept, the findings posted with how each was taken, and its fix runs.

use iced::widget::{Column, button, column, row, text};
use iced::{Alignment, Color, Element};
use oakdash_core::comments::{Comment, Outcome};
use oakdash_core::pull::Posted;
use oakdash_core::reviews::Ack;
use oakdash_core::{Comments, Reviews};

use crate::ack_waits::{Wait, waits};
use crate::fit;
use crate::flow;
use crate::format::{pull_name, pull_url, short};
use crate::model::{Dashboard, IdentityAccept, Opened, Reading};
use crate::requests::of_run;
use crate::rows::{Line, line, section};
use crate::style::{self, Role, Tone};
use crate::trails::{self, Trails};
use crate::view::{Sends, Tab};
use crate::widgets::{bad, badge, empty, keyed};

/// The most characters of a reply a finding shows.
const REPLY: usize = 120;

/// Returns the page of the pull request opened, or a note until one is.
pub fn page<'a, M: Clone + 'a>(dashboard: &'a Dashboard, sends: Sends<M>) -> Element<'a, M> {
    let Some(opened) = &dashboard.pull else {
        return empty("none open");
    };
    let name = pull_name(&opened.repo, opened.number);
    let url = pull_url(&opened.repo, opened.number);
    let back = button(text("← back").size(13))
        .padding([3, 10])
        .style(style::tab(false))
        .on_press((sends.show)(Tab::Now));
    let title = button(text(format!("{name} ↗")).size(20).font(style::BOLD))
        .padding(0)
        .style(style::link)
        .on_press((sends.browse)(url));
    let mut page = Column::new().spacing(style::SPACING * 2.0).push(
        row![back, title]
            .spacing(style::SPACING)
            .align_y(Alignment::Center),
    );
    if let Some(error) = opened.found.error() {
        page = page.push(bad(error.to_string()));
    }
    page = page.push(ack(dashboard, opened));
    if let Some(changed) = identity(dashboard, opened, sends) {
        page = page.push(changed);
    }
    if let Some(shown) = newest_run(&opened.flow) {
        page = page.push(section("NEWEST RUN", None, None, shown, None));
    }
    let Some(found) = opened.found.latest() else {
        return page.push(empty("reading…")).into();
    };
    let posted = found
        .review
        .as_ref()
        .map_or(&[][..], |review| review.posted.as_slice());
    if !posted.is_empty() {
        let comments = opened.comments.latest();
        let shown = posted
            .iter()
            .map(|finding| finding_block(finding, comments.and_then(|c| carrying(c, finding))))
            .collect();
        page = page.push(section("FINDINGS", Some(posted.len()), None, shown, None));
    }
    if !found.fixes.is_empty() {
        let shown = found
            .fixes
            .iter()
            .map(|run| {
                let progress = of_run(run);
                let what = Line {
                    tone: Some(progress.tone()),
                    aside: format!("{} rounds", run.rounds),
                    link: progress.link().map(|url| (sends.browse)(url.to_owned())),
                    ..Line::new(fit::clipped(run.run.as_str(), 8), progress.label())
                };
                line(what)
            })
            .collect();
        page = page.push(section("FIXES", None, None, shown, None));
    }
    page.into()
}

/// Returns the newest run's section: its graph, a note while it is read or when it
/// followed no finding, and why its reading failed; `None` for a pull request with no run.
fn newest_run<'a, M: Clone + 'a>(flow: &'a Reading<Option<Trails>>) -> Option<Vec<Element<'a, M>>> {
    let note = |said: &str| {
        line(Line {
            dim: true,
            ..Line::new("flow", said.to_owned())
        })
    };
    let mut shown = Vec::new();
    if let Some(error) = flow.error() {
        shown.push(bad(error.to_string()));
    }
    match flow.latest() {
        None if shown.is_empty() => shown.push(note("reading…")),
        Some(None) if shown.is_empty() => return None,
        Some(Some(found)) if found.is_empty() => {
            shown.push(note("no finding followed through this run"));
        }
        Some(Some(found)) => shown.push(trails::view(found)),
        // A failed reading with nothing earlier to show keeps only its error.
        None | Some(None) => {}
    }
    Some(shown)
}

/// Where the ACK of the pull request opened stands.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Standing<'a> {
    /// The head waits for its ACK, whatever ACK an earlier head has.
    Waits(Wait<'a>),
    /// The last ACK went out and nothing waits for another.
    Acked(&'a Ack),
    /// No ACK, and no reason recorded for it.
    Missing,
    /// No ACK was read, nor the reviews that would say what it waits on.
    Unread,
}

/// Returns where `opened`'s ACK stands. A wait on the very head that was acknowledged is a reading
/// from before that ACK, so it no longer counts.
pub fn standing<'a>(reviews: Option<&'a Reviews>, opened: &'a Opened) -> Standing<'a> {
    let acked = opened
        .found
        .latest()
        .and_then(|found| found.ack.as_ref())
        .filter(|ack| ack.posted);
    let wait = reviews.map(waits).into_iter().flatten().find(|wait| {
        wait.repo == Some(opened.repo.as_str())
            && wait.number == Some(opened.number)
            && acked.is_none_or(|ack| ack.head.as_deref() != wait.head)
    });
    match (wait, acked, reviews) {
        (Some(wait), _, _) => Standing::Waits(wait),
        (None, Some(ack), _) => Standing::Acked(ack),
        (None, None, Some(_)) => Standing::Missing,
        (None, None, None) => Standing::Unread,
    }
}

/// Returns the ACK's line: posted at its head, or the reasons it waits on.
fn ack<'a, M: 'a>(dashboard: &'a Dashboard, opened: &'a Opened) -> Element<'a, M> {
    let reviews = dashboard.reviews.latest().map(Box::as_ref);
    let (said, tone) = match standing(reviews, opened) {
        Standing::Waits(wait) => {
            let reasons: Vec<_> = wait.reasons().collect();
            let why = if reasons.is_empty() {
                "no ACK".to_owned()
            } else {
                format!("waits: {}", reasons.join("; "))
            };
            (why, Tone::Busy)
        }
        Standing::Acked(ack) => {
            let kind = ack.kind.as_deref().unwrap_or("ACK");
            (format!("{kind} {}", short(ack.head.as_deref())), Tone::Ack)
        }
        Standing::Missing => ("no ACK".to_owned(), Tone::Quiet),
        Standing::Unread => (
            "ACK unknown: the reviews were not read".to_owned(),
            Tone::Quiet,
        ),
    };
    text(said).size(13).color(style::color(tone)).into()
}

/// What accepting a change of identity does, said before the first press.
const ACCEPTING: &str = "The code of this head was not run. Accepting these commits has the head \
                         reviewed again at the next tick, and its code may run then.";

/// Returns how the commits of the head reviewed changed identity, what accepting them does and
/// the button that accepts them; `None` when there is nothing to accept.
fn identity<'a, M: Clone + 'a>(
    dashboard: &'a Dashboard,
    opened: &'a Opened,
    sends: Sends<M>,
) -> Option<Element<'a, M>> {
    let Change { head, lines, offer } = change(opened, dashboard.accepting.as_ref())?;
    let accept = (sends.accept_identity)(opened.repo.clone(), opened.number, Some(head.into()));
    let confirming = dashboard
        .confirming
        .as_ref()
        .is_some_and(|asked| asked.of(&opened.repo, opened.number, Some(head)));
    let label = if confirming {
        format!("Confirm: accept the commits at {}", short(Some(head)))
    } else {
        "Accept new identity".to_owned()
    };
    let pressed = button(text(label).size(12))
        .padding([3, 10])
        .style(style::tab(true))
        .on_press(accept);
    let answer = match offer {
        Offer::Accept => row![pressed],
        Offer::Accepting => row![badge("accepting…", Tone::Quiet)],
        Offer::Accepted => row![badge("accepted", Tone::Good)],
        Offer::Failed(error) => row![badge(error, Tone::Bad), pressed],
    }
    .spacing(10)
    .align_y(Alignment::Center);
    let mut shown: Vec<Element<'a, M>> = lines
        .iter()
        .map(|line| text(line).size(12).font(style::MONO).into())
        .collect();
    shown.push(
        text(ACCEPTING)
            .size(12)
            .color(style::role(Role::Dim))
            .into(),
    );
    shown.push(answer.wrap().into());
    Some(section("IDENTITY CHANGED", None, None, shown, None))
}

/// What a change of identity offers.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Offer {
    /// The button that accepts the change.
    Accept,
    /// The acceptance is out.
    Accepting,
    /// The change was accepted, so the next tick reviews the head again.
    Accepted,
    /// Why the acceptance failed; the button stays.
    Failed(String),
}

/// A change of identity that keeps a head's code from running.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Change<'a> {
    /// The head whose commits changed identity.
    pub head: &'a str,
    /// Each change, as oakagent says it.
    pub lines: &'a [String],
    /// What the page offers for it.
    pub offer: Offer,
}

/// Returns the change of identity of the head `opened` was last reviewed at, `accepting` being
/// the last acceptance asked for; `None` when that review names none. The changes and the head
/// come from one reading, so the button accepts only what is shown, and an acceptance of another
/// head offers the button again.
pub fn change<'a>(opened: &'a Opened, accepting: Option<&IdentityAccept>) -> Option<Change<'a>> {
    let review = opened.found.latest()?.review.as_ref()?;
    let head = review.head.as_deref()?;
    if review.identity.is_empty() {
        return None;
    }
    let asked =
        accepting.filter(|asked| (&asked.repo, asked.number) == (&opened.repo, opened.number));
    let offer = match asked.map(|asked| &asked.result) {
        Some(Reading::Waiting) => Offer::Accepting,
        Some(Reading::Read(found)) if found.head.as_deref() == Some(head) => Offer::Accepted,
        Some(Reading::Failed { error, .. }) => Offer::Failed(error.to_string()),
        None | Some(Reading::Read(_)) => Offer::Accept,
    };
    Some(Change {
        head,
        lines: &review.identity,
        offer,
    })
}

/// Returns a posted finding: its title, where it sits, how its comment was taken and the last
/// reply.
fn finding_block<'a, M: 'a>(finding: &Posted, comment: Option<&Comment>) -> Element<'a, M> {
    let place = match (&finding.path, finding.line) {
        (Some(path), Some(at)) => format!("{path}:{at}"),
        (Some(path), None) => path.clone(),
        _ => String::new(),
    };
    let mut block = column![
        row![
            text(finding.title.clone().unwrap_or_default())
                .size(13)
                .font(style::BOLD),
            text(place)
                .size(12)
                .font(style::MONO)
                .color(style::role(Role::Faint)),
        ]
        .spacing(10)
        .align_y(Alignment::Center)
        .wrap()
    ]
    .spacing(4)
    .padding([6, 10]);
    if let Some(comment) = comment {
        let name = comment.outcome.map_or(flow::UNREAD, Outcome::name);
        let replies = comment.replies.unwrap_or(0);
        let thread = if comment.resolved == Some(true) {
            "resolved"
        } else {
            "open"
        };
        block = block.push(
            row![
                keyed(name, outcome_color(comment.outcome)),
                text(format!("{thread} · {replies} replies"))
                    .size(12)
                    .color(style::role(Role::Dim)),
            ]
            .spacing(8)
            .align_y(Alignment::Center),
        );
        if let Some(reply) = &comment.last_reply {
            let said = format!(
                "{}: {}",
                reply.user.as_deref().unwrap_or("someone"),
                reply.body.as_deref().unwrap_or("")
            );
            block = block.push(
                text(fit::clipped(&said, REPLY))
                    .size(12)
                    .color(style::role(Role::Faint)),
            );
        }
    }
    block.into()
}

/// Returns the color of `outcome`, the one the drawings give it, so the comment under the flow
/// wears the color of its part of the flow; no outcome is unread.
fn outcome_color(outcome: Option<Outcome>) -> Color {
    flow::tone(outcome.map_or(flow::UNREAD, Outcome::name))
}

/// Returns the comment that carries `posted`: the one naming its finding, or else the one on its
/// line.
fn carrying<'c>(comments: &'c Comments, posted: &Posted) -> Option<&'c Comment> {
    let named = posted.id.as_ref().and_then(|id| {
        comments
            .comments
            .iter()
            .find(|c| c.finding.as_ref() == Some(id))
    });
    named.or_else(|| {
        comments
            .comments
            .iter()
            .find(|c| posted.path.is_some() && c.path == posted.path && c.line == posted.line)
    })
}

#[cfg(test)]
mod tests {
    use std::collections::BTreeSet;

    use oakdash_core::{PrNumber, parse};

    use super::*;

    #[test]
    fn each_outcome_wears_the_color_the_drawings_give_it() {
        let colors: BTreeSet<[u8; 4]> = Outcome::ALL
            .map(|o| outcome_color(Some(o)).into_rgba8())
            .into();
        assert_eq!(colors.len(), Outcome::ALL.len());
        for o in Outcome::ALL {
            assert_eq!(outcome_color(Some(o)), flow::tone(o.name()));
        }
        assert_eq!(outcome_color(None), flow::tone(flow::UNREAD));
    }

    #[test]
    fn a_posted_finding_finds_its_comment_by_id_or_line() {
        let found: Comments = parse(
            r#"{"schema_version": 1, "comments": [
                {"key": "c2", "repo": "acme/widget", "number": 2, "finding": "f2b",
                 "path": "src/parse.rs", "line": 88},
                {"key": "c1", "repo": "acme/widget", "number": 2, "finding": null,
                 "path": "src/lib.rs", "line": 12}]}"#,
        )
        .unwrap();
        let by_id = Posted {
            id: Some("f2b".into()),
            ..Posted::default()
        };
        assert_eq!(carrying(&found, &by_id).unwrap().key, "c2");
        let by_line = Posted {
            id: Some("gone".into()),
            path: Some("src/lib.rs".into()),
            line: Some(12),
            ..Posted::default()
        };
        assert_eq!(carrying(&found, &by_line).unwrap().key, "c1");
        assert!(carrying(&found, &Posted::default()).is_none());
    }

    #[test]
    fn a_wait_shows_over_the_ack_of_an_earlier_head_only() {
        let reviews: Reviews = parse(
            r#"{"schema_version": 1, "ack_waits": [
                {"repo": "acme/widget", "number": 7, "head": "b",
                 "reasons": ["head not quiet yet"]}]}"#,
        )
        .unwrap();
        let mut opened = Opened::new("acme/widget".into(), PrNumber(7));
        assert_eq!(standing(None, &opened), Standing::Unread);
        assert!(matches!(
            standing(Some(&reviews), &opened),
            Standing::Waits(_)
        ));
        let mut acked = |head: &str| {
            let pull = format!(
                r#"{{"schema_version": 1, "repo": "acme/widget", "number": 7,
                    "ack": {{"kind": "ACK", "head": "{head}", "posted": true}}}}"#
            );
            opened.found.take(parse(&pull).map(Box::new));
            matches!(standing(Some(&reviews), &opened), Standing::Acked(_))
        };
        assert!(!acked("a"));
        assert!(acked("b"));
        assert!(matches!(standing(None, &opened), Standing::Acked(_)));
    }

    #[test]
    fn a_change_of_identity_is_shown_with_its_button_and_how_accepting_it_went() {
        let opened = |identity: &str| {
            let pull = format!(
                r#"{{"schema_version": 1, "repo": "acme/widget", "number": 0,
                    "review": {{"head": "a", "identity": {identity}}}}}"#
            );
            let mut opened = Opened::new("acme/widget".into(), PrNumber(0));
            opened.found.take(parse(&pull).map(Box::new));
            opened
        };
        let unread = Opened::new("acme/widget".into(), PrNumber(0));
        assert_eq!(change(&unread, None), None);
        assert_eq!(change(&opened("[]"), None), None);
        let said = "commit 1234567 by carol is not signed";
        let held = opened(&format!(r#"["{said}"]"#));
        let offer = |asked: Option<&IdentityAccept>| {
            let found = change(&held, asked).unwrap();
            assert_eq!((found.head, found.lines), ("a", &[said.to_owned()][..]));
            found.offer
        };
        assert_eq!(offer(None), Offer::Accept);
        let asked = |result| IdentityAccept {
            repo: "acme/widget".into(),
            number: PrNumber(0),
            result,
        };
        let accepted = |head: &str| {
            Reading::Read(oakdash_core::Accepted {
                head: Some(head.into()),
                ..Default::default()
            })
        };
        assert_eq!(offer(Some(&asked(Reading::Waiting))), Offer::Accepting);
        assert_eq!(offer(Some(&asked(accepted("a")))), Offer::Accepted);
        assert_eq!(offer(Some(&asked(accepted("b")))), Offer::Accept);
        let refused = Err(oakdash_core::Error::Refused("no hold".into())).into();
        assert!(matches!(offer(Some(&asked(refused))), Offer::Failed(_)));
        let other = IdentityAccept {
            number: PrNumber(1),
            ..asked(Reading::Waiting)
        };
        assert_eq!(offer(Some(&other)), Offer::Accept);
    }
}

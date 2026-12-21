//! Fix requests: each `@bot fix` mention with its fix's progress, then each fix run no mention
//! names, such as one asked for in a review thread.

use oakdash_core::fixes::{FixRun, LiveState, RunState};
use oakdash_core::mentions::{FixState, Mention, MentionFix};
use oakdash_core::{Fixes, Mentions, PrNumber, Timestamp};

use crate::fit;
use crate::style::Tone;

/// The most characters of a failure's reason a label keeps.
const REASON: usize = 40;

/// One fix asked for.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Request<'a> {
    /// The repository, `owner/name`.
    pub repo: Option<&'a str>,
    /// The pull request or issue it was asked on.
    pub number: Option<PrNumber>,
    /// Who asked; `None` for a fix run, which does not say.
    pub author: Option<&'a str>,
    /// When it was asked; `None` for a fix run, which does not say.
    pub at: Option<&'a Timestamp>,
    /// How far the fix got.
    pub progress: Progress,
}

/// How far a fix got, as a row says it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Progress {
    /// No run took it yet.
    Waiting,
    /// Its author may not start a fix.
    Untrusted,
    /// Its run judged this many rounds so far.
    Running(u32),
    /// It opened the pull request at this address.
    Opened(String),
    /// It answered with the reply at this address.
    Replied(String),
    /// Its action on GitHub was taken and left no link, as a push to the pull request does.
    Done,
    /// It asked the requester a question.
    Question,
    /// No round passed the gate; a later run tries again.
    NotReady,
    /// It found nothing to change.
    NothingToFix,
    /// It failed, for this reason.
    Failed(String),
    /// Any other decision, as oakagent wrote it.
    Other(String),
}

impl Progress {
    /// Returns the progress as a row's short label.
    pub fn label(&self) -> String {
        match self {
            Self::Waiting => "waiting".into(),
            Self::Untrusted => "untrusted".into(),
            Self::Running(round) => format!("running · round {}", round.max(&1)),
            Self::Opened(_) => "PR opened ↗".into(),
            Self::Replied(_) => "replied ↗".into(),
            Self::Done => "done".into(),
            Self::Question => "asked a question".into(),
            Self::NotReady => "not ready (retrying)".into(),
            Self::NothingToFix => "nothing to fix".into(),
            Self::Failed(why) => format!("failed: {}", fit::clipped(why, REASON)),
            Self::Other(decision) => fit::clipped(decision, REASON),
        }
    }

    /// Returns the address its label links to.
    pub fn link(&self) -> Option<&str> {
        match self {
            Self::Opened(url) | Self::Replied(url) => Some(url),
            _ => None,
        }
    }

    /// Returns the tone its label is drawn in; an untrusted request is dimmed.
    pub const fn tone(&self) -> Tone {
        match self {
            Self::Running(_) => Tone::Busy,
            Self::Opened(_) | Self::Replied(_) | Self::Done => Tone::Good,
            Self::Failed(_) => Tone::Bad,
            Self::Untrusted => Tone::Quiet,
            Self::Waiting
            | Self::Question
            | Self::NotReady
            | Self::NothingToFix
            | Self::Other(_) => Tone::Dry,
        }
    }
}

/// The end of a fix run, in the fields a mention and a fix run share.
struct Ended<'a> {
    decision: &'a str,
    stop: Option<&'a str>,
    error: Option<&'a str>,
    live: Option<LiveState>,
    pr_url: Option<&'a str>,
    reply_url: Option<&'a str>,
}

impl Ended<'_> {
    /// Returns the progress of a run that ended. An error or a refused action is a failure even
    /// when the gate passed, and an action taken beats the decision that led to it.
    fn progress(&self) -> Progress {
        let failed = |fallback: &str| Progress::Failed(self.stop.unwrap_or(fallback).to_owned());
        if let Some(error) = self.error {
            return Progress::Failed(error.to_owned());
        }
        match (self.live, self.pr_url, self.reply_url) {
            (Some(LiveState::Refused), ..) => return failed("refused"),
            (Some(LiveState::Abandoned), ..) => return failed("abandoned"),
            (_, Some(url), _) => return Progress::Opened(url.to_owned()),
            (_, None, Some(url)) => return Progress::Replied(url.to_owned()),
            (Some(LiveState::Done), None, None) => return Progress::Done,
            _ => {}
        }
        match self.decision {
            "question" => Progress::Question,
            "not ready" => Progress::NotReady,
            "nothing to fix" => Progress::NothingToFix,
            "failed" => failed("failed"),
            other => Progress::Other(other.to_owned()),
        }
    }
}

/// Returns the progress of a mention's fix.
fn of_mention(fix: &MentionFix) -> Progress {
    match &fix.state {
        FixState::Waiting => Progress::Waiting,
        FixState::Untrusted => Progress::Untrusted,
        FixState::Running => Progress::Running(fix.rounds),
        FixState::Decided(decision) => Ended {
            decision,
            stop: fix.stop.as_deref(),
            error: fix.error.as_deref(),
            live: fix.live,
            pr_url: fix.pr_url.as_deref(),
            reply_url: fix.reply_url.as_deref(),
        }
        .progress(),
    }
}

/// Returns the progress of a fix run.
pub fn of_run(run: &FixRun) -> Progress {
    match &run.state {
        RunState::Running => Progress::Running(run.rounds),
        RunState::Ended {
            decision,
            stop,
            error,
        } => {
            let live = run.live.as_ref();
            Ended {
                decision,
                stop: stop.as_deref(),
                error: error.as_deref(),
                live: live.and_then(|live| live.state),
                pr_url: live.and_then(|live| live.pr.as_ref()?.url.as_deref()),
                reply_url: live.and_then(|live| live.reply_url.as_deref()),
            }
            .progress()
        }
    }
}

/// Returns the id of the comment a mention's address points at: its trailing digits, as in
/// `#issuecomment-123` or `#discussion_r123`.
fn comment_id(url: &str) -> Option<&str> {
    let digits = url.len() - url.bytes().rev().take_while(u8::is_ascii_digit).count();
    url.get(digits..).filter(|id| !id.is_empty())
}

/// Returns the fix requests, newest first: the mentions' in their order, then the fix runs no
/// mention names, in the order `fixes` lists them, since a run carries no time.
pub fn requests<'a>(mentions: Option<&'a Mentions>, fixes: Option<&'a Fixes>) -> Vec<Request<'a>> {
    let asked: Vec<(&Mention, &MentionFix)> = mentions
        .map(|found| found.mentions.as_slice())
        .unwrap_or_default()
        .iter()
        .filter_map(|mention| Some((mention, mention.fix.as_ref()?)))
        .collect();
    let named: Vec<&str> = asked
        .iter()
        .filter_map(|(mention, _)| comment_id(mention.url.as_deref()?))
        .collect();
    let from_mentions = asked.iter().map(|(mention, fix)| Request {
        repo: mention.repo.as_deref(),
        number: mention.number,
        author: mention.author.as_deref(),
        at: mention.at.as_ref(),
        progress: of_mention(fix),
    });
    let from_runs = fixes
        .map(|found| found.fixes.as_slice())
        .unwrap_or_default()
        .iter()
        .filter(|run| {
            run.request
                .as_ref()
                .is_none_or(|id| !named.contains(&id.0.as_str()))
        })
        .map(|run| Request {
            repo: run.repo.as_deref(),
            number: run.number,
            author: None,
            at: None,
            progress: of_run(run),
        });
    from_mentions.chain(from_runs).collect()
}

#[cfg(test)]
mod tests {
    use oakdash_core::parse;

    use super::*;

    const MENTIONS: &str = r#"{"schema_version": 1, "mentions": [
        {"repo": "acme/widget", "number": 12, "author": "alice", "read": true,
         "url": "https://github.com/acme/widget/pull/12#issuecomment-5550001",
         "fix": {"state": "running", "rounds": 2}},
        {"repo": "acme/widget", "number": 9, "author": "bob", "read": false,
         "url": "https://github.com/acme/widget/pull/9#issuecomment-5550004", "fix": null}]}"#;

    const FIXES: &str = r#"{"schema_version": 1, "fixes": [
        {"repo": "acme/widget", "number": 12, "request": "5550001", "run": "0a",
         "state": "running", "rounds": 2},
        {"repo": "acme/widget", "number": 4, "request": "777", "run": "0b",
         "state": "would open a draft PR", "rounds": 3,
         "live": {"state": "done", "action": "open",
                  "pr": {"repo": "acme/widget", "number": 5,
                         "url": "https://github.com/acme/widget/pull/5"}}}]}"#;

    fn ended(decision: &str) -> Ended<'_> {
        Ended {
            decision,
            stop: None,
            error: None,
            live: None,
            pr_url: None,
            reply_url: None,
        }
    }

    #[test]
    fn a_mention_s_fix_comes_first_and_a_run_it_names_is_not_listed_twice() {
        let mentions: Mentions = parse(MENTIONS).unwrap();
        let fixes: Fixes = parse(FIXES).unwrap();
        let found = requests(Some(&mentions), Some(&fixes));
        let said: Vec<_> = found
            .iter()
            .map(|r| (r.number.unwrap().0, r.author, r.progress.label()))
            .collect();
        assert_eq!(
            said,
            [
                (12, Some("alice"), "running · round 2".to_owned()),
                (4, None, "PR opened ↗".to_owned())
            ]
        );
        assert_eq!(
            found[1].progress.link(),
            Some("https://github.com/acme/widget/pull/5")
        );
        assert_eq!(requests(None, Some(&fixes)).len(), 2);
    }

    #[test]
    fn each_end_has_its_short_label() {
        let label = |found: Ended<'_>| found.progress().label();
        assert_eq!(label(ended("question")), "asked a question");
        assert_eq!(label(ended("not ready")), "not ready (retrying)");
        assert_eq!(label(ended("nothing to fix")), "nothing to fix");
        assert_eq!(
            label(ended("would open a draft PR")),
            "would open a draft PR"
        );
        let replied = Ended {
            reply_url: Some("https://example.com/r"),
            ..ended("question")
        };
        assert_eq!(label(replied), "replied ↗");
        let pushed = Ended {
            live: Some(LiveState::Done),
            ..ended("would open a draft PR")
        };
        assert_eq!(label(pushed), "done");
        let refused = Ended {
            live: Some(LiveState::Refused),
            stop: Some("ready"),
            pr_url: Some("https://example.com/p"),
            ..ended("would open a draft PR")
        };
        assert_eq!(label(refused), "failed: ready");
        let long = "x".repeat(60);
        let errored = Ended {
            error: Some(&long),
            ..ended("not ready")
        };
        assert_eq!(label(errored), format!("failed: {}…", "x".repeat(39)));
        assert_eq!(Progress::Running(0).label(), "running · round 1");
        assert_eq!(Progress::Untrusted.tone(), Tone::Quiet);
    }

    #[test]
    fn a_comment_id_is_the_address_s_trailing_digits() {
        assert_eq!(comment_id("https://x/pull/1#issuecomment-42"), Some("42"));
        assert_eq!(comment_id("https://x/pull/1#discussion_r7"), Some("7"));
        assert_eq!(comment_id("https://x/pull/1#top"), None);
    }
}

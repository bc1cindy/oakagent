//! Sources run against a stand-in for oakagent, and the poller against an in-memory source.

use std::collections::VecDeque;
use std::fs;
use std::path::Path;
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use oakdash_core::audit::AuditState;
use oakdash_core::chain::Link;
use oakdash_core::poll::{Pinning, Poller, Settings, Update};
use oakdash_core::status::Health;
use oakdash_core::{
    Chain, ChainHash, Cursor, Error, Local, Oakagent, Pins, PrNumber, RepoName, Source, Ssh,
};

/// Returns the stand-in's repository.
fn widget_repo() -> RepoName {
    RepoName::new("acme/widget").unwrap()
}

const FIXTURES: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/fixtures/synthetic");

/// Returns a home whose `oakagent` is a script that prints the fixture named by the command, or
/// `audit_log` for `audit --log`, `identity` for `identity accept` `rejudged` for
/// `rejudge` and `pull` for `pr`, and, like `status` on an unhealthy home, exits 1 for that.
fn stand_in(home: &Path) -> Local {
    let script = home.join("oakagent.sh");
    let body = format!(
        "echo \"$@\" >> \"$2/calls\"\n\
         [ \"$3\" = status ] && {{ cat {FIXTURES}/status.json; exit 1; }}\n\
         [ \"$4\" = --log ] && exec cat {FIXTURES}/audit_log.json\n\
         [ \"$4\" = accept ] && exec cat {FIXTURES}/identity.json\n\
         [ \"$3\" = rejudge ] && exec cat {FIXTURES}/rejudged.json\n\
         [ \"$3\" = pr ] && exec cat {FIXTURES}/pull.json\n\
         cat {FIXTURES}/\"$3\".json\n"
    );
    fs::write(&script, body).unwrap();
    Local(Oakagent {
        program: vec!["sh".into(), script.to_string_lossy().into_owned()],
        home: home.to_string_lossy().into_owned(),
    })
}

#[test]
fn a_local_source_reads_every_output_and_checks_the_audit_log() {
    let home = tempfile::tempdir().unwrap();
    let local = stand_in(home.path());

    assert!(matches!(
        local.status().unwrap().health,
        Health::Unhealthy(_)
    ));
    assert_eq!(local.fixes(2).unwrap().fixes.len(), 2);
    assert_eq!(local.logs(5).unwrap().files.len(), 2);
    assert_eq!(local.reviews(2).unwrap().reviews.len(), 3);
    assert_eq!(local.mentions(4).unwrap().mentions.len(), 4);
    assert_eq!(local.events(Some(Cursor(5)), 3).unwrap().next, Cursor(15));
    let widget = PrNumber(2);
    assert_eq!(
        local
            .pull_comments(&widget_repo(), widget)
            .unwrap()
            .comments
            .len(),
        4
    );
    assert_eq!(
        local.pull(&widget_repo(), PrNumber(1)).unwrap().number,
        PrNumber(1)
    );
    assert_eq!(local.verify_audit(None).unwrap().records, 6);

    let calls = fs::read_to_string(home.path().join("calls")).unwrap();
    let home = home.path().display();
    let expected = [
        format!("--home {home} status --json"),
        format!("--home {home} fixes --rounds 2 --json"),
        format!("--home {home} logs --tail 5 --json"),
        format!("--home {home} reviews --limit 2 --json"),
        format!("--home {home} mentions --limit 4 --json"),
        format!("--home {home} events --since 5 --limit 3 --json"),
        format!("--home {home} comments --json -- acme/widget 2"),
        format!("--home {home} pr --json -- acme/widget 1"),
        format!("--home {home} audit --log --json"),
    ];
    assert_eq!(calls.lines().collect::<Vec<_>>(), expected);
}

#[test]
fn identity_accept_names_the_pull_request_after_the_separator() {
    let home = tempfile::tempdir().unwrap();
    let local = stand_in(home.path());
    let found = local
        .accept_identity(&widget_repo(), PrNumber(7), Some("abc123"))
        .unwrap();
    assert_eq!(found.pr, "acme/widget#7");
    let calls = fs::read_to_string(home.path().join("calls")).unwrap();
    let home = home.path().display();
    assert_eq!(
        calls.trim_end(),
        format!("--home {home} identity accept --head abc123 --json -- acme/widget 7")
    );
}

#[test]
fn a_sample_judged_again_is_read_without_drawing_one() {
    let home = tempfile::tempdir().unwrap();
    let found = stand_in(home.path()).rejudged("/srv/rejudged").unwrap();
    assert_eq!(found.steps.len(), 2);
    let calls = fs::read_to_string(home.path().join("calls")).unwrap();
    let home = home.path().display();
    assert_eq!(
        calls.trim_end(),
        format!("--home {home} rejudge --report --json -- /srv/rejudged")
    );
}

#[test]
fn a_refusal_carries_oakagent_s_error() {
    let local = Local(Oakagent {
        program: vec![
            "sh".into(),
            "-c".into(),
            r#"echo '{"schema_version": 1, "error": "no hold"}'; exit 1"#.into(),
        ],
        home: "/tmp".into(),
    });
    assert_eq!(
        local.accept_identity(&widget_repo(), PrNumber(7), None),
        Err(Error::Refused("no hold".into()))
    );
}

/// A source that answers every command with `answer`, recording each command line.
struct Answering {
    answer: String,
    calls: Mutex<Vec<String>>,
}

impl Answering {
    /// Returns a source whose `audit --log` prints the rotated log with `fields` beside it.
    fn rotated(fields: &serde_json::Value) -> Self {
        let mut answer = serde_json::json!({
            "schema_version": 1,
            "log": fs::read_to_string(format!("{FIXTURES}/audit_rotated.jsonl")).unwrap(),
        });
        answer
            .as_object_mut()
            .unwrap()
            .extend(fields.as_object().unwrap().clone());
        Self {
            answer: answer.to_string(),
            calls: Mutex::default(),
        }
    }
}

impl Source for Answering {
    fn run(&self, args: &[String]) -> Result<String, Error> {
        self.calls.lock().unwrap().push(args.join(" "));
        Ok(self.answer.clone())
    }
}

#[test]
fn the_audit_check_hands_oakagent_the_pin_and_heeds_its_verdict() {
    let link = |link: &str| serde_json::json!({"head": "0".repeat(64), "records": 6, "link": link});
    let first = Answering::rotated(&serde_json::json!({
        "state": "unverified", "pending": 2, "rotated": link("missing")
    }));
    let chain = first.verify_audit(None).unwrap();
    assert_eq!(first.calls.lock().unwrap()[0], "audit --log --json");
    assert_eq!(
        (chain.reported, chain.pending),
        (Some(AuditState::Unverified), Some(2))
    );
    assert_eq!(chain.rotated.unwrap().link, Link::First);

    let earlier = Chain::new(4, ChainHash::genesis());
    let missing =
        Answering::rotated(&serde_json::json!({"state": "unverified", "rotated": link("missing")}));
    assert_eq!(
        missing.verify_audit(Some(&earlier)),
        Err(Error::LinkUnchecked { records: 6 })
    );
    assert_eq!(
        missing.calls.lock().unwrap()[0],
        format!("audit --log --pin 4:{} --json", "0".repeat(64))
    );
    let kept = Answering::rotated(&serde_json::json!({"state": "intact", "rotated": link("kept")}));
    let chain = kept.verify_audit(Some(&earlier)).unwrap();
    assert_eq!(chain.rotated.unwrap().link, Link::Kept);
    let older = Answering::rotated(&serde_json::json!({}));
    assert!(matches!(
        older.verify_audit(Some(&earlier)),
        Err(Error::LinkUnchecked { .. })
    ));

    let broken = Answering::rotated(&serde_json::json!({"state": "broken", "broken_at": 2}));
    assert_eq!(
        broken.verify_audit(None),
        Err(Error::ChainBroken { line: 2 })
    );
}

#[test]
fn an_empty_audit_log_is_an_empty_chain() {
    let fake = Fake::serving([String::new()]);
    let chain = fake.verify_audit(None).unwrap();
    assert_eq!((chain.records, chain.head), (0, ChainHash::genesis()));
}

#[test]
fn a_program_that_fails_silently_or_is_missing_is_unreachable() {
    for program in ["false", "/nonexistent/oakagent"] {
        let local = Local(Oakagent {
            program: vec![program.into()],
            home: "/tmp".into(),
        });
        assert!(
            matches!(local.status(), Err(Error::Unreachable(_))),
            "{program}"
        );
    }
}

#[test]
fn output_that_is_not_json_is_malformed() {
    let local = Local(Oakagent {
        program: vec!["echo".into()],
        home: "/tmp".into(),
    });
    assert!(matches!(local.logs(1), Err(Error::Malformed(_))));
}

/// A source that answers from the fixtures, records each command, and serves the next of
/// `audit_logs` to each `audit --log`, repeating the last.
#[derive(Clone)]
struct Fake {
    calls: Arc<Mutex<Vec<String>>>,
    audit_logs: Arc<Mutex<VecDeque<String>>>,
}

impl Fake {
    fn serving(audit_logs: impl Into<VecDeque<String>>) -> Self {
        Self {
            calls: Arc::default(),
            audit_logs: Arc::new(Mutex::new(audit_logs.into())),
        }
    }

    fn audit_log(&self) -> String {
        let mut logs = self.audit_logs.lock().unwrap();
        let log = if logs.len() > 1 {
            logs.pop_front()
        } else {
            logs.front().cloned()
        };
        serde_json::json!({"schema_version": 1, "log": log.unwrap()}).to_string()
    }
}

impl Source for Fake {
    fn run(&self, args: &[String]) -> Result<String, Error> {
        self.calls.lock().unwrap().push(args.join(" "));
        if args.iter().any(|arg| arg == "--log") {
            return Ok(self.audit_log());
        }
        let name = if args.iter().any(|arg| arg == "--since") {
            "events_since"
        } else {
            &args[0]
        };
        Ok(fs::read_to_string(format!("{FIXTURES}/{name}.json")).unwrap())
    }
}

fn received(updates: &mpsc::Receiver<Update>, count: usize) -> Vec<Update> {
    (0..count)
        .map(|_| updates.recv_timeout(Duration::from_secs(10)).unwrap())
        .collect()
}

#[test]
fn the_poller_carries_the_events_cursor_and_the_audit_pin() {
    let whole = fs::read_to_string(format!("{FIXTURES}/audit.jsonl")).unwrap();
    let cut: String = whole
        .lines()
        .take(2)
        .flat_map(|line| [line, "\n"])
        .collect();
    let fake = Fake::serving([whole, cut]);
    let settings = Settings {
        every: Duration::from_millis(10),
        audit_every: 1,
        ..Settings::default()
    };
    let (sender, updates) = mpsc::channel();
    let poller = Poller::spawn(fake.clone(), settings, sender);
    let readings = received(&updates, 21);
    poller.stop();

    let events: Vec<_> = fake
        .calls
        .lock()
        .unwrap()
        .iter()
        .filter(|call| call.starts_with("events"))
        .take(3)
        .cloned()
        .collect();
    assert_eq!(
        events,
        [
            "events --limit 100 --json",
            "events --since 15 --limit 100 --json",
            "events --since 8 --limit 100 --json"
        ]
    );
    let audits: Vec<_> = readings
        .into_iter()
        .filter_map(|update| match update {
            Update::Audit(found) => Some(found.map(|chain| chain.records)),
            _ => None,
        })
        .collect();
    let rewritten = Err(Error::ChainRewritten { records: 6 });
    assert_eq!(audits, [Ok(6), rewritten.clone(), rewritten]);
}

#[test]
fn the_poller_keeps_the_audit_pin_across_launches() {
    let whole = fs::read_to_string(format!("{FIXTURES}/audit.jsonl")).unwrap();
    let cut: String = whole
        .lines()
        .take(2)
        .flat_map(|line| [line, "\n"])
        .collect();
    let state = tempfile::tempdir().unwrap();
    let pins = Pins::new(state.path(), None, "/srv/oak");
    let audits = |log: &str| {
        let settings = Settings {
            every: Duration::from_millis(10),
            pins: Some(pins.clone()),
            ..Settings::default()
        };
        let (sender, updates) = mpsc::channel();
        let poller = Poller::spawn(Fake::serving([log.to_owned()]), settings, sender);
        let readings = received(&updates, 7);
        poller.stop();
        readings
            .into_iter()
            .find_map(|update| match update {
                Update::Audit(found) => Some(found.map(|chain| chain.records)),
                _ => None,
            })
            .unwrap()
    };
    assert_eq!(audits(&whole), Ok(6));
    let kept = |pins: &Pins| pins.load().unwrap().map(|chain| chain.records);
    assert_eq!(kept(&pins), Some(6));
    // Launched again on a log cut short, the first check already holds it to the pin.
    assert_eq!(audits(&cut), Err(Error::ChainRewritten { records: 6 }));
    assert_eq!(kept(&pins), Some(6));
}

#[test]
fn a_log_read_in_the_middle_of_a_write_is_not_pinned() {
    let whole = fs::read_to_string(format!("{FIXTURES}/audit.jsonl")).unwrap();
    let lines: Vec<&str> = whole.lines().collect();
    let half = format!("{}\n{}", lines[..3].join("\n"), &lines[3][..20]);
    let folder = tempfile::tempdir().unwrap();
    let pins = Pins::new(folder.path(), None, "/srv/oak");
    let settings = Settings {
        every: Duration::from_millis(1),
        audit_every: 1,
        pins: Some(pins.clone()),
        ..Settings::default()
    };
    let (sender, updates) = mpsc::channel();
    let poller = Poller::spawn(Fake::serving([half, whole]), settings, sender);
    let audits: Vec<_> = updates
        .iter()
        .filter_map(|update| match update {
            Update::Audit(found) => Some(found.map(|chain| chain.records)),
            _ => None,
        })
        .take(2)
        .collect();
    poller.stop();
    assert_eq!(audits, [Ok(4), Ok(6)]);
    assert_eq!(pins.load().unwrap().unwrap().records, 6);
}

#[test]
fn a_log_oakagent_finds_gone_after_a_rotation_is_broken() {
    let gone = Answering::rotated(&serde_json::json!({
        "log": "", "state": "broken", "broken_at": 1, "rotated": null
    }));
    assert_eq!(gone.verify_audit(None), Err(Error::ChainBroken { line: 1 }));
}

#[test]
fn a_reading_that_prints_a_refusal_is_refused() {
    let refusing = Answering {
        answer: r#"{"schema_version": 1, "error": "invalid JSON in config.json"}"#.into(),
        calls: Mutex::default(),
    };
    let refused = Error::Refused("invalid JSON in config.json".into());
    assert_eq!(refusing.reviews(5), Err(refused.clone()));
    assert_eq!(refusing.fixes(5), Err(refused));
}

#[test]
fn a_pin_that_cannot_be_read_is_said_before_the_first_check() {
    let state = tempfile::tempdir().unwrap();
    let pins = Pins::new(state.path(), None, "/srv/oak");
    pins.save(&Chain::new(6, ChainHash::genesis())).unwrap();
    let kept = std::fs::read_dir(state.path()).unwrap().next().unwrap();
    std::fs::write(kept.unwrap().path(), "not a pin").unwrap();
    let settings = Settings {
        every: Duration::from_millis(10),
        pins: Some(pins),
        ..Settings::default()
    };
    let (sender, updates) = mpsc::channel();
    let poller = Poller::spawn(Fake::serving([String::new()]), settings, sender);
    let first = received(&updates, 1);
    poller.stop();
    assert!(matches!(first[..], [Update::Pin(Pinning::Unread(_))]));
}

#[test]
fn the_poller_checks_the_audit_log_every_few_rounds() {
    let whole = fs::read_to_string(format!("{FIXTURES}/audit.jsonl")).unwrap();
    let fake = Fake::serving([whole]);
    let settings = Settings {
        every: Duration::from_millis(1),
        audit_every: 4,
        ..Settings::default()
    };
    let (sender, updates) = mpsc::channel();
    let poller = Poller::spawn(fake.clone(), settings, sender);
    let readings = received(&updates, 9 * 6 + 3);
    poller.stop();
    let rounds: Vec<bool> = readings
        .split(|update| matches!(update, Update::Status(_)))
        .skip(1)
        .map(|round| {
            round
                .iter()
                .any(|update| matches!(update, Update::Audit(_)))
        })
        .collect();
    assert_eq!(
        rounds,
        [true, false, false, false, true, false, false, false, true]
    );
}

#[test]
fn the_poller_ends_when_no_one_receives() {
    let fake = Fake::serving([String::new()]);
    let (sender, updates) = mpsc::channel();
    drop(updates);
    let poller = Poller::spawn(fake.clone(), Settings::default(), sender);
    poller.stop();
    assert_eq!(fake.calls.lock().unwrap().len(), 1);
}

/// Reads every output from a real oakagent over SSH: `OAKDASH_SSH_HOST` names the host as `ssh`
/// takes it, `OAKDASH_SSH_HOME` the home there, and `OAKDASH_SSH_OAKAGENT`, when set, the
/// command line that runs oakagent there. Ignored by default, since it needs a reachable host;
/// run it with `cargo test -- --ignored`.
#[test]
#[ignore = "needs a host reachable over SSH with oakagent on it"]
fn a_real_home_reads_over_ssh() {
    let var = |name: &str| std::env::var(name).unwrap_or_else(|_| panic!("set {name}"));
    let program = std::env::var("OAKDASH_SSH_OAKAGENT").map_or_else(
        |_| vec!["oakagent".into()],
        |line| line.split_whitespace().map(str::to_owned).collect(),
    );
    let ssh = Ssh {
        host: var("OAKDASH_SSH_HOST"),
        oakagent: Oakagent {
            program,
            home: var("OAKDASH_SSH_HOME"),
        },
    };
    let status = ssh.status().unwrap();
    assert!(status.free_gb > 0.0);
    ssh.fixes(3).unwrap();
    let reviews = ssh.reviews(5).unwrap();
    assert!(reviews.reviews.len() <= 5);
    ssh.events(None, 10).unwrap();
    ssh.logs(5).unwrap();
    ssh.config().unwrap();
    ssh.verify_audit(None).unwrap();
    if let Some(first) = reviews.reviews.first()
        && let (Some(repo), Some(number)) = (&first.repo, first.number)
    {
        ssh.pull(&RepoName::new(repo).unwrap(), number).unwrap();
    }
    let unreachable = Ssh {
        host: "oakdash-no-such-host.invalid".into(),
        oakagent: ssh.oakagent.clone(),
    };
    assert!(matches!(unreachable.status(), Err(Error::Unreachable(_))));
}

#[test]
fn the_flows_ask_for_the_days_the_examples_and_the_repository() {
    let flows = Answering {
        answer: fs::read_to_string(format!("{FIXTURES}/flows.json")).unwrap(),
        calls: Mutex::default(),
    };
    assert_eq!(flows.flows(7, None, 5).unwrap().runs, 2);
    let repo = RepoName::new("acme/widget").unwrap();
    flows.flows(30, Some(&repo), 0).unwrap();
    assert_eq!(
        *flows.calls.lock().unwrap(),
        [
            "flows --days 7 --examples 5 --json",
            "flows --days 30 --examples 0 --repo acme/widget --json",
        ]
    );
}

#[test]
fn the_operation_asks_for_its_days() {
    let operation = Answering {
        answer: fs::read_to_string(format!("{FIXTURES}/operation.json")).unwrap(),
        calls: Mutex::default(),
    };
    assert_eq!(operation.operation(30).unwrap().stages.len(), 2);
    assert_eq!(
        *operation.calls.lock().unwrap(),
        ["operation --days 30 --json"]
    );
}

#[test]
fn the_history_asks_for_the_repository_when_given() {
    let history = Answering {
        answer: fs::read_to_string(format!("{FIXTURES}/history.json")).unwrap(),
        calls: Mutex::default(),
    };
    assert_eq!(history.history(None).unwrap().weeks.len(), 3);
    history.history(Some(&widget_repo())).unwrap();
    assert_eq!(
        *history.calls.lock().unwrap(),
        ["history --json", "history --repo acme/widget --json"]
    );
}

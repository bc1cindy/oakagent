//! The commands still running are killed when the app exits; alone in its binary, since killing
//! every running command would cut the other tests' commands short.

use std::process::Command;
use std::thread;
use std::time::{Duration, Instant};

use oakdash_core::source::kill_running;
use oakdash_core::{Local, Oakagent, Source};

#[test]
fn every_command_running_and_its_children_die_when_the_app_exits() {
    // The child left in the background is told apart by its own PID, written where the test
    // reads it, so a missing `pgrep` or another run at the same time does not decide the test.
    let folder = tempfile::tempdir().unwrap();
    let pid = folder.path().join("pid");
    let script = format!("sleep 32 & echo $! > '{}'; sleep 32", pid.display());
    let local = Local(Oakagent {
        program: vec!["sh".into(), "-c".into(), script],
        home: "/tmp".into(),
    });
    let running = thread::spawn(move || local.run(&[]));
    let began = Instant::now();
    let written = || {
        std::fs::read_to_string(&pid)
            .ok()
            .filter(|text| text.ends_with('\n'))
    };
    while written().is_none() && began.elapsed() < Duration::from_secs(5) {
        thread::sleep(Duration::from_millis(20));
    }
    let child = written().expect("the command started its child");
    kill_running();
    assert!(running.join().unwrap().is_err());
    assert!(began.elapsed() < Duration::from_secs(10));
    thread::sleep(Duration::from_millis(100));
    let alive = Command::new("kill").args(["-0", child.trim()]).status();
    assert!(alive.is_ok_and(|status| !status.success()));
}

//! Opens GitHub's pages in the browser, and no other: a link from oakagent's output is opened
//! only when it is one of GitHub's.

use std::process::{Command, Stdio};
use std::thread;

/// GitHub's site, the only one the dashboard links to.
const GITHUB: &str = "https://github.com/";

/// Returns whether `url` is a page of GitHub's site whose rest holds only printable ASCII, so no
/// space, control character or backslash can make an opener read it as something else.
pub fn openable(url: &str) -> bool {
    url.strip_prefix(GITHUB).is_some_and(|rest| {
        rest.bytes()
            .all(|byte| byte.is_ascii_graphic() && byte != b'\\')
    })
}

/// Opens `url` in the browser, with `open` on macOS and `xdg-open` elsewhere, once it is
/// [`openable`]; anything else is dropped.
pub fn browse(url: &str) {
    if !openable(url) {
        return;
    }
    let mut opener = if cfg!(target_os = "macos") {
        let mut open = Command::new("open");
        open.arg("--");
        open
    } else {
        // xdg-open takes no `--`; an openable address never starts with `-`.
        Command::new("xdg-open")
    };
    let spawned = opener
        .arg(url)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
    if let Ok(mut child) = spawned {
        thread::spawn(move || child.wait());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_github_s_pages_open() {
        assert!(openable(
            "https://github.com/acme/widget/pull/12#issuecomment-1"
        ));
        for other in [
            "https://evil.example/",
            "https://github.com.evil.example/",
            "https://github.com/a b",
            "https://github.com/a\\b",
            "javascript:alert(1)",
            "-n https://github.com/",
            "file:///etc/passwd",
        ] {
            assert!(!openable(other), "{other}");
        }
    }
}

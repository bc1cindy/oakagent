# oakagent desktop

`oakdash` is a window onto your own oakagent: what it is doing now, what became of each finding, and
whether authors fixed what it said. It runs on Linux and macOS, and reads the oakagent of the same
Linux machine or of a server you reach with `ssh`.

It posts nothing and starts no review. The one thing it can change is to accept commits whose author
changed, when you press that button on the pull request's page.

## What it shows

- The header: health, the last reading's age, and alerts.
- Now: the tick, running stages, the queue, fix requests, mentions, held ACKs, and the last
  day's reviews and GitHub writes. A pull request's row opens its page.
- Findings: where the findings of recent reviews went, step by step and by recipe.
- Outcomes: what authors did with the comments, by week and by area of the code.
- Operation: each stage's attempts, times and tokens, and the load per hour.

Keys `1` to `4` open the pages, Escape goes back to Now, and `?` shows the keys.

It checks the audit log's hash chain itself, pinned in `oakdash/pins` under `$XDG_STATE_HOME`,
else `~/.local/state`. Deleting the pin accepts a log reset.

## Run

You need oakagent [set up](../docs/getting-started.md) where it runs. The
[releases](https://github.com/bc1cindy/oakagent/releases) have a `.dmg` for Macs with Apple silicon,
and a `.deb` and a `.tar.gz` for x86-64 Linux. The Mac application is not notarised by Apple, so
macOS blocks it the first time: allow it in System Settings, Privacy & Security, Open Anyway.

To build it instead, with [Rust](https://rustup.rs):

```sh
cd desktop
cargo run --release -p oakdash
```

The first screen asks where your oakagent is: on this machine, or the `user@host` that `ssh` takes;
its home, the folder that holds its `config.json`; and the program that runs it. It keeps the
answers in `~/.config/oakdash/args`, one argument per line. To skip the screen, give them yourself:

```sh
cargo run --release -p oakdash -- --ssh user@host --home /home/user/.local/share/oakagent
```

`--oakagent PROGRAM` runs oakagent another way, such as `python -m oakagent`. `--rejudged DIR` names
the folder of `oakagent rejudge`, whose counts the Findings page shows.

## Build and test

```sh
cd desktop
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
cargo deny --locked check
```

A `v*` tag attaches Linux and macOS packages to the release, with the licences `notices.sh`
gathers. The Linux ones are built for x86-64 on Ubuntu 24.04 and need glibc 2.39: Ubuntu 24.04 or
later, or Debian 13 or later. On macOS, a host on the local network needs the Local Network
permission; without it readings fail with "No route to host".

## Dashboard contract

The dashboard reads only the `--json` output of the commands
below, never the files behind them. Each prints one JSON object with `schema_version`. The version
goes up when a field changes meaning or goes away, not when one is added; readers ignore unknown
fields. A reading that fails exits 1 with the reason on standard error. `init`, `config set`,
`secret set`, `connect`, `repos`, `people`, `models`, `identity accept` and `entry accept` print a
refusal as `schema_version`, `error` and, when a flag overrides it, `code`: `recipe` for
`--recipe-ok` (`config set`) or `replace` for `--replace` (`connect openrouter`).

| Command | Top-level fields the dashboard reads |
|---|---|
| `status` | `healthy`, `problems`, `last_tick`, `tick_lock_held`, `running_since`, `heartbeat_at`, `free_gb`, `min_free_gb`, `stale_after_secs`, `exhausted` |
| `fixes --rounds N` | `fixes` |
| `reviews --limit N` | `reviews`, `queue`, `open`, `ack_waits` |
| `mentions --limit N` | `mentions` |
| `events [--since SEQ] --limit N` | `events`, `next`, `lost` |
| `logs --tail N` | `files` |
| `audit --log [--pin COUNT:HEAD]` | `log`, `state`, `broken_at`, `pending`, `unreadable`, `rotated` |
| `pr REPO NUMBER` | `repo`, `number`, `review`, `ack`, `fixes` |
| `comments REPO NUMBER` | `comments` |
| `runs REPO NUMBER --limit N` | `runs` |
| `run RUN` | `run`, `chain`, `flow` |
| `flows --days N --examples N [--repo REPO]` | `runs`, `repos`, `order`, `steps`, `joined`, `later`, `apart`, `recipes`, `posted`, `checked`, `merged` |
| `history [--repo REPO]` | `repos`, `weeks`, `areas`, `recipes`, `stale_days`, `checked` |
| `operation --days N` | `window_days`, `since`, `oldest`, `stages`, `hours`, `days` |
| `rejudge --report DIR` | `level`, `since`, `seed`, `steps` |
| `config` | `config` |
| `identity accept REPO NUMBER [--head SHA]` | `pr`, `head`, `accepted` |

The nested fields are the types in `core/src/`. The dashboard reads `status`, `fixes`,
`reviews`, `mentions`, `logs` and `events` every round, and `audit --log` every tenth round. The
rest run when a page needs them. `oakagent identity accept` is the only command that changes what
the home records. `status` and `reviews` may refresh `state/eval/context-usage-recent.json`, a
cache of the last day's token use.

`oakagent events` reads `state/events.jsonl`. Each event holds `seq`, `at`, `kind`, identifiers
and outcomes, never a prompt, comment, code or error text. Pass the last `next` as `--since`. A
cursor older than the oldest kept event returns `"lost": true`.

Commands outside the dashboard: `oakagent attempt`, `oakagent entry accept`, `oakagent fix` and
`oakagent mentions-read`, which marks mentions read. `oakagent config set KEY VALUE` writes
one key and keeps `config.json.bak-<UTC time>`.

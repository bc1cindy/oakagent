# Running as a service

```sh
oakagent mode live
oakagent service install
```

This installs a systemd user timer that runs a tick about every `tick.interval_secs` (900). The log
is `daemon.log` in the home.

- Run `service install` again after you change the interval, the `PATH` or the Python environment.
  `--dry-run` prints the plan. `--force` replaces files you edited.
- The timer stops when you log out, unless you run `loginctl enable-linger`.
- For a user of its own, which is [safer](../SECURITY.md#where-to-run-it), start from the
  [systemd example](../examples/systemd/oakagent.service).
- `oakagent daemon` runs the same schedule in the foreground.
- On Windows, use WSL2 with `/dev/kvm`.
- With Nix: `nix run github:bc1cindy/oakagent -- init`.

## Monitoring

`oakagent status` prints the health and exits 1 when ticks stop, hang or keep failing, or the disk
is low. Alert on the exit code of `oakagent status --json`.

| Command | Shows |
|---|---|
| `oakagent reviews` | the latest reviews, their ACKs and the queue |
| `oakagent fixes` | fix runs and their rounds |
| `oakagent quality` | how many findings each stage dropped, and the ACKs |
| `oakagent logs` | the end of each log |
| `oakagent compare` | differences between the records and GitHub; exits 1 on any |
| `oakagent audit` | whether the log of GitHub writes was altered; exits 1 if so |

The audit log, `state/audit.jsonl`, is a hash chain. Records cut from its end, or a log rewritten
whole, show only against a `--pin COUNT:HEAD` kept elsewhere. It rotates past 16 MiB; from the
second rotation on, `audit` passes only with a `--pin`.

## Other commands

`oakagent COMMAND --help` lists each one's options.

| Command | Does |
|---|---|
| `oakagent tick` | runs one tick |
| `oakagent review-pr REPO NUMBER` | runs a tick for one pull request |
| `oakagent sweep` | rebuilds the queue |
| `oakagent feedback` | reads the feedback on earlier comments |
| `oakagent entry accept` | accepts an entry point's effect or a dependency's source |
| `oakagent rejudge` | judges again a sample of dropped findings; posts nothing |
| `oakagent mentions-read` | marks the recorded mentions read |
| `oakagent doc-comments [DIFF]` | checks the Rust doc comments a diff adds; exits 1 on any problem |

With `--json`, for the [dashboard](../desktop/README.md#dashboard-contract) or a script: `pr`,
`comments`, `runs`, `run`, `attempt`, `events`, `flows`, `history`, `operation` and `mentions`.

# How a review works

About every 15 minutes a **tick** lists the open pull requests of trusted authors, reads the
feedback on earlier comments, reviews what is new and posts. A failed review is tried again later.

## One review

Each stage with a model runs in its own sandbox and writes one file, which oakagent validates. A
stage that writes no valid file has failed; that never counts as a clean review.

1. **Guard.** Fixed rules look for changed entry points, hidden code, moved dependencies and changed
   commit identity. When one fires, oakagent runs no reproducing test on the pull request, unless
   `ackloop.run: live` clears it. A review agent can still run code in its sandbox.
2. **Samples.** Each of the newest commits (6) is reviewed twice, by agents that see no comments and
   no other sample. oakagent runs the tests they write: a test that passes on the commit withdraws
   its finding.
3. **Curator.** Keeps findings that are real, actionable and not already said.
4. **Challenger.** Tries to refute each one. Off by default (`review.challenger`).
5. **Verifier.** Checks each claim against the code, and drops what is false, unverified or not
   actionable.
6. **Crosscheck.** A second model, when one is set up, reads what is left. What it refutes is
   dropped.
7. **Rewording.** A finding wrong only in its words is rewritten and verified again.
8. **Blind recheck.** A finding dropped for a reason a comment or the description could have
   influenced is judged again without them. If it is real, it holds the ACK.

A finding is posted only when it passed every stage and the pull request did not change meanwhile.
A review keeps at most ten.

In dry mode the result waits in the run's `final.json`. `oakagent approve <run>` posts it once the
mode is live.

## Beside the review

Each is off until you [turn it on](configuration.md#optional-stages). `dry` records what it would
post; `live` posts, when `mode` is `live` too.

| Setting | What it does |
|---|---|
| `ack.run` | comments `ACK <hash>` on a clean head after 12 quiet hours; not a GitHub approval |
| `typos.run` | lists writing mistakes in added prose and comments |
| `docs.run` | suggests rewrites of added Rust doc comments |
| `description.run` | reports what the description says that the head does not match |
| `commit_messages.run` | reports commit messages their own change makes false |
| `decisions.run` | reports contradictions of the repository's decision records |
| `conversations.run` | answers trusted people in the bot's threads and where they mention it |
| `chat.run` | answers trusted people in issues and Discussions |
| `mentions.run` | records mentions of the bot; posts nothing |
| `outcomes.run` | reads what became of earlier comments; posts nothing |
| `fix.run` | makes a change a trusted person asks for with `@<bot> fix` |

No tick runs a fix: schedule `oakagent fix` yourself. Each fix must meet every criterion of the
request and score at least 9 with every judge.

## Why an ACK waits

`oakagent reviews --json` names who acts next:

| Party | Who acts | Example |
|---|---|---|
| `agent` | oakagent, at a later tick | a check not run yet |
| `author` | the author | an open finding or review point |
| `time` | nobody | the head is not quiet yet |
| `operator` | whoever runs the bot | a real finding someone dismissed |
| `never` | nobody | the bot's own pull request |

`ackloop.run: live` lets later ticks decide a dismissed finding. `oakagent replay-holds` shows what
it would decide. `oakagent identity accept` accepts a change of commit identity.

## Runs and the recipe

Each run keeps a folder, `runs/<owner>-<repo>-pr<N>/<id>/`. Its **recipe** is what can change what a
review says: prompts, models and review settings. After the recipe changes, a head already reviewed
waits for a push, unless `tick.max_recipe_reviews_per_day` allows a new review.
`oakagent adopt-recipe <previous>` keeps the earlier reviews.

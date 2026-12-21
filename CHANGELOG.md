# Changelog

## 0.1.0

The first release. oakagent reviews the pull requests of a GitHub repository, organization, user
account or list of repositories with model agents that run in a sandbox, and posts a finding only
after it has been checked against the code.

- **Review.** Each recent commit is reviewed twice, blind to comments and to the other sample. A doc
  comment that states a wrong type, unit, error, condition or behavior is a contract defect, not
  style. A curator merges the samples and drops the findings not worth saying, an optional
  challenger (off by default) attacks the rest, and a verifier confirms each claim against the code.
  The curator, the challenger and the verifier read the pull request's title and description, which
  decide which changes were intended and which were deferred. Where a runner applies (cargo and
  nextest, `go test`, pytest, jest and vitest) a finding is proven by a test the harness itself saw
  fail on the commit; it runs the deciding test twice on the commit and, where it fails there, twice
  on its parent, and a test that gives another result the second time proves nothing. A second model
  can refute the findings that survived. A finding near one of the bot's own comments on the pull
  request, in much the same words, is then dropped whatever the curator decided. Publication repeats
  nothing the bot already said, caps posts per tick and posts only if the pull request has not
  changed meanwhile. A question must name whom it asks, though the posted text mentions nobody; one
  that names nobody is not posted, and the run gives that as the reason.
- **Repository corpora.** A repository can keep corpora of its own under `.oakagent/corpora/`, read
  from the pull request's base like its instruction files.
- **Settling.** `tick.settle_minutes` holds a new head until it has stood that long, so a burst of
  pushes is reviewed once, at its last head; a pull request held back four periods goes anyway, and
  a review asked for never waits. 0, the default, reviews a head as soon as it is seen.
- **Model use.** Each stage attempt records the tokens it was billed for (new input, cached input
  read and written, output, reasoning) and the provider's cost when it reports one, a continued
  session included; `oakagent status` sums the tokens per model over the last 24 hours, and `--json`
  also per stage.
- **Missing tools and data.** An agent blocked by something its workspace lacks (a toolchain, a
  dependency's source, a host, data, another environment) says so in `wishes.json` and carries on;
  `oakagent status` lists the most frequent ones of the last week, so the operator can grant them.
- **Endpoint outages.** A model endpoint that answers with server errors, rate limits or retryable
  failures ends the tick's reviews and charges no pull request, which would otherwise each back off
  until a push; a refused request stays the pull request's failure.
- **Token cap.** `limits.max_tokens_per_day` stops starting reviews that call a model once the
  stages were billed that many tokens in the last 24 hours; validated results are still posted.
- **Posted text.** In findings, typo lists, open-point notes, replies and chat answers, no mention a
  model wrote notifies anyone and no issue reference, link, image or tag stays live. Code is kept as
  written where GitHub is sure to read it as code. A finding that still holds an image from
  elsewhere or a credential is dropped, with the reason in the run, and the others are posted.
- **Side checks, all off by default.** Optional stages of their own check commit messages, the
  description, typos and the repository's own decision records, answer trusted people in the bot's
  threads, and post an ACK on a clean head. Each is turned on with its section's `run` key. A chat
  that answers mentions from cited sources is optional too. A case a check failed on is tried again
  after 1, 4 and 16 ticks and then at least once a day, at once on a new head or text, and it waits
  behind the cases that never failed. A conversation or chat message is left after four failures.
- **Replies.** A reply to a trusted person that the verifier drops is written once more with the
  verifier's reason and verified again from scratch, so a wrong line number alone does not lose a
  right answer. A claim that cites a blank line is not evidence. A concession cites a line of the
  head that shows the finding wrong, a separate stage judges whether the finding holds from the code
  alone, without the reply, and a draft that contradicts that verdict is dropped before the
  verifier. An explanation of the design that leaves the finding true is not a dispute.
- **ACKs.** At most `ack.per_day` ACKs go out in any 24 hours, counted from the record on disk, and
  turning posting on sends none of the heads recorded in dry mode. A thread on a file the pull
  request no longer changes does not hold an ACK back, nor does a request for changes that asks
  nothing beyond its threads once each of them is settled.
- **Security.** Only trusted authors are reviewed automatically. Each agent session runs in
  a Capsem VM of its own, with an allowlisted environment and its network cut to an egress proxy. The model key stays in a loopback key proxy and never reaches an
  agent. Sessions that hold private data read only trusted comments and reach no host but a
  crosscheck's provider; each stage's prompt names the `-trusted` files such a session reads
  instead. [SECURITY.md](https://github.com/bc1cindy/oakagent/blob/main/SECURITY.md) says
  what is and is not protected.
- **Runtimes.** A daemon or a user service on a machine.
  [docs/running.md](https://github.com/bc1cindy/oakagent/blob/main/docs/running.md) covers the
  setup.
- **Health.** Each tick writes how it ended to `state/last-tick.json`: its times, `ok`, `failed` or
  `cancelled`, the pull requests it reviewed and the comments it posted, and how many ticks in a row
  failed. `oakagent status` prints it with the free disk and exits 1 when no tick ran lately, a
  running tick outlasts the longest healthy one, three ticks in a row had the same problem (they
  failed, for example, or left reviews owed and started none), or the disk is under
  `limits.min_free_gb`; `--json` is for monitoring.
- **Upkeep.** The ledger and `runs/` are pruned. A pull request that no listing of its repository
  has found open for `limits.keep_closed_days` (30) is forgotten with its runs, and each pull
  request keeps its `limits.keep_runs_per_pr` (3) newest runs plus the ones its records still need.
  When a review ends, the copies of its inputs go, and each session's folder keeps at most 128 MB.
- **Tick order.** The harvest and the checks before reviews share the first third of the window, so
  they cannot leave the reviews no time, and the outcome reader runs after the reviews. Running out
  of time while reading feedback or outcomes skips that step, not the tick.
- **Memory.** A process past `limits.max_process_mb` is stopped and the stage's next prompt says so.
  A second such stop, or the agent's own, ends the stage as out of memory, which is not tried again
  in that tick. It backs off for at most two hours, and after six such failures the head waits for a
  push.
- **Size limits.** A pull request whose tree is over 4 GB or 400,000 files, or whose diff is over
  64 MB, is not reviewed. The failure is recorded, and the pull request waits for a push.
- **Where it runs.** Linux; on Windows, WSL2. The dashboard also runs on macOS. Providers:
  Anthropic, OpenAI, any OpenAI-compatible endpoint with OpenRouter included, and a local server
  such as Ollama or llama.cpp. Gemini's native API, Azure OpenAI and Bedrock do not work.
  [docs/configuration.md](https://github.com/bc1cindy/oakagent/blob/main/docs/configuration.md#providers)
  shows the settings for each.
- **GitHub rate limits.** A read that hits a rate limit waits it out when the wait is 60 seconds or
  less and fits the deadline. A longer wait, or any write, ends the tick, and the next tick starts
  again. A review cut by a rate limit is not counted as a failure. GitHub's secondary limit counts
  as a rate limit even when it comes as a 403 with quota left.
- **Setup.** With Anthropic as the provider, `oakagent init` offers default models, so one key is
  enough, and it asks nothing with `--yes`. `oakagent mode live` leaves dry mode once
  `sandbox.capsem_image` is set, and `oakagent service install` writes and enables a systemd timer.
- **Measurement.** Feedback on comments, outcomes of changed lines and human labels are recorded,
  and `oakagent research` scores the reviewer against them without posting. The curator marks a
  merged finding with `merged_into`, and a finding cut for the ten-finding limit gets `cause:
  over_budget`; research does not count those as drops, and a merged finding's samples count with
  the finding it was merged into.
- **Optional parts.** The chat and the `research` commands ship in the base package. The core
  imports chat only when `chat.run` is on, and research only when one of its commands runs.
- **Configuration.** One `config.json`, checked strictly. The settings that shape a review make up a
  recipe; after a change to it, a reviewed head waits for a push unless
  `tick.max_recipe_reviews_per_day` allows a new review. `agents.temperatures` sets each
  model's temperature, or none for models that refuse one. Each optional section is switched with
  `run`. An unknown key is refused with an error that names it.

The Python distribution is `oakagent-bot`; the command is `oakagent`.

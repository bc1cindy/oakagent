# Configuration

Settings live in `config.json` in the home, `$OAKAGENT_HOME` or `~/.local/share/oakagent`. Set one
with `oakagent config set KEY VALUE`. `oakagent init` writes the required ones; most homes add only
these:

| Key | Set it to |
|---|---|
| `github.repos` | the repositories to review |
| `github.trusted_authors` | the people whose pull requests are reviewed and who may ask the bot |
| `sandbox.capsem_image` | the image each session's [VM](capsem.md) starts from |
| `egress.allow` | the hosts a session may reach, in place of the default list |
| `ack.run` | `live` to post an ACK on clean pull requests |
| `limits.max_tokens_per_day` | the daily token cap |

The rest of this page lists every key, with its default in parentheses.

Changing a prompt, a model or a setting that shapes a review changes the
[recipe](how-it-works.md#runs-and-the-recipe). Once the home has reviews, `config set` then asks for
`--recipe-ok`.

## Environment variables

- `OAKAGENT_HOME`: the home folder; `--home` overrides it for one command.
- `OAKAGENT_GITHUB_TOKEN`: the GitHub token; it wins over the home's `github-token` file.
- `OAKAGENT_DRY_RUN=1`: forces `mode` `dry`.
- `OAKAGENT_EGRESS_PROXY`: `http://host:port` of an oakagent egress proxy that oakagent's own
  proxies go out through; start it with `python -m oakagent.basis.egress host:port`.
- the variable `agents.provider.api_key_env` names: the model key; it wins over `api_key_file`.

The home's `env` file, `NAME=value` lines, is read on every start.

## The required keys

`oakagent init` writes these, and [config.example.json](../config.example.json) shows them:

```json
{
  "identity": {"login": "reviewer-bot"},
  "github": {"owner": "acme"},
  "models": {"review": "review-model-id", "verify": "verify-model-id"},
  "agents": {
    "provider": {
      "id": "provider",
      "npm": "@ai-sdk/openai-compatible",
      "base_url": "https://models.example.com/v1",
      "api_key_env": "OAKAGENT_MODEL_KEY"
    }
  }
}
```

- `mode` (`dry`): `dry` posts nothing; `live` posts, and needs
  `sandbox.capsem_image`. `oakagent mode live` and `oakagent mode dry` switch it.
- `identity.login` (required): the GitHub account that posts; the token must belong to it.
- `identity.previous_logins` (`[]`): logins this home posted as before; what they said counts as
  said.
- `github.owner` (none): the organization or user whose repositories are reviewed; this or
  `github.repos` is required.
- `models.review` (required): the model ID, without the provider prefix, for every stage the next
  two keys do not name.
- `models.verify` (required): the model ID for `review-verify` and `review-fuzzy`.
- `models.stages` (`{}`): a model per stage, by contract name under
  `src/oakagent/prompts/contracts/`.
- `models.names` (`{}`): display names of model IDs in comment footers.

## Providers

`agents.provider` tells OpenCode how to reach the models. The key proxy forwards only to its
`base_url`, and swaps a key sent as `Authorization: Bearer` or `x-api-key`.

- `agents.provider.id` (`""`): the provider's name in OpenCode.
- `agents.provider.npm` (`""`): the AI SDK package.
- `agents.provider.base_url` (`""`): the API address; https, or http only on a loopback host.
- `agents.provider.api_key_env` (`""`): the environment variable that holds the key.
- `agents.provider.api_key_file` (none): a file that holds the key, relative to the home or
  absolute; used when the variable is unset.
- `agents.provider.options` (`{}`): provider options, such as `headers`. The key proxy
  passes on only a few headers, such as `HTTP-Referer`, `X-Title` and `anthropic-beta`.
- `agents.alternates` (`{}`): more providers by name, each written as `agents.provider` is.

Provider settings:

- **Anthropic** is what `oakagent init` writes by default. Claude Opus 5.6 needs an organization
  with 30-day data retention; without it, set another `models.verify`.
- **OpenAI**: `"npm": "@ai-sdk/openai"`, `"base_url": "https://api.openai.com/v1"`. Models that
  refuse a temperature need `"agents": {"temperatures": {"<model>": null}}`.
- **OpenAI-compatible and OpenRouter**: `"npm": "@ai-sdk/openai-compatible"` with the provider's
  URL. `oakagent connect openrouter` gets an OpenRouter key through the browser and writes this
  provider.
- **A local server** such as Ollama at `http://localhost:11434/v1`. The `api_key_env` variable or
  the `api_key_file` must hold some value. Set the model's window in `agents.context_windows`.

`oakagent secret set model-key < key.txt` stores the key in the home.

## The GitHub token

The token must belong to `identity.login`, which can be your own account.

A fine-grained token needs access to the reviewed repositories and these permissions:

| Permission | Access | What it is for |
|---|---|---|
| Metadata | read | listing the repositories |
| Contents | read | cloning and reading commits |
| Pull requests | read and write | reading pull requests and posting reviews and replies |
| Issues | read and write | for `chat`, and for `mentions` and `fix` on issues |
| Discussions | read and write | only for `chat.categories` and `opening` |

A classic token needs `public_repo`, or `repo` for private repositories. `oakagent connect github`
opens GitHub's page with these permissions filled in, saves the token and checks it.

## Pull requests and authors

- `github.repos` (`[]`): review only these repositories, as `owner/name`; with `github.owner` set
  they must be its own.
- `github.api` (`https://api.github.com`): the API root; for GitHub Enterprise Server,
  `https://<host>/api/v3`. Git and the links in posts use the same host, which
  `sandbox.private_egress` and `egress.allow` must then name.
- `github.review_associations` (`["OWNER", "MEMBER"]`): author associations whose pull requests are
  queued. `COLLABORATOR` would include read and triage roles.
- `github.trusted_authors` (`[]`): more logins whose pull requests are queued. They are also the
  only people `conversations`, `chat` and `fix` act for: with the default, those three answer
  nobody, the owner included.
- `github.vouch_file` (`.github/VOUCHED`): a file on each repository's default branch listing more
  logins to queue, one per line; `""` reads none.
- `github.skip_authors` (`[]`): logins never queued.
- `github.skip_prs` (`[]`): pull requests left out, as `owner/name#N`.
- `github.skip_private` (`true`): leave private repositories out, except `github.private_repos`.
- `github.private_repos` (`[]`): private repositories reviewed anyway.
- `github.skip_drafts` (`false`): leave drafts out.
- `github.no_post_authors` (`[]`): logins whose pull requests are reviewed but never posted to,
  and whose messages get no reply.
- `github.context_repos` (`[]`): repositories added to every review's context; a private one only to
  reviews of private repositories.
- `github.context_refs` (`{}`): the branch to read a context repository at, by `owner/name`.
- `github.updated_within_days` (none): queue only pull requests updated within this many days.

Other authors' pull requests are reviewed only with `oakagent run-one --force <repo> <pr>`.

## Agents and the sandbox

- `agents.runtime` (`opencode`): the agent runtime, only `opencode`.
- `agents.binary` (`opencode`): the OpenCode executable.
- `agents.tool_paths` (`[]`): folders put first on each agent's `PATH`, such as `~/.cargo/bin`.
  Each must exist on the host and in the VM image.
- `agents.retries` (1): 0 or 1 retries of a session, in a fresh folder.
- `agents.timeout_secs` (3600): the limit for one agent session.
- `agents.decision_timeout_secs` (1800): the shorter limit for stages that weigh candidates.
- `agents.hang_secs` (900): stop an agent that has logged nothing and got nothing from the
  model for this long; 0 never does.
- `agents.context_windows` (`{}`): each model's context window in tokens; 262144 for a model not
  listed.
- `agents.temperatures` (`{}`): each model's temperature; `null` sends none. A model a Codex check
  runs takes none.
- `sandbox.hidden` (`[]`): more folders agents must not see.
- `sandbox.private_egress` (`crates.io`, `index.crates.io`, `static.crates.io`, `github.com`,
  `codeload.github.com`): the only hosts reached when fetching crates for a session holding private
  data.
- `sandbox.vm_memory_mb` (2048): memory of each VM, at least 512, rounded up to a whole GB.
- `sandbox.vm_cpus` (2): processors of each VM.
- `sandbox.vm_disk_mb` (8192): the volume that carries a session's writes, at least 256.
- `sandbox.capsem_image` (`""`): the VM image; no session runs without one.
- `sandbox.capsem_router` (`/run/boxrouter/ctl.sock`): the box router's control socket.
- `sandbox.capsem_router_port` (80): the box router's port.
- `sandbox.capsem_home` (`""`): the Capsem home of the user that runs it.
- `sandbox.capsem_registry_ca` (`""`): the CA of a private image registry.
- `sandbox.capsem_provided` (`[]`): host paths the image holds at the same place, never synced.

[capsem.md](capsem.md) sets up the VM.

## Network

- `egress.allow` (the list below): the only hosts a session over public code reaches. The crate
  fetch before such a session, which runs no model, reaches every public host all the same.
- `egress.stages` (`{}`): a list in place of `egress.allow` for one stage, or for `commands`.

Each entry is an exact host name, on port 443, or `host:port`. A subdomain needs its own entry. A
session holding private data reaches no host whatever `egress` says, nor does a Codex check, and a
Claude check reaches only `crosscheck.claude_hosts`. A list you set replaces the default:

```json
"egress": {
  "allow": [
    "github.com", "api.github.com", "codeload.github.com", "raw.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "crates.io", "index.crates.io", "static.crates.io", "static.rust-lang.org", "docs.rs",
    "pypi.org", "files.pythonhosted.org", "registry.npmjs.org",
    "proxy.golang.org", "sum.golang.org", "cache.nixos.org"
  ]
}
```

Each host refused to a session is recorded with `"allowed": false` in `attempt-N.egress.jsonl` in
the stage folder of a run.

## How much each tick does

- `tick.interval_secs` (900): time from the end of a tick to the next, which starts at once
  while reviews wait; `oakagent daemon --interval` overrides it. Run
  `oakagent service install` again after a change, since the service keeps the time it was given.
- `tick.max_prs` (5): pull requests reviewed per tick.
- `tick.max_posts` (5): reviews posted per tick.
- `tick.max_findings` (15): findings posted per tick.
- `tick.max_recipe_reviews_per_day` (0): heads reviewed again under a new recipe in any 24 hours; 0
  waits for a push.
- `tick.settle_minutes` (0): minutes a new head must stand before it is reviewed;
  `oakagent review-pr` ignores it.
- `tick.review_concurrency` (1): pull requests reviewed at the same time.
- `tick.review_cap_secs` (6000): the limit for one review, or the end of the `tick.run_timeout_secs`
  window when that is later.
- `tick.run_timeout_secs` (3600): the window in which reviews may start.
- `tick.after_reviews_secs` (900): the least time left for the checks after the reviews, from
  when the reviews end.
- `tick.queue_refresh_secs` (0): list open pull requests again during the tick this often, 0 or at
  least 60.
- `tick.converse_secs` (300): answer mentions and conversations again during the tick this often, 0
  or at least 60.
- `tick.skip_heads_reviewed_elsewhere` (`false`): skip a head another instance already reviewed
  under the same login.
- `review.samples` (2): independent samples per commit.
- `review.max_commits_per_pr` (6): the most recent commits reviewed.
- `review.agent_concurrency` (2): agents running at once within a review, and the VMs
  running at once in the whole home.
- `review.rebase_gate` (`true`): run the history check.
- `review.challenger` (`false`): run the challenger after the curator.
- `review.max_findings_per_review` (10): findings one posted review carries, 1 to 10.
- `review.max_findings_per_pr` (none): findings one pull request gets across all heads, 1 to 20.
- `review.coverage` (`false`): review the rest of a cut pull request's changes in later ticks.
- `review.coverage_chunk_files` (10): files per coverage chunk.
- `review.coverage_chunks` (1): coverage chunks reviewed at once.
- `review.coverage_max_findings_per_pr` (none): with coverage on, the per pull request cap in place
  of `review.max_findings_per_pr`, 1 to 20.
- `review.rewrite_wording` (`true`): reword a confirmed finding dropped only for its wording
  or a wrong number.
- `review.retitle` (`false`): retitle a finding whose title the verifier finds unclear.
- `review.show_failing_tests` (`false`): add the failing test behind a finding to its comment.
- `review.show_citations` (`false`): add the quoted wording a finding rests on to its comment.
- `review.ocr` (`true`): OCR hints, when the `ocr` command is installed.
- `review.private_references` (`false`): let the stages after the samples read private corpora; a
  copied passage is held back, but a paraphrase can be posted.
- `review.team_corpus` (none): the corpus of team notes; see [Corpora](#corpora).
- `review.refuted_memory` (`false`): skip a candidate refuted at an earlier head while its file is
  unchanged.
- `review.gap_rounds` (0): 1 runs one more sample on the areas a sample could not fully check.
- `review.entry_points` (`ENTRY_POINTS` in `src/oakagent/config.py`): path patterns of files that
  run code; the harness runs no test of a pull request that changes one, unless `ackloop.run` is
  `live`.
- `review.hidden_code_exclude` (`HIDDEN_CODE_EXCLUDE` in `src/oakagent/config.py`): files the
  hidden-code rules on blobs, long lines and binary files leave out.
- `runners.cargo_jobs` (2): build jobs per Rust build.
- `runners.proof_secs` (1800): time to run one reproducing test on the commit, and again on its
  parent.
- `runners.repos` (`{}`): a repository's own test command, by repository pattern; see below.
- `limits.max_process_mb` (4096): stop any process past this. This and the next three weigh
  processes on the host; `sandbox.vm_memory_mb` bounds what runs in the VM.
- `limits.max_agent_mb` (`limits.max_process_mb`): stop an agent's own process past this.
- `limits.max_stage_mb` (6144): the memory of a stage's processes together, with an
  estimate of what their sockets, pipes and shared mappings hold.
- `limits.shed_below_memory_pct` (10): below this free memory, stop the largest process of any
  stage, unless none holds 64 MB.
- `limits.min_free_memory_pct` (25): review pull requests at the same time only while this much
  memory is free.
- `limits.min_free_gb` (5): below this free disk, upkeep cleans harder, down to each session's log,
  result and other records, and while still below no review starts; 0 turns it off.
- `limits.max_session_requests` (2500): model requests the key proxy relays for one session.
- `limits.max_tokens_per_day` (0): model work starts only while the last 24 hours' tokens leave room
  under this; 0 is no cap, and `oakagent init` writes 20000000. Work under way runs to its end, so a
  day can pass the cap. `oakagent run-one` ignores it.
- `limits.nix_gc_below_gb` (0): run `nix store gc` on the host below this free disk; 0 is off.
- `limits.nix_gc_target_gb` (30): the free space that collection frees up to.
- `limits.keep_closed_days` (30): forget a pull request not seen open for this many days; 0 or at
  least 7.
- `limits.keep_runs_per_pr` (3): run folders each pull request keeps, besides those its records
  need.

`oakagent status` reports the day's tokens and low disk.

`runners.repos` maps an `owner/name` pattern to a command; the first match wins over the built-in
runners. Each command takes:

- `test` (required): runs one test, with `{test}` for its name; never a shell.
- `ran` (required): a regular expression, with `{test}`, that the output matches only when that test
  ran.
- `build` (`""`): a command that must succeed first.
- `failed` (`[1]`): exit statuses, 1 to 255, that mean the test failed.
- `fence` (`""`): the language the test is shown in.
- `files` (`[]`): patterns of files a reproducing test may add lines to.

## Optional stages

Each check has a `run` key: `off`, `dry` (records, posts nothing) or `live`. What `description`
finds is posted in the `ACK`, so it needs `ack.run` `live`. What `commit_messages` and `decisions`
find holds the `ACK`, so they need `ack.run` `dry` or `live`.

- `ack.run` (`off`): an `ACK` comment on a clean, quiet head.
- `ack.quiet_hours` (12): hours a head stays unchanged before its `ACK`.
- `ack.per_tick` (3): `ACK`s per tick.
- `ack.per_day` (3): `ACK`s in any 24 hours, at least 1.
- `ackloop.run` (`off`): give a held head a next step of its own; `oakagent replay-holds` shows what
  `live` would decide.
- `ackloop.check_secs` (900): the limit on each cargo command that checks a dismissed finding, at
  least 10.
- `ackloop.post_notes` (`false`): post a real but unreachable finding as a note.
- `followup.resolve` (`off`): resolve the bot's own threads once the code shows them fixed, or
  once they are fixed or answered and the author reacts with 👀.
- `followup.resolve_settled` (`off`): with `followup.resolve` on, also recheck and resolve threads
  settled by the code or by others.
- `followup.reviewers_resolve` (`false`): list other people's answered threads in the `ACK` for them
  to resolve.
- `followup.sweep` (0): pull requests per tick whose threads are read outside the `ACK`; needs
  `ack.run` and `followup.resolve` on.
- `followup.max_rounds` (2): replies in the thread of a finding that stood the check of its ground.
- `outcomes.run` (`off`): read what became of earlier comments; `oakagent research read-outcomes`
  reads the rest. It also reads whether the code a pull request merged fixes each comment.
- `outcomes.per_tick` (10): comments each of the two readings takes per tick, at least 1.
- `mentions.run` (`off`): record mentions of the bot; `chat` and `fix` need it for issues, and
  `conversations` and `fix` for mentions on pull requests.
- `typos.run` (`off`): one list of writing mistakes per pull request.
- `typos.repos` (`[]`): repository patterns checked.
- `typos.per_tick` (3): pull requests checked per tick.
- `typos.max_lines` (350): added lines read per pull request.
- `docs.run` (`off`): doc comments a reader would ask to fix, with rewrites; Rust only.
- `docs.repos` (`[]`): repository patterns checked.
- `docs.per_tick` (3): pull requests checked per tick.
- `docs.max_blocks` (60): added doc blocks read per pull request.
- `docs.max_items` (5): doc blocks shown per pull request.
- `description.run` (`off`): statements in the description the head no longer matches.
- `description.repos` (`["*"]`): repository patterns checked.
- `description.per_tick` (3): pull requests checked per tick.
- `commit_messages.run` (`off`): statements in a commit message its own change makes false.
- `commit_messages.repos` (`["*"]`): repository patterns checked.
- `commit_messages.per_tick` (6): commits checked per tick.
- `decisions.run` (`off`): contradictions of the decision records in force at the base.
- `decisions.repos` (`["*"]`): repository patterns checked.
- `decisions.per_tick` (3): pull requests checked per tick.
- `decisions.paths` (`docs/adr/*.md`, `docs/adrs/*.md`, `docs/decisions/*.md`, `doc/adr/*.md`,
  `adr/*.md`, `decisions/*.md`): globs of decision records; a list replaces them, and `*` never
  crosses `/`.
- `conversations.run` (`off`): replies to `github.trusted_authors` in the bot's threads and where
  they mention it on a pull request.
- `conversations.per_tick` (3): replies written per pass: one at the start of a tick, then one every
  `tick.converse_secs` while its reviews run.
- `conversations.per_week` (5): replies posted in any seven days.
- `conversations.max_age_days` (30): messages older than this are not read.
- `conversations.fresh_hours` (72): a reply to a message older than this is recorded, never posted;
  one past `per_week` waits until then.
- `conversations.experiments` (`off`): `on` lets a reply rest on commands run in the VM; needs
  `sandbox.capsem_image`.
- `conversations.max_experiments` (2): experiments one reply may run.
- `conversations.experiment_secs` (300): the limit on one experiment, at least 10.

### Chat and Discussions

`chat` answers only `github.trusted_authors`, and posts only when `chat.run` is `live` and the run
is live.

- `chat.run` (`off`): answer mentions of the bot in issues and Discussions.
- `chat.per_tick` (3): replies per tick.
- `chat.per_person_day` (10): replies to one person per day.
- `chat.max_age_days` (7): mentions older than this are not answered.
- `chat.sources` (`[]`): `owner/name` repositories whose default-branch tree a reply may cite.
- `chat.categories` (`[]`): Discussion categories read.
- `chat.web` (`false`): search and cite web pages to answer in public repositories. The two chat
  sessions then reach every public host, whatever `egress` says.
- `chat.modes` (`{}`): command words, each `{"model": ..., "runtime": ...}`; `runtime` names an
  `agents.alternates` entry.
- `chat.verify_mode` (none): a key of `chat.modes` whose model verifies answers written in the
  default mode.
- `opening.run` (`dry`): the Discussion `oakagent open-discussion <name> --title "..." --body FILE`
  opens.
- `opening.repo` (`""`): the `owner/name` repository it opens in.
- `opening.category` (`"General"`): the Discussion category it opens in.

### Fix

`oakagent fix` makes a change that someone in `github.trusted_authors` asks for with `@<bot> fix`.
It needs Codex or Claude, installed and signed in, to judge each fix. On a pull request a live fix
opened, any comment of a trusted person that asks for a change is enough, and it also acts on the
bot's own reviews, three at most without a word from a trusted person.

The token must let the account fork the repository and push to the fork: a classic token with
`public_repo` (`repo` for private repositories), and `workflow` to change workflow files. When
GitHub refuses the fork or the push, the reply carries the change as a patch.

- `fix.run` (`off`): `dry` records each outcome; `live` pushes from the bot's fork.
- `fix.per_tick` (1): requests made per `oakagent fix`.
- `fix.stall_rounds` (3): rounds without progress before a run starts again.
- `fix.max_rounds` (20): rounds at most, at least `fix.stall_rounds`.
- `fix.retry_hours` (0): hours before a request that reached `fix.max_rounds` goes on for as many
  rounds more. After three tries the bot says that it gave up; asking again starts over.
- `fix.max_patch_lines` (400): changed lines a change may have.
- `fix.check_secs` (1800): the limit on each build, lint or test command.
- `fix.run_timeout_secs` (`tick.run_timeout_secs`): the limit on one fix run.
- `fix.checks` (`{}`): commands a change must not break, by repository pattern; the test runner's by
  default. The steps of the repository's CI workflows that can run here are checked too. A command
  that failed before the change does not count against it.
- `fix.detect` (none): the model that decides which messages ask for a change.
- `fix.request` (none): the model that writes the request.
- `fix.request_check` (none): the model that checks the request; not `fix.request`'s.
- `fix.generate` (none): the model that writes the change.
- `fix.judges` (`[]`): judges, each on a model other than `fix.generate`'s; `runtime` `codex` is
  allowed.
- `fix.adversary` (none): a judge that hunts for defects.
- `fix.judge_fallback` (none): the judge used when another's reply is cut off or refused twice; not
  on Codex.

Each `fix` model is `{"model": ..., "runtime": ...}`; unset, the default model runs it. Two differ:
without `fix.adversary` no adversary runs, and without `fix.judge_fallback` the first of
`fix.judges` not on Codex stands in.

### Second opinions

- `models.checkers` (none): ordered second opinions, each `{"runtime": ..., "model": ...}`;
  `runtime` is `codex`, `claude`, an `agents.alternates` entry, or unset for the main provider.
- `models.crosscheck` (none): the Codex model, without `models.checkers`.
- `models.crosscheck_reasoning` (`high`): the reasoning effort of a Codex crosscheck.
- `models.crosscheck_fallback` (`claude`): `claude` or `none`.
- `models.crosscheck_fallback_model` (none): the Claude fallback's model.
- `crosscheck.timeout_secs` (900): the limit on one crosscheck session.
- `crosscheck.codex_auth_file` (`codex/auth.json`): the Codex login, in the home; sign in with
  `CODEX_HOME=<home>/codex codex login`. oakagent renews it, so share it with no other Codex.
- `crosscheck.claude_token_file` (none): the Claude token file; `oakagent secret set claude-token`
  writes it.
- `crosscheck.claude_hosts` (`api.anthropic.com`): the hosts a Claude check reaches.

`models.checkers` with `models.crosscheck` or `models.crosscheck_fallback_model` is an error, and so
is an entry of `models.checkers` with the verifier's model. Without `models.checkers`, Codex is
tried first, then Claude, then the main provider when its model is not the verifier's.

## Prompts

`prompts.dir` (default none) names a folder whose files replace the shipped stage prompts, named as
in `src/oakagent/prompts/`. A relative path is read from the home. Editing the prompt of
a review stage or a language guide changes the recipe.

## Context for the reviewer

From the simplest to the most detailed:

| To give it | Do this | Read by |
|---|---|---|
| the repository's rules | keep an `AGENTS.md` in any folder, or at the root a `REVIEW.md`, `CONTRIBUTING.md` or `.github/copilot-instructions.md` | the samples |
| other repositories, such as a specification | list them in [`github.context_repos`](#pull-requests-and-authors) | the samples, the curator and the challenger |
| notes kept in the repository | add `.oakagent/corpora/<name>/` ([below](#corpora)) | the stages you name |
| notes kept on this machine | set `corpora` ([below](#corpora)) | the stages you name |

The files of the reviewed repository are read from the pull request's base, so an author cannot
change the rules of their own review.

The samples also read hints on where to look from [Open Code Review](capsem.md#optional-tools), when
its `ocr` command is installed. A hint is never evidence of a bug.

## Corpora

`corpora` gives agents local material beyond the code, such as a style guide or a record of
decisions. It maps a name to:

- `source` (required): a local file or folder.
- `description` (required): one line the agents see before they open it.
- `repos` (required): `owner/name` patterns it applies to.
- `stages` (`review-curate`, `review-challenge` when private; those and `review-verify` when
  public): the stages that receive it.
- `skill` (none): a file that tells agents how to read the source.
- `public` (`false`): a public corpus may be quoted in a comment; a private one never is.
- `when_files` (`[]`): file patterns the reviewed tree must match at least once.
- `enabled` (`true`): `false` gives the corpus to no stage.

A private corpus reaches a review only with `review.private_references` on. It may go only to
`review-curate`, `review-challenge` and `review-verify`; a public one also to `review-commit`,
`review-fuzzy` and `followup-threads`. A session given a private corpus reaches no host
([SECURITY.md](../SECURITY.md#how-sessions-are-confined)). A repository can keep its own corpora
under `.oakagent/corpora/<name>/`, read from the pull request's base; there `public` defaults to
`true`.

```json
"corpora": {
  "team": {
    "source": "~/corpora/team/",
    "description": "how the team answered earlier comments of the bot",
    "stages": ["review-verify"],
    "repos": ["acme/*"],
    "public": true
  }
}
```

In a repository, the same corpus is a folder whose text files are under `source/`, with an optional
`SKILL.md` and a `corpus.json`, which takes `description`, `stages`, `public` and `when_files`:

```json
{ "description": "how this project handles errors", "stages": ["review-verify"] }
```

`oakagent team-export ~/corpora/team --before YYYY-MM-DD` fills the `team` folder from the home's
harvested feedback. `review.team_corpus` names that corpus, whose `stages` must be exactly
`["review-verify"]`. Once it is set, dropping a finding on the strength of team notes needs at least
three notes from at least two people other than the pull request's author.

## Questions and measurement

- `ask.people` (`{}`): maintainers whose answers to a question count, as a name mapped to their
  logins, which share one `ask.per_week`. A review may ask anyone in the pull request's
  conversation.
- `ask.per_week` (3): questions each person may get in a week.
- `metrics.exclude_prs` (`[]`): pull requests, as `owner/name#N`, used to tune the prompts;
  measurements leave them out ([research.md](research.md)).
- `signature.footer` (`oakagent · automated`): the line that ends every comment.

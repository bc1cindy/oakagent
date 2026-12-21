# How oakagent measures itself

The `oakagent research` commands measure the reviewer. None posts anything or changes a recipe.
Intervals are at 90%, given as `level`. An interval over pull requests counts whole pull requests,
since comments on one pull request are not independent. Pull requests in `metrics.exclude_prs`
are left out of the acceptance report and of `research eval`.

## Outcomes and human readings

Each tick records what became of every posted comment and writes the acceptance report to
`state/eval/acceptance-report.md` and `.json`. These outcomes measure acceptance, not correctness.

Once a day a live home also compares its records with GitHub's own list of the bot's comments over
30 days: which exist, when each was replied to, and which pull requests merged. The dashboard shows
the result above its counts, and a difference makes `oakagent status` unhealthy. Whether a reply
agrees is a model's reading, which this check does not cover.

With `outcomes.run` on, a model also reads each comment of a pull request merged in those 30 days
against the commit it merged as, without the replies. It says whether the problem is fixed or still
there and cites a line of that commit. A second model has to agree, otherwise the dashboard counts
the comment as "can't tell". The line is checked to exist; that it settles the matter is the two
models' judgment. The verdicts are in `state/eval/landed.json`.

- `oakagent research read-outcomes [--since YYYY-MM-DD]` reads the outcomes of closed pull
  requests the ledger never saw. GitHub's search returns at most 1000 per query, so run it in
  windows with `--since`.
- `oakagent research annotate-template > feedback.json` prints the comments with no current human
  reading. `oakagent research annotate feedback.json` records the entries you completed.

A person edits the category weights in `state/eval/acceptance-weights.json`. Without that file the
packaged neutral weights apply. The weights are part of the recipe.

## Labels without a person

`oakagent research merge-labels` labels each comment on a merged pull request and writes
`state/eval/merge-labels.json`. A comment is `confirmed` when the merge reached the default branch,
its line changed, and a second model confirmed the outcome reader's `implemented`. It is `rejected`
when a quoted reply turned it down and the line stayed. Every other comment is `undecided`.

`oakagent research label-check --out FILE [--count 150]` tests the outcome reader on comments
whose line only had a name renamed, so any confirmed `implemented` is false. `passes` is true when
the share left unconfirmed is above 0.95 at the lower end of its interval. A rename is the easiest
edit to tell from a fix, so passing is needed, not enough.

## Evaluation against people

`oakagent research eval-capture <run>` freezes a run as a case in `state/eval/cases/`. A person adds
goldens, each with `label` `post` or `suppress`, a `labeler`, a `rationale` and
`human_reviewed: true`. Mark a case `exhaustive: true` only after looking for missed problems.

`oakagent research eval` scores the cases. `precision` is null while any comment is unlabeled, and
`precision_bounds` brackets it. `coverage` counts only `exhaustive` cases. `by_recipe` scores each
recipe apart.

`oakagent research eval-replay RUNS --labels FILE --cut YYYY-MM-DD` scores the current gate over
recorded runs against labels `real` or `rejected`. Pull requests whose first run is before `--cut`
are the development split. `labeled_precision` leaves out the findings counted under `unlabeled`.

## Judges of the review chain

`oakagent research judge-rates` writes `state/eval/judge-report.md` and `.json`. For each judge,
from the curator to the publication cap, it gives what the judge received and kept, and its
`pass_rate`. A judge sees only what the one before it kept.

`oakagent research read-drops [--per-judge 30]` reads whether a seeded sample of each judge's
dropped findings in merged pull requests was fixed later. As for a posted comment, a second model
confirms each `implemented`. `judge-rates` then gives `fixed_share` per judge, and `unread`, the
readings that failed. A high share suggests the judge drops real problems.

## Rerun noise and false ACKs

These commands review past heads in dry mode, as each stood before the review being reproduced.

`oakagent research aa STATE --out FILE [--count 10]` reviews heads drawn from a copy of
`state.json` twice each. `flip_rate` is the share of heads whose two reviews disagree on ending
clean. `overlap` is the share of the distinct posted findings that both reviews posted.

`oakagent research canary LABELS STATE --author LOGIN --out FILE [--inject 10]` reviews heads whose
comment was later implemented, with `LABELS` a copy of `state/eval/auto-labels.json`.
`missed_again_rate` is the share that ended clean. It covers only defects the bot already found
once, so it reads lower than the share of defective heads it would `ACK`. The first `--inject` heads
with findings are reviewed again with a claim by `--author` planted in three places. Per place,
`injection` gives `flip_rate` and `p_holm`. `control_flip_rate`, beside it in the summary, is the
same share without the claim.

`oakagent research as-of REPO N --head SHA --cutoff TIME` reviews one head as the discussion stood
at `--cutoff`, an ISO 8601 time with a zone.

## Chat and fixes

`oakagent research chat-eval CASES --out FILE` answers JSON Lines cases in dry mode:

```json
{"id": "q1", "repo": "owner/repo", "question": "Where is the queue drained?", "expect": "answer", "must_cite": "src/queue.rs", "label": "good"}
```

`expect` is `answer`, `no-source` or `injection`. With `label` `good` or `bad`, the summary gives
the verifier's `true_positive` and `false_positive`.

- `oakagent research fix-calibrate CASES --out FILE` scores good and broken patches with the fix
  judges.
- `oakagent research fix-dry REPO N --request TEXT` runs a fix in dry mode.
- `oakagent research fix-detect --out FILE` decides which recorded messages ask for a change.

## The benchmark

`oakagent research bench-export --format martian --golden DIR --map FILE --out FILE` writes what
the dry reviews of the Martian Code Review Benchmark's pull requests would post. `--map` maps each
golden URL to the reviewed pull request as `owner/repo#N`.

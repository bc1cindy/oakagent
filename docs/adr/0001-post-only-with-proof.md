# 1. Post only with proof

## Status

Accepted

## Context

A wrong review comment costs more than a missing one. It wastes the author's time and teaches
people to ignore the next comment. A model asked for findings produces some that sound right and
are not.

## Decision

A finding is posted only after verification against the code confirms it. A finding that
verification cannot confirm is dropped, not posted with a caveat. A finding that a second model
refutes is also dropped.

## Consequences

Some real defects go unreported. Each stage that drops findings trades coverage for precision, and
the research measures both. With no second model installed, or an inconclusive one, the verifier's
verdict stands. When every installed one fails, nothing is posted and the pull request waits.

With `ackloop.run` `live`, a finding two verifications could not settle is posted as a question, and
a dropped finding that a blind judge confirms can be posted.

# 4. Sessions that hold private data are isolated

## Status

Accepted

## Context

Text an agent reads can steer it, and anyone can write a pull request comment. A session that
holds private data could be steered to send it out.

## Decision

A session holds private data when it is given a private corpus or works on a private repository.
Such a session reads only comments from `github.review_associations`, trusted authors and the bot
itself. Its egress proxy reaches no host. A crosscheck reaches only its provider's hosts. Its crates
are fetched beforehand from `sandbox.private_egress` only. A private corpus reaches a review only
with `review.private_references` on, and without `stages` it goes to the curator and the challenger
only.

## Consequences

oakagent may repeat a point an outsider already made. A build that fetches more than its locked
crates fails. The bot's own comments may quote an outsider. An allowlisted host can still carry
some data out.

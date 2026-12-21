# 3. Decision records are read at the base

## Status

Accepted

## Context

The decisions check holds a pull request against the records a repository has accepted. Read from
the head, a record could be changed in the same pull request to excuse the change.

## Decision

Decision records are read at the base commit. A claim is dropped when the pull request deletes or
renames its record, or changes the record's status or decision text. A record never excuses a
demonstrated defect. A confirmed contradiction is an open point that holds the ACK.

## Consequences

Changing a decision takes its own pull request. A contradiction is a point for a person to settle,
not a claim that the code is wrong.

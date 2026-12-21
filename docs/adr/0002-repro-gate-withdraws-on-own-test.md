# 2. The reproduction gate runs the test itself

## Status

Accepted

## Context

A reviewing sample may write a failing test. A confused or prompt-injected agent can log a
failure no test produced.

## Decision

The patch may only add lines to its runner's test files, never to build or test configuration. A
patch with a control, format or bidirectional character is refused. The harness runs the test
itself on a fresh copy of the commit, with no model in the session. It reads a built-in runner's
own report. A test that fails on the commit runs again on the parent commit. A test that passes on
the commit withdraws its finding. The agent's log of its own runs is never read.

## Consequences

Each proven finding costs up to two builds. When the commit changes how its tests run, a passing
test does not withdraw the finding.

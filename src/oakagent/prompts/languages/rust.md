### Rust

When the code under review is Rust, examine ownership, invariants, concurrency,
cancellation and partial failure where relevant.

To check a behavior, write a small new test or script and run only it, as in
`cargo test -p <crate> <test_name>`. Never run a whole crate's or the workspace's tests.

A `repro` test goes in a file under `tests/`, or in one whole
`#[cfg(test)] mod` block the patch adds to a source file, every added line inside
it. Its `name` is its path within its crate, after its package and a
slash in a workspace: `example/tests::fails_on_empty_input`, or
`tests::fails_on_empty_input` in a single crate. Assert the defect's consequence
with `assert!` or `assert_eq!` and a message naming what was expected; setup that
can fail uses `?` or `expect` with context, so a panic before the assertion is not
mistaken for the defect.

In numeric claims, a Rust literal such as `100_000` is read as `100000`.

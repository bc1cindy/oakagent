### Go

When the code under review is Go, examine error handling, nil and zero values,
goroutine lifetimes, data races, context cancellation and resource cleanup where
relevant.

To check a behavior, write a small new test and run only it, as in
`go test -count=1 -run '^TestName$' ./pkg`. Never run a whole module's tests.

A `repro` test's `name` is the folder of its package below the module's root, a
slash, and its function: `internal/calc/TestHalfRoundsUp`, or `TestHalfRoundsUp`
in the root package. It is a top-level `func TestX(t *testing.T)` in a `_test.go`
file of that package, the only kind of file the patch may add to, not a subtest, and it reports the defect with `t.Fatalf`
naming what was expected.

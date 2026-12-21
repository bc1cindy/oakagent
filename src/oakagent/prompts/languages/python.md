### Python

When the code under review is Python, examine exceptions and their handling,
`None`, mutable defaults, resource cleanup, async cancellation and typing
contracts where relevant.

To check a behavior, write a small new test and run only it, as in
`python -m pytest -q tests/test_example.py::test_name`. Never run the whole suite.

A `repro` test's `name` is its pytest node ID from the repository's root:
`tests/test_calc.py::test_half_rounds_up`, or
`tests/test_calc.py::TestCalc::test_half_rounds_up` in a class, with no
parameters. It goes in a `test_*.py` or `*_test.py` file, or one under `tests/`, never in
`conftest.py` or `__init__.py`. It is run with pytest, in the environment `uv.lock` pins when there
is one. Assert the consequence with a plain `assert` whose message names what was
expected.

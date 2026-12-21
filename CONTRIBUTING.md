# Contributing

## Setup

`uv sync --extra dev` installs the locked tools. The tests need Linux, but not Capsem: a stand-in
takes its place.

## Checks

```sh
uv run ruff format --check
uv run ruff check
uv run pyright
uv run pytest -q
```

CI runs these for each pull request and each push to `main` or `develop`. On a pull request, it also
runs the formatter, the linter and pyright on each commit that changes Python. Started by hand from
the Actions tab, it checks the dashboard on macOS.

`desktop/` is the oakdash dashboard, a separate Rust workspace. Run its checks from that folder:

```sh
cd desktop
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
```
`nix flake check` does not run it.

## Commits

- One logical change per commit.
- The title is imperative, at most 50 characters, with no final period.
- A title prefix names the component changed (`review:`, `publish:`), never a kind of change. Do
  not use `feat:`. Use `fix:` only for a change to the `fix` package.
- The body, when there is one, says why the change is made and why this way.
- Address review comments by amending the commit they concern, not with fixup commits.
- The prompts of the review's stages with their contracts, the language guides, the generator's
  `VERSION`, the approved weights and every configuration key outside `OPERATIONAL_KEYS`, except the
  models of other stages, make up the recipe. After a change to the recipe, earlier reviews no
  longer count and open pull requests wait for a push or `tick.max_recipe_reviews_per_day`. Say so
  in the commit body. Group such changes so one deployment carries them all.

## Decisions and security

Design decisions are in [docs/adr](docs/adr). [docs/releasing.md](docs/releasing.md) is the
release checklist. Report a vulnerability as [SECURITY.md](SECURITY.md) describes, not in a public
issue.

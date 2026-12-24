# Releasing

A release is a tag `vX.Y.Z` on `main` and the `oakagent-bot` distribution on PyPI. Pushing the tag
starts everything, so finish the first two sections before it. The commands below release 0.1.0;
write your version in its place.

## Once, before the first release

1. On GitHub, open Settings, Environments, and make an environment named `pypi`. Under Deployment
   protection rules, turn on Required reviewers, add yourself, and save. Leave Prevent self-review
   off if you release alone. Without this environment, GitHub makes one with no reviewer and the
   upload waits for nobody.
2. On pypi.org, sign in, open Publishing in your account's settings, and add a pending publisher
   for GitHub: project `oakagent-bot`, owner `bc1cindy`, repository `oakagent`, workflow
   `release.yml`, environment `pypi`. Without it, PyPI refuses the upload. The first upload makes
   the project and the publisher stays with it.
3. On GitHub, turn on private vulnerability reporting, under Settings, Advanced Security.

## Before each tag

1. Write the version in `pyproject.toml`, `src/oakagent/__init__.py`, `nix/package.nix`,
   `desktop/Cargo.toml` and `tests/test_package.py`.
2. Update both lock files, `uv.lock` and `desktop/Cargo.lock`:

   ```sh
   uv lock
   cargo update --workspace --manifest-path desktop/Cargo.toml
   ```

3. Check that the links of README.md are full URLs on `main`. PyPI shows README.md, where a relative
   link breaks.
4. Check that the default model ids in `ANTHROPIC_MODELS` (`src/oakagent/setup/wizard.py`) still
   exist; `oakagent init` writes them for Anthropic.
5. Commit and push the branch by name. When `desktop/` changed since the last release, also start
   the dashboard's checks on macOS, which a push does not:

   ```sh
   git push origin main
   gh workflow run ci.yml --ref main
   ```

6. Wait until every run is green: `gh run list --workflow ci.yml --branch main`.

## The tag

Tag the commit those runs checked, and push the tag by name. The tag's message becomes the release's
notes:

```sh
git switch main
git tag -a v0.1.0 -m "First release"
git push origin v0.1.0
```

The tag starts `release.yml`. It stops when the tag differs from the version in `pyproject.toml` or
`desktop/Cargo.toml`, when the tag has no message, or when the checks of `ci.yml` fail. It then
attaches the dashboard's Linux packages to a draft release and waits at the `pypi` job. Open the run
under Actions, choose Review deployments, and approve `pypi`. It uploads to PyPI with trusted
publishing, then makes the release public. The macOS packages are attached when GitHub has a machine
to build them, before or after that.

Then check the package in a fresh environment:

```sh
uvx --python '>=3.13.4,<3.14' --from oakagent-bot==0.1.0 oakagent --help
```

## When a run fails

For a passing fault, such as a lost connection, run the failed jobs again: `gh run rerun RUN
--failed`. GitHub cancels the `macos` job when it finds no machine; the same command runs it again.
For a fault in the code before the upload to PyPI, fix it on `main`, delete the tag here and on
GitHub, and start again from "Before each tag":

```sh
git tag -d v0.1.0
git push origin --delete v0.1.0
```

PyPI never takes a version twice, so after the upload a fix needs a new version.

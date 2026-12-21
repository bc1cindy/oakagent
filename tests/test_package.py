import importlib.resources
import re
from pathlib import Path

import oakagent
from oakagent.memory import decisions


def test_version() -> None:
    assert oakagent.__version__ == "0.1.0"


ROOT = Path(__file__).resolve().parent.parent
USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)(.*)$", re.M)


def test_every_action_is_pinned_by_commit() -> None:
    for path in (ROOT / ".github/workflows").glob("*.yml"):
        for target, rest in USES.findall(path.read_text()):
            # A workflow of this repository runs at the commit that calls it.
            if target.startswith("./"):
                continue
            _, _, ref = target.partition("@")
            assert re.fullmatch(r"[0-9a-f]{40}", ref), f"{path.name}: {target}"
            assert re.search(r"#\s*v\d", rest), f"{path.name}: {target} has no tag comment"


def test_the_package_declares_the_same_version() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text()
    assert f'name = "oakagent-bot"\nversion = "{oakagent.__version__}"' in pyproject


def test_the_readme_links_to_files_on_main() -> None:
    # PyPI shows the README, where a relative link breaks.
    links = re.findall(r"\]\(([^)]+)\)", (ROOT / "README.md").read_text())
    assert all(link.startswith("https://") for link in links), links
    main = "https://github.com/bc1cindy/oakagent/blob/main/"
    ours = [link for link in links if link.startswith("https://github.com/bc1cindy/")]
    assert ours and all(link.startswith(main) for link in ours), ours
    for link in ours:
        path = re.split("[?#]", link.removeprefix(main))[0]
        assert (ROOT / path).is_file(), link


def test_nix_has_every_dependency_the_package_declares() -> None:
    # The Nix build fails its runtime check on a dependency it was not given, and the suite does not
    # collect in a shell without one, and only Nix shows it.
    declared = re.search(r"^dependencies = \[(.*)\]$", (ROOT / "pyproject.toml").read_text(), re.M)
    assert declared is not None
    names = re.findall(r'"([A-Za-z0-9_.-]+)', declared.group(1))
    nix = (ROOT / "nix/package.nix").read_text()
    assert names and all(f"pkgs.python3Packages.{name.lower()}" in nix for name in names)
    shell = (ROOT / "nix/devshell.nix").read_text()
    assert all(f"p.{name.lower()}\n" in shell for name in names)


def test_oakagent_s_own_records_parse_and_are_in_force() -> None:
    paths = sorted((ROOT / "docs/adr").glob("0*.md"))
    records = [decisions.parse(str(p.relative_to(ROOT)), p.read_text()) for p in paths]
    statuses = {r.path.split("/")[-1][:4]: r.status for r in records}
    assert statuses == {f"000{n}": "stable" for n in range(1, 5)}


def test_both_packages_declare_their_types() -> None:
    for package in ("oakagent", "oakagent.basis"):
        assert importlib.resources.files(package).joinpath("py.typed").is_file(), package

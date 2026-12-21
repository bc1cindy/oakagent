#!/bin/bash
# Reads every file of the image and runs one test with each toolchain, without a network. Run it
# in a VM too: a badly packed root shows only there.
set -euo pipefail
mkdir -p "$HOME"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cd "$work"

python3 - <<'EOF'
import os, sys

unread = []
for root in ("/etc", "/usr", "/var/lib"):
    for folder, _, names in os.walk(root):
        for path in (os.path.join(folder, name) for name in names):
            try:
                if os.path.isfile(path):
                    with open(path, "rb") as file:
                        while file.read(1 << 20):
                            pass
            except PermissionError:
                pass
            except OSError as error:
                unread.append(f"{path}: {error}")
if unread:
    sys.exit("\n".join([f"{len(unread)} unreadable files", *unread[:10]]))
EOF

mkdir -p rust/src go python node
cd rust
printf '[package]\nname = "tried"\nversion = "0.1.0"\nedition = "2024"\n' > Cargo.toml
printf '#[test]\nfn adds() {\n    assert_eq!(2 + 2, 4);\n}\n' > src/lib.rs
cargo fmt --check
cargo clippy --offline --all-targets -- -D warnings
cargo test --offline
cargo nextest run --offline
cd ../go
printf 'module tried\n\ngo 1.27\n' > go.mod
printf 'package tried\n\nimport "testing"\n\nfunc TestAdds(t *testing.T) {}\n' > tried_test.go
go test ./...
cd ../python
printf 'def test_adds():\n    assert 2 + 2 == 4\n' > test_tried.py
python3 -m pytest -q
uv --version
cd ../node
printf 'require("node:test")("adds", () => {});\n' > tried.test.js
node --test
pnpm --version
echo "the image works"

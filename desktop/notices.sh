#!/bin/sh
# Gathers in target/notices the licences every package of the dashboard ships: its own, the fonts',
# the standard library's, and those of the crates linked in on this platform. Cantarell is the
# font sctk-adwaita embeds for window titles on Linux. Needs cargo-about.
set -eu
cd "$(dirname "$0")"
out=target/notices
rm -rf "$out"
mkdir -p "$out"
cp ../LICENSE app/assets/fonts/*-OFL.txt "$out"
cp "$(rustc --print sysroot)/share/doc/rust/COPYRIGHT-library.html" "$out/rust-std.html"
cargo about generate --locked --fail --manifest-path app/Cargo.toml --config about.toml \
    --target "$(rustc --print host-tuple)" --output-file "$out/crates.txt" about.hbs

#!/bin/sh
# Finishes the bundle cargo-bundle made: ships the licences notices.sh gathered, declares the local
# network use that SSH to a machine of the local network needs, and signs the bundle under its
# identifier. An ad-hoc signature otherwise names the binary by its hash, so macOS takes every build
# for a new app and forgets its Local Network permission. Pass a signing identity to sign with it
# instead.
set -eu
app=${1:-target/release/bundle/osx/oakdash.app}
identity=${2:--}
here=$(dirname "$0")
plist="$app/Contents/Info.plist"
why="oakdash reads an oakagent home over SSH, which may be a machine of your local network."
cp "$here"/../target/notices/* "$app/Contents/Resources/"
/usr/libexec/PlistBuddy -c "Delete :NSLocalNetworkUsageDescription" "$plist" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :NSLocalNetworkUsageDescription string $why" "$plist"
id=$(/usr/libexec/PlistBuddy -c "Print :CFBundleIdentifier" "$plist")
codesign --force --deep --sign "$identity" --identifier "$id" "$app"

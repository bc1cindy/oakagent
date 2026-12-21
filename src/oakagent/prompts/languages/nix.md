### Nix

When the code under review is Nix, examine what each derivation takes as input,
whether a changed hash or lock still matches what it names, and what a changed
check or shell no longer runs.

A fixed-output derivation is one that declares the hash of its output: a
`fetchurl`, `fetchgit` or `fetchFromGitHub`, or the dependency fetch behind a
`cargoHash`, `vendorHash` or `npmDepsHash`. Nix gives its builder the network
by design, and accepts what it produced only when the hash matches. That such a
derivation reaches the network is no defect and no finding.

Every other derivation is built without the network. One whose builder needs it
fails to build: report that only when you can cite the build step that reaches
out and the derivation declares no output hash.

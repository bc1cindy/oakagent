{
  perSystem =
    { config, pkgs, ... }:
    {
      # The suite runs from `nix develop`: much of it drives the host's own sandbox, users and
      # processes, which a build sandbox does not have.
      checks.smoke = pkgs.runCommand "smoke" { } ''
        export HOME="$TMPDIR"
        ${config.packages.default}/bin/oakagent --help > /dev/null
        mkdir -p "$out"
      '';
    };
}

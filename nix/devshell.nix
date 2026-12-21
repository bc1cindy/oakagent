{
  perSystem =
    { config, pkgs, ... }:
    {
      devShells.default = pkgs.mkShellNoCC {
        packages = [
          (pkgs.python3.withPackages (p: [
            p.hypothesis
            p.pytest
            p.pyyaml
            p.types-pyyaml
          ]))
          pkgs.actionlint
          pkgs.cmark-gfm
          pkgs.gh
          pkgs.git
          pkgs.opencode
          pkgs.pyright
          pkgs.typos
          pkgs.zizmor
          config.treefmt.build.wrapper
        ];
        shellHook = ''
          export PYTHONPATH="$PWD/src''${PYTHONPATH:+:$PYTHONPATH}"
        '';
      };
    };
}

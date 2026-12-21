{ inputs, ... }:
{
  perSystem =
    { lib, pkgs, ... }:
    let
      # Found on PATH only when the caller has none of its own: an agent's or a reviewed
      # repository's toolchain stays the caller's.
      tools = [
        pkgs.git
        pkgs.opencode
        pkgs.typos
      ];
    in
    {
      packages.default = pkgs.python3Packages.buildPythonApplication {
        pname = "oakagent-bot";
        version = "0.1.0";
        pyproject = true;
        src = inputs.self;
        build-system = [ pkgs.python3Packages.hatchling ];
        dependencies = [ pkgs.python3Packages.pyyaml ];
        makeWrapperArgs = [
          "--suffix"
          "PATH"
          ":"
          (lib.makeBinPath tools)
        ];
        doCheck = false;
        meta.mainProgram = "oakagent";
      };
    };
}

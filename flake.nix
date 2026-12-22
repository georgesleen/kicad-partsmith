{
  description = "Import LCSC parts into your own KiCad library, with your naming conventions";

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs?ref=nixos-unstable";
  };

  outputs =
    { self, nixpkgs }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "x86_64-darwin"
        "aarch64-darwin"
      ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
    in
    {
      packages = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          python = pkgs.python313Packages;
          easyeda2kicad = python.buildPythonPackage rec {
            pname = "easyeda2kicad";
            version = "1.0.1";
            format = "wheel";
            src = python.fetchPypi {
              inherit pname version;
              format = "wheel";
              dist = "py3";
              python = "py3";
              hash = "sha256-taRgZQxd0K81pwZY9DP2M1X9vfLCueO8QRvBHqmNBu0=";
            };
          };
          askiff = python.buildPythonPackage {
            pname = "askiff";
            version = "0.0.0";
            pyproject = true;
            src = pkgs.fetchFromGitHub {
              owner = "georgesleen";
              repo = "askiff";
              rev = "45aa532cb9be8a9d8e131a957967d57bffac723b";
              hash = "sha256-kgavdJ7YuuGkdKKuKgRaN7kZ/9UmEqEsEyIDCctNR1U=";
            };
            env.SETUPTOOLS_SCM_PRETEND_VERSION = "0.0.0";
            build-system = [
              python.setuptools
              python.setuptools-scm
            ];
          };
        in
        {
          default = python.buildPythonApplication {
            pname = "kicad-partsmith";
            version = "0.1.0";
            pyproject = true;
            src = ./.;
            build-system = [ python.hatchling ];
            dependencies = [
              askiff
              easyeda2kicad
              python.prompt-toolkit
            ];
            nativeCheckInputs = [ python.pytestCheckHook ];
            meta = {
              description = "Import LCSC parts into your own KiCad library, with your naming conventions";
              homepage = "https://github.com/georgesleen/kicad-partsmith";
              license = pkgs.lib.licenses.gpl3Plus;
              mainProgram = "partsmith";
            };
          };
        }
      );

      devShells = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        {
          default = pkgs.mkShellNoCC {
            packages = with pkgs; [
              python313
              uv
            ];
          };
        }
      );
    };
}

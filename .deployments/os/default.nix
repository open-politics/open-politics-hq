# default.nix: nix-build .deployments/os -A image | toplevel | backend.env | frontend
# no flake: a path flake copies the checkout, .env included, into the store
{
  system ? builtins.currentSystem,
}:

let
  pins = import ./pins.nix;
  pkgs = import pins.nixpkgs {
    inherit system;
    config = { };
    overlays = [ ];
  };
  inherit (pkgs) lib;

  pyproject-nix = import pins.pyproject-nix { inherit lib; };
  uv2nix = import pins.uv2nix { inherit lib pyproject-nix; };
  pyproject-build-systems = import pins.build-system-pkgs { inherit lib pyproject-nix uv2nix; };

  # passed to machine.nix
  hq = {
    backend = pkgs.callPackage ./backend.nix {
      inherit pyproject-nix uv2nix pyproject-build-systems;
    };
    frontend = pkgs.callPackage ./frontend.nix { };
    exampleConfig = ../../HQ.example.yml;
  };

  machine = import (pins.nixpkgs + "/nixos/lib/eval-config.nix") {
    inherit system pkgs;
    specialArgs = { inherit hq; };
    modules = [ ./machine.nix ];
  };

  inherit (machine.config.system.build) toplevel;
in
{
  inherit (hq) backend frontend;
  inherit toplevel;
  image = pkgs.callPackage ./image.nix { inherit toplevel; };

  # for hosts without systemd-nspawn
  inherit (pkgs) systemd;
}

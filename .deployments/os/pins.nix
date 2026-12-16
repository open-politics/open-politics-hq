# pins.nix: external inputs by rev and sha256
# bump: change rev, empty sha256, build, paste the reported hash
let
  github =
    {
      owner,
      repo,
      rev,
      sha256,
    }:
    builtins.fetchTarball {
      url = "https://github.com/${owner}/${repo}/archive/${rev}.tar.gz";
      inherit sha256;
    };
in
{
  # nixos-26.11, pgvector 0.8.7 as in compose.yml
  nixpkgs = github {
    owner = "NixOS";
    repo = "nixpkgs";
    rev = "4d32be5ef474bfdd57d7074c70e61e1f029b62af";
    sha256 = "1wdq7124rs9z7xj4qxwdh3m8lzn0gz407wv2q7vwx334wvdmisjl";
  };

  # uv.lock readers
  pyproject-nix = github {
    owner = "pyproject-nix";
    repo = "pyproject.nix";
    rev = "d43f0e74444c1f266c640fc49ce6ce6fb69d33c3";
    sha256 = "1d5qx0skdpwzrpg8hjfc11spwjjw9j8gd36mhw0gsbysgdp1lhrm";
  };
  uv2nix = github {
    owner = "pyproject-nix";
    repo = "uv2nix";
    rev = "c361746c7d630d98b972378290547c8d35542a7a";
    sha256 = "08xh8gsz4r6pxri2px657399r9w6wiq92mal8r3qkb999h43a8fw";
  };
  build-system-pkgs = github {
    owner = "pyproject-nix";
    repo = "build-system-pkgs";
    rev = "bdbc5f8dd2ad6136bb2ccecb14f6ec343965b194";
    sha256 = "1n4rq6pszzhs6jc9lcgrc2i4sqzr76i110nz6qln047d1r78a4nc";
  };
}

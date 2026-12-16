# frontend.nix: node_modules from frontend/bun.lock, next standalone server from frontend/src
{
  lib,
  stdenvNoCC,
  bun,
  cacert,
}:

let
  # fixed output. on a bun.lock change: empty outputHash, build, paste the reported hash
  nodeModules = stdenvNoCC.mkDerivation {
    name = "hq-frontend-node-modules";
    src = lib.fileset.toSource {
      root = ../../frontend;
      fileset = lib.fileset.unions [
        ../../frontend/package.json
        ../../frontend/bun.lock
      ];
    };
    nativeBuildInputs = [ bun ];
    SSL_CERT_FILE = "${cacert}/etc/ssl/certs/ca-bundle.crt";

    dontConfigure = true;
    # a fixed output may not reference the store
    dontFixup = true;

    buildPhase = ''
      export HOME=$TMPDIR
      bun install --frozen-lockfile --ignore-scripts --no-progress
    '';
    installPhase = ''
      mkdir $out
      mv node_modules $out/
    '';

    outputHashMode = "recursive";
    outputHashAlgo = "sha256";
    outputHash = "sha256-mRj587Kycs0eqOjTfSOfkJvEVmTAte+2KEzKH4PXomc=";
  };
in
stdenvNoCC.mkDerivation {
  name = "hq-frontend";
  src = lib.fileset.toSource {
    root = ../../frontend;
    fileset = lib.fileset.unions [
      ../../frontend/src
      ../../frontend/public
      ../../frontend/package.json
      ../../frontend/bun.lock
      ../../frontend/next.config.mjs
      ../../frontend/next-env.d.ts
      ../../frontend/tsconfig.json
      ../../frontend/postcss.config.mjs
    ];
  };
  nativeBuildInputs = [ bun ];
  env.NEXT_TELEMETRY_DISABLED = "1";

  # copied, turbopack rejects a linked node_modules
  configurePhase = ''
    cp -r ${nodeModules}/node_modules node_modules
    chmod -R u+w node_modules
  '';

  buildPhase = ''
    export HOME=$TMPDIR
    bun --bun node_modules/next/dist/bin/next build
  '';

  # .next/cache is the unit's CacheDirectory
  installPhase = ''
    cp -r .next/standalone $out
    cp -r public $out/public
    cp -r .next/static $out/.next/static
    ln -s /var/cache/hq-frontend $out/.next/cache
  '';

  dontFixup = true;
}

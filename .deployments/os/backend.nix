# backend.nix: python env from backend/uv.lock, /app from backend/app
{
  lib,
  callPackage,
  python313,
  runCommand,
  pyproject-nix,
  uv2nix,
  pyproject-build-systems,
}:

let
  workspace = uv2nix.lib.workspace.loadWorkspace { workspaceRoot = ../../backend; };

  pythonSet = (callPackage pyproject-nix.build.packages { python = python313; }).overrideScope (
    lib.composeManyExtensions [
      pyproject-build-systems.overlays.wheel
      (workspace.mkPyprojectOverlay { sourcePreference = "wheel"; })
    ]
  );

  files = lib.fileset.toSource {
    root = ../../backend;
    fileset = lib.fileset.unions [
      (lib.fileset.fileFilter (file: !file.hasExt "pyc") ../../backend/app)
      ../../backend/alembic.ini
      # compared against a code override's lock
      ../../backend/uv.lock
    ];
  };
in
{
  # dependencies only, app is imported through PYTHONPATH
  env = pythonSet.mkVirtualEnv "hq-python" pythonSet.open-politics-hq.passthru.dependencies;

  # unchecked-hash: store mtimes are all 1
  source = runCommand "hq-backend-source" { nativeBuildInputs = [ python313 ]; } ''
    cp -r ${files} $out
    chmod -R u+w $out
    python -m compileall -q --invalidation-mode unchecked-hash $out/app
  '';
}

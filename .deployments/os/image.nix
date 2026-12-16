# image.nix: toplevel closure as a read-only squashfs for systemd-nspawn
{
  lib,
  runCommand,
  closureInfo,
  writeScript,
  runtimeShell,
  squashfs-tools-ng,
  util-linux,
  toplevel,
}:

let
  # tmpfs over what nixos writes on the root, then its init. /var and /tmp come from the runner
  init = writeScript "hq-init" ''
    #!${runtimeShell}
    tmpfs() { ${lib.getBin util-linux}/bin/mount -t tmpfs -o "mode=$2,size=32M" tmpfs "$1"; }
    tmpfs /etc 0755
    tmpfs /usr 0755
    tmpfs /bin 0755
    tmpfs /nix/var 0755
    tmpfs /root 0700
    exec ${toplevel}/init
  '';

  closure = closureInfo {
    rootPaths = [
      toplevel
      init
    ];
  };
in
runCommand "hq.raw" { nativeBuildInputs = [ squashfs-tools-ng ]; } ''
  # mount points, init, os-release, /app and the storage path the units use
  mkdir -p root/{sbin,bin,etc,usr/lib,nix/store,nix/var,proc,sys,dev,run,tmp,var,root,home,srv,data/storage}
  ln -s ${init} root/sbin/init
  ln -s /run/hq/app root/app
  cp -L ${toplevel}/etc/os-release root/usr/lib/os-release
  chmod 1777 root/tmp
  chmod 0700 root/root

  # reproducible stream
  tar --create --file=- \
      --owner=0 --group=0 --numeric-owner --mtime=@1 --sort=name \
      -C root . \
      -C / --files-from=<(sed 's|^/||' ${closure}/store-paths) \
    | tar2sqfs --compressor zstd --quiet $out
''

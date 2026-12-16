# machine.nix: postgres, redis, backend, workers, beat and frontend as systemd units
#
#   /app                       -> /run/hq/app, the code that runs
#   /run/hq/HQ.yml             config the services read
#   /var/lib/hq/HQ.yml         config from the host
#   /var/lib/hq/secrets.env    secrets
#   /var/lib/hq/absent         foundation.run entries this image lacks
#   /var/lib/hq/storage        uploads, at /data/storage
#   /var/lib/hq/cache          caches, temp files
#   /var/lib/hq/src/backend    code override
#   /var/lib/postgresql        database
#   /var/lib/redis-hq          queue
{
  lib,
  pkgs,
  modulesPath,
  hq,
  ...
}:

let
  data = "/var/lib/hq";
  python = "${hq.backend.env}/bin";

  state = pkgs.writeShellApplication {
    name = "hq-state";
    runtimeInputs = with pkgs; [
      coreutils
      diffutils
    ];
    text = ''
      install -d -m 0755 ${data} /run/hq
      install -d -m 0750 -o hq -g hq ${data}/storage ${data}/seed ${data}/cache
      rm -rf ${data}/cache/tmp
      install -d -m 0700 -o hq -g hq ${data}/cache/tmp

      # code override, only with the image's uv.lock
      code=${hq.backend.source}
      origin=image
      override=${data}/src/backend
      if [ -d "$override/app" ]; then
        if cmp -s "$override/uv.lock" "$code/uv.lock"; then
          code=$override
          origin=override
        else
          origin="image, override ignored, uv.lock differs"
        fi
      fi
      ln -sfn "$code" /run/hq/app
      echo "$origin" > /run/hq/code
      echo "hq-state: code from $origin"
    '';
  };

  # the operator's own email and password. the host runs it through machinectl shell
  account = pkgs.writeShellApplication {
    name = "hq-account";
    runtimeInputs = with pkgs; [
      coreutils
      gnugrep
      systemd
    ];
    text = ''
      secrets=${data}/secrets.env
      current=$(grep -m 1 '^FIRST_SUPERUSER=' "$secrets" | cut -d= -f2-)

      email=''${HQ_SUPERUSER_EMAIL:-}
      password=''${HQ_SUPERUSER_PASSWORD:-}
      if [ -z "$email" ] || [ -z "$password" ]; then
        if [ ! -t 0 ]; then
          echo "hq-account: no terminal, set HQ_SUPERUSER_EMAIL and HQ_SUPERUSER_PASSWORD" >&2
          exit 1
        fi
        read -r -p "email [$current]: " email
        email=''${email:-$current}
        read -r -s -p "password: " password; echo
        read -r -s -p "again: " again; echo
        [ "$password" = "$again" ] || { echo "hq-account: passwords differ" >&2; exit 1; }
      fi
      case $email in
        *[[:space:]\'\"]* | *@*@*) echo "hq-account: '$email' is not an email" >&2; exit 1 ;;
        *@*) ;;
        *) echo "hq-account: '$email' is not an email" >&2; exit 1 ;;
      esac
      [ ''${#password} -ge 8 ] || { echo "hq-account: password is shorter than 8 characters" >&2; exit 1; }

      # in the database. the file keeps the email, never this password
      systemd-run --quiet --wait --pipe --collect --expand-environment=no \
        -p User=hq -p Group=hq -p WorkingDirectory=/app \
        -p EnvironmentFile="$secrets" -p EnvironmentFile=/run/hq/derived.env \
        -E HQ_CONFIG_FILE=/run/hq/HQ.yml -E PYTHONPATH=/app \
        ${python}/python -m app.cli.set_superuser --identify "$current" --email "$email" --password "$password"

      (
        umask 077
        { grep -v '^FIRST_SUPERUSER=' "$secrets"; echo "FIRST_SUPERUSER=$email"; } > "$secrets.new"
      )
      mv "$secrets.new" "$secrets"
    '';
  };

  # HQ.yml with what the machine provides itself, then the values the units need. settings come from config.py
  render = pkgs.writeText "hq-render.py" ''
    from pathlib import Path

    import yaml

    source = Path("${data}/HQ.yml")
    if not source.exists():
        source = Path("${hq.exampleConfig}")
    config = yaml.safe_load(source.read_text()) or {}


    def put(path, value):
        node = config
        *parents, leaf = path.split(".")
        for key in parents:
            if not isinstance(node.get(key), dict):
                node[key] = {}
            node = node[key]
        node[leaf] = value


    put("deployment.services.database.host", "127.0.0.1")
    put("deployment.services.database.port", 5432)
    put("deployment.services.redis.host", "127.0.0.1")
    put("deployment.services.redis.port", 6379)
    put("deployment.storage.local_fs.base_path", "/data/storage")
    put("deployment.starter.documents", "${data}/seed")

    # no containers here: what they would answer leaves `use`
    foundation = config.get("foundation") or {}
    run = foundation.get("run") or {}
    absent = sorted(name for name, on in run.items() if on)
    for capability, chosen in (foundation.get("use") or {}).items():
        entries = [entry.strip() for entry in str(chosen or "").split(",")]
        put(f"foundation.use.{capability}", ", ".join(e for e in entries if e and e not in absent))
    for name in run:
        put(f"foundation.run.{name}", False)

    Path("/run/hq/HQ.yml").write_text(yaml.safe_dump(config, sort_keys=False))
    Path("${data}/absent").write_text(" ".join(absent))

    # every gate in config.py passes, or nothing starts
    from app.core.config import settings

    redis_password = Path("/run/hq/redis-password")
    redis_password.touch(mode=0o600)
    redis_password.write_text(settings.REDIS_PASSWORD)
    Path("/run/hq/derived.env").write_text(
        f"BACKEND_WORKERS={settings.backend_workers}\n"
        f"CELERY_CONCURRENCY={settings.celery_concurrency}\n"
        f"CELERY_PROCESSING_CONCURRENCY={settings.celery_processing_concurrency}\n"
        f"POSTGRES_USER={settings.POSTGRES_USER}\n"
        f"POSTGRES_DB={settings.POSTGRES_DB}\n"
    )
  '';

  # sandbox for every hq process
  confined = {
    NoNewPrivileges = true;
    ProtectSystem = "strict";
    ProtectHome = true;
    PrivateTmp = true;
    PrivateDevices = true;
    ProtectKernelTunables = true;
    ProtectKernelModules = true;
    ProtectKernelLogs = true;
    ProtectControlGroups = true;
    ProtectClock = true;
    RestrictSUIDSGID = true;
    RestrictNamespaces = true;
    RestrictRealtime = true;
    LockPersonality = true;
    CapabilityBoundingSet = "";
    RestrictAddressFamilies = [
      "AF_INET"
      "AF_INET6"
      "AF_UNIX"
      "AF_NETLINK"
    ];
    SystemCallArchitectures = "native";
  };

  unit = {
    wantedBy = [ "hq.target" ];
    partOf = [ "hq.target" ];
  };

  environment = {
    HQ_CONFIG_FILE = "/run/hq/HQ.yml";
    PYTHONPATH = "/app";
    PYTHONUNBUFFERED = "1";
    TMPDIR = "${data}/cache/tmp";
  };

  # every python process, differing by command
  service =
    description: command:
    unit
    // {
      inherit description environment;
      requires = [
        "hq-db.service"
        "redis-hq.service"
      ];
      after = [
        "hq-db.service"
        "redis-hq.service"
        "network.target"
      ];
      serviceConfig = confined // {
        ExecStart = "${python}/${command}";
        User = "hq";
        Group = "hq";
        WorkingDirectory = "/app";
        EnvironmentFile = [
          "${data}/secrets.env"
          "/run/hq/derived.env"
        ];
        BindPaths = [ "${data}/storage:/data/storage" ];
        ReadWritePaths = [ "${data}/cache" ];
        Restart = "always";
        RestartSec = 2;
      };
    };

  # explicit node names, the workers share one hostname
  worker =
    description: name: queues: concurrency:
    service description "celery -A app.core.celery_app.celery worker --loglevel=info -P prefork -n ${name}@%%h --concurrency=${concurrency} -Q ${queues}";
in
{
  imports = [ (modulesPath + "/profiles/minimal.nix") ];

  # machine

  boot.isNspawnContainer = true;
  system.stateVersion = "26.11";
  networking.hostName = "hq";
  time.timeZone = "UTC";

  nix.enable = false;
  system.switch.enable = false;
  system.disableInstallerTools = true;
  security.sudo.enable = false;
  environment.systemPackages = [ account ];
  users.mutableUsers = false;
  users.allowNoPasswordLogin = true;

  users.users.hq = {
    isSystemUser = true;
    group = "hq";
    uid = 900;
    home = "${data}/cache";
  };
  users.groups.hq.gid = 900;

  # the journal is in ram
  services.journald.settings.Journal.SystemMaxUse = "200M";

  # network

  # compose service names
  networking.hosts."127.0.0.1" = [
    "db"
    "redis"
    "backend"
    "frontend"
  ];

  # nspawn veth
  networking.useNetworkd = true;
  networking.useDHCP = false;
  networking.useHostResolvConf = false;
  services.resolved.enable = true;
  systemd.network.networks."10-host0" = {
    matchConfig.Name = "host0";
    networkConfig.DHCP = "yes";
    networkConfig.LinkLocalAddressing = "yes";
  };

  networking.firewall.allowedTCPPorts = [ 3000 ];

  # state

  systemd.targets.hq = {
    description = "HQ";
    wantedBy = [ "multi-user.target" ];
  };

  systemd.services.hq-state = unit // {
    description = "HQ data directory, code selection";
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = lib.getExe state;
    };
  };

  systemd.services.hq-render = unit // {
    description = "HQ secrets, config, derived values";
    requires = [ "hq-state.service" ];
    after = [ "hq-state.service" ];
    inherit environment;
    serviceConfig = confined // {
      Type = "oneshot";
      RemainAfterExit = true;
      # missing secrets first, the file is read again before ExecStart
      ExecStartPre = "${python}/python -m app.cli.provision ${data}/secrets.env";
      ExecStart = "${python}/python ${render}";
      WorkingDirectory = "/app";
      EnvironmentFile = "-${data}/secrets.env";
      ReadWritePaths = [
        data
        "/run/hq"
      ];
    };
  };

  # postgres

  services.postgresql = {
    enable = true;
    package = pkgs.postgresql_16;
    extensions = ps: [ ps.pgvector ];
    authentication = lib.mkForce ''
      local all postgres                peer
      host  all all      127.0.0.1/32   scram-sha-256
      host  all all      ::1/128        scram-sha-256
    '';
  };

  # role and database from HQ.yml, password from secrets.env on every boot
  systemd.services.hq-db = unit // {
    description = "HQ database role and database";
    requires = [
      "postgresql.target"
      "hq-render.service"
    ];
    after = [
      "postgresql.target"
      "hq-render.service"
    ];
    path = [ pkgs.postgresql_16 ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      User = "postgres";
      EnvironmentFile = [
        "${data}/secrets.env"
        "/run/hq/derived.env"
      ];
    };
    script = ''
      psql --no-psqlrc --quiet --set ON_ERROR_STOP=1 --dbname postgres <<'SQL'
        \getenv role POSTGRES_USER
        \getenv db POSTGRES_DB
        \getenv password POSTGRES_PASSWORD
        SELECT format('CREATE ROLE %I LOGIN SUPERUSER', :'role')
         WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'role') \gexec
        SELECT format('ALTER ROLE %I PASSWORD %L', :'role', :'password') \gexec
        SELECT format('CREATE DATABASE %I OWNER %I', :'db', :'role')
         WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'db') \gexec
      SQL
    '';
  };

  # redis, settings from .config/redis.conf and compose.yml

  services.redis.servers.hq = {
    enable = true;
    bind = "127.0.0.1";
    port = 6379;
    requirePassFile = "/run/hq/redis-password";
    appendOnly = true;
    save = [
      [ 900 1 ]
      [ 300 10 ]
      [ 60 10000 ]
    ];
    settings = {
      maxmemory = "512mb";
      maxmemory-policy = "allkeys-lru";
      no-appendfsync-on-rewrite = true;
      rename-command = [
        "REPLICAOF \"\""
        "SLAVEOF \"\""
      ];
    };
  };
  systemd.services.redis-hq = {
    requires = [ "hq-render.service" ];
    after = [ "hq-render.service" ];
    partOf = [ "hq.target" ];
  };

  # hq

  systemd.services.hq-backend =
    let
      base = service "HQ backend" "uvicorn app.main:app --workers \${BACKEND_WORKERS} --host 127.0.0.1 --port 8022";
    in
    base
    // {
      serviceConfig = base.serviceConfig // {
        # migrations and seed
        ExecStartPre = "${python}/python -m app.prestart";
        TimeoutStartSec = "15min";
      };
    };

  systemd.services.hq-worker =
    worker "HQ worker, default and model queues" "general" "default,llm,embedding,external_api"
      "\${CELERY_CONCURRENCY}";

  systemd.services.hq-worker-processing =
    worker "HQ worker, processing queue" "processing" "processing"
      "\${CELERY_PROCESSING_CONCURRENCY}";

  systemd.services.hq-worker-logic = worker "HQ worker, logic queue" "logic" "logic" "1";

  systemd.services.hq-beat =
    let
      base = service "HQ scheduler" "celery -A app.core.celery_app.celery beat --loglevel=info --pidfile=/run/hq-beat/pid --schedule=/run/hq-beat/schedule";
    in
    base // { serviceConfig = base.serviceConfig // { RuntimeDirectory = "hq-beat"; }; };

  systemd.services.hq-frontend = unit // {
    description = "HQ frontend";
    after = [ "network.target" ];
    environment = {
      NODE_ENV = "production";
      PORT = "3000";
      HOSTNAME = "0.0.0.0";
    };
    serviceConfig = confined // {
      ExecStart = "${lib.getExe pkgs.bun} ${hq.frontend}/server.js";
      WorkingDirectory = "${hq.frontend}";
      DynamicUser = true;
      CacheDirectory = "hq-frontend";
      Restart = "always";
      RestartSec = 2;
    };
  };
}

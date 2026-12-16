# machine.sh: host side of hq-os, sourced by setup.sh
#
#   image     .store/os/hq.raw, built here or fetched from the release
#   machine   systemd-nspawn@hq-os: image in /var/lib/machines, settings in /etc/systemd/nspawn
#   data      os.data, bound at /var/lib. HQ.yml and secrets.env for the machine are in its hq directory
#
#   HQ_IMAGE, HQ_IMAGE_SHA256                    image file or https url, instead of the build or the release
#   HQ_SUPERUSER_EMAIL, HQ_SUPERUSER_PASSWORD    first operator, generated when unset

OS_NAME=hq-os
OS_UNIT=systemd-nspawn@$OS_NAME.service
OS_IMAGE=/var/lib/machines/$OS_NAME.raw
OS_SETTINGS=/etc/systemd/nspawn/$OS_NAME.nspawn
OS_DROPIN=/etc/systemd/system/$OS_UNIT.d
OS_RELEASE=https://github.com/open-politics/open-politics-hq/releases/latest/download
OS_BIN=/run/current-system/sw/bin
OS_LOG=.store/os/setup.log
OS_WORK=''
OS_KEEPALIVE=''

root() { if [[ $EUID -eq 0 ]]; then "$@"; else sudo "$@"; fi; }
has() { command -v "$1" > /dev/null 2>&1; }
# the command holds, or setup stops with the message
must() { local message=$1; shift; "$@" || die "$message"; }

# the os block

declare -A OS=()
os_key() { OS[$1]=$(yget "os.$1"); [[ -n ${OS[$1]} ]] || OS[$1]=$2; }
os_is_bool() { [[ $1 == true || $1 == false ]]; }
os_is_size() { [[ -z $1 || $1 =~ ^[0-9]+[KMGT]$ ]]; }

os_config() {
  os_key platform docker
  os_key dev false
  os_key autorestart true
  os_key ram ''
  os_key disk ''
  os_key data /srv/hq
  local key
  for key in $(ykeys os); do
    must "$CONF_FILE: unknown key os.$key" [ -v "OS[$key]" ]
  done

  # docker here means nobody chose: this host decides
  if [[ ${OS[platform]} == docker ]]; then
    OS[platform]=$([[ $(uname -s) == Darwin ]] && echo mac || echo linux)
  fi
  must "$CONF_FILE: os.platform '${OS[platform]}', expected docker, linux or mac" [ "${OS[platform]}" = linux -o "${OS[platform]}" = mac ]
  must "os.platform mac is not built yet" [ "${OS[platform]}" = linux ]
  must "os.platform linux needs linux with systemd" [ "$(uname -s)" = Linux -a -d /run/systemd/system ]
  must "$CONF_FILE: os.dev '${OS[dev]}', expected true or false" os_is_bool "${OS[dev]}"
  must "$CONF_FILE: os.autorestart '${OS[autorestart]}', expected true or false" os_is_bool "${OS[autorestart]}"
  must "$CONF_FILE: os.ram '${OS[ram]}', expected a size like 8G" os_is_size "${OS[ram]}"
  must "$CONF_FILE: os.disk '${OS[disk]}', expected a size like 50G" os_is_size "${OS[disk]}"
  must "$CONF_FILE: os.data '${OS[data]}' must be an absolute path" [ "${OS[data]:0:1}" = / ]

  OS_SECRETS=${OS[data]}/hq/secrets.env
  OS_DISK=${OS[data]}.img
  OS_MOUNT=$(systemd-escape -p --suffix=mount "${OS[data]}")
  OS_SOURCE=$(os_source)
}

# where the image comes from: given, built here, or the release
os_source() {
  if [[ -n ${HQ_IMAGE:-} ]]; then
    case $HQ_IMAGE in
      https://*) must "HQ_IMAGE is a url, HQ_IMAGE_SHA256 is required" [ -n "${HQ_IMAGE_SHA256:-}" ]; echo fetch ;;
      /*) must "no image at $HQ_IMAGE" [ -f "$HQ_IMAGE" ]; echo given ;;
      *) die "HQ_IMAGE must be an absolute path or an https url" ;;
    esac
  elif has nix-build || has docker; then
    echo build
  else
    echo release
  fi
}

# steps: one line each, a bar while it runs, output in the log

os_bar() {
  local width=14 block=4 at=$(($1 % (2 * (14 - 4))))
  ((at <= width - block)) || at=$((2 * (width - block) - at))
  printf '[%*s%s%*s]' "$at" '' '####' "$((width - block - at))" ''
}

os_result() { printf '%s' "$*" > "$OS_WORK/result"; }
os_changed() { : > "$OS_WORK/changed"; }

os_step() {
  local label=$1; shift
  local started=$SECONDS frame=0 pid
  : > "$OS_WORK/result"
  echo "== $label" >> "$OS_LOG"
  "$@" >> "$OS_LOG" 2>&1 &
  pid=$!
  if $INTERACTIVE_TTY; then
    while kill -0 "$pid" 2> /dev/null; do
      printf '\r  %-8s %s %4ds' "$label" "$(os_bar "$frame")" "$((SECONDS - started))"
      frame=$((frame + 1))
      sleep 0.2
    done
    printf '\r\033[K'
  fi
  if wait "$pid"; then
    printf '  %-8s %b  %-34s %4ds\n' "$label" "${GREEN}done${NC}" "$(< "$OS_WORK/result")" "$((SECONDS - started))"
  else
    printf '  %-8s %b\n\n' "$label" "${RED}failed${NC}"
    tail -n 20 "$OS_LOG"
    die "\n$label failed, the full log is $OS_LOG"
  fi
}

os_fetch() {
  curl -fL --proto '=https' --tlsv1.2 -o "$OS_WORK/image" "$1"
  local actual; actual=$(sha256sum "$OS_WORK/image" | cut -d' ' -f1)
  must "image sha256 is $actual, expected $2" [ "$actual" = "$2" ]
}

os_image() {
  case $OS_SOURCE in
    given) os_result "image from $HQ_IMAGE" ;;
    fetch) os_fetch "$HQ_IMAGE" "$HQ_IMAGE_SHA256"; os_result "pulled for this machine" ;;
    build) .deployments/os/build.sh; os_result "built for this machine" ;;
    release)
      local expected
      expected=$(curl -fsSL --proto '=https' "$OS_RELEASE/hq.raw.sha256" | cut -d' ' -f1) \
        || die "no published image at $OS_RELEASE, and neither nix nor docker here to build one"
      os_fetch "$OS_RELEASE/hq.raw" "$expected"
      os_result "pulled for this machine"
      ;;
  esac
}

os_image_file() {
  case $OS_SOURCE in
    given) echo "$HQ_IMAGE" ;;
    build) echo "$PWD/.store/os/hq.raw" ;;
    *) echo "$OS_WORK/image" ;;
  esac
}

# a root-owned file, written only when it differs
os_put() {
  root cmp -s "$1" "$2" 2> /dev/null && return 0
  root install -D -m "$3" "$1" "$2"
  os_changed
}

os_bytes() { numfmt --from=iec "$1"; }

# data: a directory, or an ext4 image of the size os.disk sets, mounted there
os_data() {
  local data=${OS[data]} disk=${OS[disk]} mnt=$OS_WORK/mnt
  if [[ -n $disk ]] && ! root test -e "$OS_DISK"; then
    must "$data.before-disk is in the way" root test ! -e "$data.before-disk"
    root systemctl stop "$OS_UNIT" 2> /dev/null || true
    root truncate -s "$disk" "$OS_DISK.new"
    root mkfs.ext4 -q -F -m 0 "$OS_DISK.new"
    if root test -d "$data" && [[ -n $(root ls -A "$data") ]]; then
      root mount -o loop "$OS_DISK.new" "$mnt"
      root cp -a "$data/." "$mnt/"
      root umount "$mnt"
      root mv "$data" "$data.before-disk"
      echo "data copied into $OS_DISK, the old copy is $data.before-disk"
    fi
    root mv "$OS_DISK.new" "$OS_DISK"
    os_changed
  elif [[ -n $disk ]] && [[ $(root stat -c %s "$OS_DISK") != "$(os_bytes "$disk")" ]]; then
    root systemctl stop "$OS_UNIT" 2> /dev/null || true
    root systemctl stop "$OS_MOUNT" 2> /dev/null || true
    root e2fsck -fp "$OS_DISK" > /dev/null || [[ $? -le 1 ]]
    if [[ $(os_bytes "$disk") -gt $(root stat -c %s "$OS_DISK") ]]; then
      root truncate -s "$disk" "$OS_DISK"
      root resize2fs "$OS_DISK" > /dev/null
    elif root resize2fs "$OS_DISK" "$(($(os_bytes "$disk") / 1024))K" > /dev/null; then
      root truncate -s "$disk" "$OS_DISK"
    else
      echo "disk not shrunk to $disk, the data does not fit" > "$OS_WORK/problem"
    fi
    os_changed
  elif [[ -z $disk ]] && root test -e "$OS_DISK"; then
    must "$data.new or $OS_DISK.before is in the way" root test ! -e "$data.new" -a ! -e "$OS_DISK.before"
    root systemctl stop "$OS_UNIT" 2> /dev/null || true
    root systemctl disable --now "$OS_MOUNT" 2> /dev/null || true
    root mount -o loop "$OS_DISK" "$mnt"
    root mkdir "$data.new"
    root cp -a "$mnt/." "$data.new/"
    root umount "$mnt"
    root rmdir "$data"
    root mv "$data.new" "$data"
    root mv "$OS_DISK" "$OS_DISK.before"
    root rm -f "/etc/systemd/system/$OS_MOUNT"
    echo "data copied out of the disk image, the old image is $OS_DISK.before"
    os_changed
  fi
  root mkdir -p "$data"
  if [[ -n $disk ]]; then
    printf '%s\n' "# written by setup.sh" "[Unit]" "Description=HQ data" "" \
      "[Mount]" "What=$OS_DISK" "Where=$data" "Type=ext4" "Options=loop,discard" "" \
      "[Install]" "WantedBy=multi-user.target" > "$OS_WORK/mount"
    os_put "$OS_WORK/mount" "/etc/systemd/system/$OS_MOUNT" 0644
    root systemctl daemon-reload
    root systemctl enable --now "$OS_MOUNT"
  fi
}

os_machine() {
  local data=${OS[data]} image
  image=$(os_image_file)

  if ! has systemd-nspawn; then
    if has apt-get; then root apt-get install -y systemd-container
    elif has dnf; then root dnf install -y systemd-container
    elif has zypper; then root zypper --non-interactive install systemd-container
    else die "systemd-nspawn is missing, install it and run again"
    fi
  fi

  root mkdir -p /var/lib/machines /etc/systemd/nspawn "$OS_DROPIN"
  if ! root cmp -s "$image" "$OS_IMAGE"; then
    root cp "$image" "$OS_IMAGE.new"
    if root test -e "$OS_IMAGE"; then root mv -f "$OS_IMAGE" "$OS_IMAGE.previous"; fi
    root mv -f "$OS_IMAGE.new" "$OS_IMAGE"
    os_changed
  fi

  os_data
  os_put "$CONF_FILE" "$data/hq/HQ.yml" 0644

  # an operator from the environment, before the machine generates one
  if [[ -n ${HQ_SUPERUSER_EMAIL:-} && -n ${HQ_SUPERUSER_PASSWORD:-} ]] && ! root grep -qs '^FIRST_SUPERUSER=' "$OS_SECRETS"; then
    must "the password may not contain a single quote" [ "${HQ_SUPERUSER_PASSWORD/\'/}" = "$HQ_SUPERUSER_PASSWORD" ]
    printf "FIRST_SUPERUSER=%s\nFIRST_SUPERUSER_PASSWORD='%s'\n" "$HQ_SUPERUSER_EMAIL" "$HQ_SUPERUSER_PASSWORD" > "$OS_WORK/secrets"
    root install -D -m 0600 -o root -g root "$OS_WORK/secrets" "$OS_SECRETS"
    rm -f "$OS_WORK/secrets"
  fi
  root grep -qs '^FIRST_SUPERUSER_PASSWORD=' "$OS_SECRETS" || : > "$OS_WORK/generated"

  {
    printf '%s\n' "# written by setup.sh" "[Exec]" "Boot=yes" "ResolvConf=off" "Timezone=off" "LinkJournal=no" "" \
      "[Files]" "ReadOnly=yes" "TemporaryFileSystem=/var:mode=0755,size=512M" "Bind=$data:/var/lib:idmap"
    [[ ${OS[dev]} == false ]] || echo "BindReadOnly=$PWD/backend:/var/lib/hq/src/backend:idmap"
    printf '%s\n' "" "[Network]" "VirtualEthernet=yes"
  } > "$OS_WORK/nspawn"
  os_put "$OS_WORK/nspawn" "$OS_SETTINGS" 0644
  {
    printf '%s\n' "# written by setup.sh" "[Unit]"
    [[ -z ${OS[disk]} ]] || echo "RequiresMountsFor=$data"
    printf '%s\n' "" "[Service]"
    [[ ${OS[autorestart]} == false ]] || echo "Restart=on-failure"
    [[ -z ${OS[ram]} ]] || echo "MemoryMax=${OS[ram]}"
  } > "$OS_WORK/dropin"
  os_put "$OS_WORK/dropin" "$OS_DROPIN/hq.conf" 0644
  root systemctl daemon-reload
  if [[ ${OS[autorestart]} == true ]]; then
    root systemctl enable "$OS_UNIT"
  else
    root systemctl disable "$OS_UNIT" || true
  fi

  # ufw drops the machine's dhcp requests and its outbound traffic
  if grep -qs '^ENABLED=yes' /etc/ufw/ufw.conf; then
    root ufw allow in on "ve-$OS_NAME" to any port 67 proto udp
    root ufw route allow in on "ve-$OS_NAME"
  fi

  if [[ -e $OS_WORK/changed ]] || ! systemctl is-active --quiet "$OS_UNIT"; then
    root systemctl restart "$OS_UNIT"
    os_result "started"
  else
    os_result "running, nothing changed"
  fi
}

# the dhcp address, the link-local one until there is one
os_address() {
  machinectl status "$OS_NAME" 2> /dev/null | awk '
    /Address:/ { seen = 1 }
    seen { for (i = 1; i <= NF; i++) if ($i ~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/) { if ($i !~ /^169\.254\./) { print $i; found = 1; exit } else if (!fallback) fallback = $i } }
    END { if (!found && fallback) { print fallback; found = 1 } exit !found }'
}

os_url() { local address; address=$(os_address) && echo "http://$address:3000"; }

# first boot runs the migrations
os_wait() {
  local url tries
  for ((tries = 0; tries < 450; tries++)); do
    if url=$(os_url) && curl -fsS -m 5 -o /dev/null "$url/api/v1/healthz/readiness" 2> /dev/null; then
      os_result "up"
      return 0
    fi
    systemctl is-active --quiet "$OS_UNIT" || { echo "the machine stopped, see machinectl status $OS_NAME"; return 1; }
    sleep 2
  done
  echo "hq did not answer in 15 minutes${url:+ at $url}, see ./setup.sh os logs"
  return 1
}

os_secret() { root sed -n "s/^$1=//p" "$OS_SECRETS" | sed "s/^'\(.*\)'\$/\1/" | tail -n 1; }

# link and operator. the password in the run that generated it
os_show() {
  local url
  url=$(os_url) || die "machine $OS_NAME has no address, see machinectl status $OS_NAME"
  say "\n  ${BOLD}$url${NC}"
  printf '  account   %s\n' "$(os_secret FIRST_SUPERUSER)"
  [[ ! -e $OS_WORK/generated ]] || printf '  password  %s\n' "$(os_secret FIRST_SUPERUSER_PASSWORD)"
  say "\n${DIM}  ./setup.sh os account   your own email and password${NC}"
  local absent; absent=$(root cat "${OS[data]}/hq/absent" 2> /dev/null) || absent=''
  [[ -z $absent ]] || say "${DIM}  not in hq-os yet: $absent${NC}"
  [[ ! -e $OS_WORK/problem ]] || warn "  $(< "$OS_WORK/problem")"
}

# commands

os_begin() {
  mkdir -p .store/os
  : > "$OS_LOG"
  OS_WORK=$(mktemp -d /var/tmp/hq-setup.XXXXXX)
  mkdir "$OS_WORK/mnt"
  trap 'os_end; __cleanup' EXIT
  if [[ $EUID -ne 0 ]]; then
    must "needs root, no sudo found" has sudo
    must "needs root" sudo -v
    # the build outlasts sudo's timeout
    ( while kill -0 "$$" 2> /dev/null; do sudo -n -v 2> /dev/null || exit; sleep 50; done ) &
    OS_KEEPALIVE=$!
  fi
}

os_end() {
  [[ -z $OS_KEEPALIVE ]] || kill "$OS_KEEPALIVE" 2> /dev/null || true
  [[ -n $OS_WORK ]] || return 0
  if mountpoint -q "$OS_WORK/mnt"; then root umount "$OS_WORK/mnt" || true; fi
  rmdir "$OS_WORK/mnt" 2> /dev/null && rm -rf "$OS_WORK"
}

os_summary() {
  local ram=${OS[ram]}
  [[ -n $ram ]] || ram="$(awk '/MemTotal/ { printf "%.0fG", $2 / 1048576 }' /proc/meminfo) ram"
  say "\n  ${BOLD}HQ-OS${NC}  ${OS[platform]}, $(host_cpus) cpus, $ram${OS[disk]:+, ${OS[disk]} disk}, data ${OS[data]}\n"
}

os_up() {
  must "curl is missing" has curl
  # the machine gets its address from networkd on the host
  must "systemd-networkd is not running on this host" systemctl is-active --quiet systemd-networkd
  os_summary
  os_begin
  os_step os os_image
  os_step machine os_machine
  os_step hq os_wait
  os_show
}

os_plan() {
  os_summary
  local step=0
  plan() { step=$((step + 1)); printf '  %d  %s\n' "$step" "$1"; }
  case $OS_SOURCE in
    given) plan "image from $HQ_IMAGE" ;;
    fetch) plan "pull the image from $HQ_IMAGE" ;;
    build) plan "build the image from this checkout" ;;
    release) plan "pull the image from the release" ;;
  esac
  has systemd-nspawn || plan "install systemd-container"
  plan "write $OS_IMAGE"
  [[ -z ${OS[disk]} ]] || plan "data on $OS_DISK, ${OS[disk]}"
  plan "copy $CONF_FILE to ${OS[data]}/hq"
  plan "write $OS_SETTINGS"
  ! grep -qs '^ENABLED=yes' /etc/ufw/ufw.conf || plan "ufw: allow dhcp and outbound traffic for ve-$OS_NAME"
  plan "start machine $OS_NAME, wait for hq"
  plan "print the link and the operator"
}

os_running() { must "machine $OS_NAME is not running, start it with ./setup.sh os" systemctl is-active --quiet "$OS_UNIT"; }

os_account() {
  os_running
  must "os account asks on a terminal" [ "$INTERACTIVE_TTY" = true ]
  os_begin
  root machinectl shell "$OS_NAME" "$OS_BIN/hq-account"
  os_show
}

os_open() {
  os_running
  local url; url=$(os_url) || die "machine $OS_NAME has no address, see machinectl status $OS_NAME"
  if [[ -n ${DISPLAY:-}${WAYLAND_DISPLAY:-} ]] && has xdg-open; then (xdg-open "$url" > /dev/null 2>&1 &); fi
  say "  ${BOLD}$url${NC}"
}

os_remove() {
  ! $INTERACTIVE_TTY || confirm "remove machine $OS_NAME? data stays in ${OS[data]}" || return 0
  root systemctl disable --now "$OS_UNIT" 2> /dev/null || true
  if grep -qs '^ENABLED=yes' /etc/ufw/ufw.conf; then
    root ufw delete allow in on "ve-$OS_NAME" to any port 67 proto udp > /dev/null 2>&1 || true
    root ufw route delete allow in on "ve-$OS_NAME" > /dev/null 2>&1 || true
  fi
  root rm -f "$OS_IMAGE" "$OS_IMAGE.previous" "$OS_SETTINGS" "$OS_DROPIN/hq.conf"
  root rmdir "$OS_DROPIN" 2> /dev/null || true
  root systemctl daemon-reload
  ok "machine $OS_NAME removed, data left in ${OS[data]}"
}

os_main() {
  ensure_conf
  os_config
  case ${1:-up} in
    up) os_up ;;
    plan) os_plan ;;
    account) os_account ;;
    open) os_open ;;
    logs) root journalctl -M "$OS_NAME" -f -n 100 ${2:+-u "hq-$2"} ;;
    stop) root systemctl stop "$OS_UNIT"; ok "machine $OS_NAME stopped" ;;
    remove) os_remove ;;
    -h | --help) usage ;;
    *) die "usage: ./setup.sh os [plan | account | open | logs [backend|worker|frontend] | stop | remove]" ;;
  esac
}

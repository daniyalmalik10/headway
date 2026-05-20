#!/usr/bin/env bash
# Keep asking Oracle for an Always Free Arm VM until there is capacity, then print its IP.
#   ./deploy/oci/grab_vm.sh --check   check settings and free limits, create nothing
#   ./deploy/oci/grab_vm.sh           run until a VM exists
# Settings come from the environment or deploy/oci/.env (see .env.example there).
# Works with the bash 3.2 that macOS ships.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
state=${HEADWAY_OCI_STATE:-$HOME/.local/state/headway-oci}
vm_name=headway
# The limits of Oracle's Always Free tier, for the whole tenancy.
free_shape=VM.Standard.A1.Flex
free_ocpus=2 free_memory_gb=12 free_disk_gb=200

log() { printf '%s %s\n' "$(date '+%F %T')" "$*"; }
die() { log "STOP: $*" >&2; exit 1; }

# ------------------------------------------------------------------ settings
env_file=${HEADWAY_OCI_ENV:-$here/.env}
if [[ -f $env_file ]]; then
  # Parsed, not sourced, so a value can never run as code.
  while IFS= read -r line || [[ -n $line ]]; do
    [[ $line =~ ^(OCI_[A-Z_]+|SSH_PUBLIC_KEY_PATH|HEADWAY_[A-Z_]+|RETRY_INTERVAL_S)=(.*)$ ]] || continue
    key=${BASH_REMATCH[1]} value=${BASH_REMATCH[2]}
    [[ -n ${!key:-} ]] || export "$key=$value"
  done < "$env_file"
fi

region=${OCI_REGION:-eu-frankfurt-1}
shape=${OCI_SHAPE:-$free_shape}
ocpus=${OCI_OCPUS:-1} memory_gb=${OCI_MEMORY_GB:-6} disk_gb=${OCI_BOOT_VOLUME_GB:-50}
interval=${RETRY_INTERVAL_S:-300} ad_pause=${AD_PAUSE_S:-10} poll=${POLL_S:-10}
repo_url=${HEADWAY_REPO_URL:-https://github.com/daniyalmalik10/headway.git}
branch=${HEADWAY_BRANCH:-main}

check_settings() {
  local name n
  for name in oci jq; do command -v "$name" >/dev/null || die "$name is not installed"; done
  [[ $shape == "$free_shape" ]] || die "shape $shape refused: only $free_shape is Always Free and big enough"
  for n in "$ocpus" "$memory_gb" "$disk_gb"; do
    [[ $n =~ ^[1-9][0-9]*$ ]] || die "OCPUs, memory and disk must be whole numbers, got '$n'"
  done
  [[ $disk_gb -ge 50 ]] || die "the boot volume must be at least 50 GB"
  for name in OCI_COMPARTMENT_ID OCI_SUBNET_ID OCI_IMAGE_ID SSH_PUBLIC_KEY_PATH HEADWAY_USER_AGENT; do
    [[ -n ${!name:-} ]] || die "$name is not set"
  done
  key_path=$SSH_PUBLIC_KEY_PATH
  # shellcheck disable=SC2088  # matching a literal ~ from the .env file
  [[ ${key_path:0:2} != "~/" ]] || key_path=$HOME/${key_path:2}
  [[ -f $key_path ]] || die "no file at SSH_PUBLIC_KEY_PATH"
  grep -qE '^(ssh-(ed25519|rsa)|ecdsa-)' "$key_path" ||
    die "SSH_PUBLIC_KEY_PATH must be the public key (the .pub file)"
  case $HEADWAY_USER_AGENT in
    *'<'* | *'>'* | *YOUR_EMAIL* | *example.com*) die "HEADWAY_USER_AGENT still has a placeholder" ;;
    *[\"\'\$\#\\\`]*) die "HEADWAY_USER_AGENT must not contain quotes, \$, #, \` or backslashes" ;;
  esac
}

# ------------------------------------------------------------------ Oracle
oci_() { oci --region "$region" "$@"; }

# Fails if what already exists plus this VM would go over the free limits.
check_free_limits() {
  local home image ids id doc used_cpu=$ocpus used_mem=$memory_gb used_disk=$disk_gb kind
  home=$(oci_ iam region-subscription list | jq -r '.data[] | select(."is-home-region") | ."region-name"') ||
    die "cannot log in to Oracle; check ~/.oci/config"
  [[ $home == "$region" ]] || die "home region is '$home', but Always Free VMs only run there, not in $region"

  image=$(oci_ compute image get --image-id "$OCI_IMAGE_ID" |
    jq -r '.data | [."operating-system", ."operating-system-version", ."display-name"] | join(" ")') ||
    die "cannot read OCI_IMAGE_ID"
  [[ $image == "Canonical Ubuntu 24.04"*aarch64* ]] || die "the image must be Ubuntu 24.04 aarch64, got '$image'"

  ids=$(search instance) || die "cannot list existing VMs"
  for id in $ids; do
    doc=$(oci_ compute instance get --instance-id "$id") || die "cannot read an existing VM"
    read -r c m <<<"$(jq -r --arg s "$free_shape" '.data
      | if .shape == $s and ."lifecycle-state" != "TERMINATED"
        then "\(."shape-config".ocpus) \(."shape-config"."memory-in-gbs")" else "0 0" end' <<<"$doc")"
    used_cpu=$(add "$used_cpu" "$c") used_mem=$(add "$used_mem" "$m")
  done
  for kind in boot-volume volume; do
    ids=$(search "${kind/-/}") || die "cannot list existing disks"
    for id in $ids; do
      m=$(oci_ bv "$kind" get "--$kind-id" "$id" |
        jq -r '.data | if ."lifecycle-state" == "TERMINATED" then 0 else ."size-in-gbs" end') ||
        die "cannot read an existing disk"
      used_disk=$(add "$used_disk" "$m")
    done
  done
  at_most "$used_cpu" $free_ocpus || die "would use $used_cpu OCPUs in total; Always Free allows $free_ocpus"
  at_most "$used_mem" $free_memory_gb || die "would use $used_mem GB of memory in total; Always Free allows $free_memory_gb"
  at_most "$used_disk" $free_disk_gb || die "would use $used_disk GB of disk in total; Always Free allows $free_disk_gb"
  log "within Always Free: $used_cpu/$free_ocpus OCPU, $used_mem/$free_memory_gb GB memory, $used_disk/$free_disk_gb GB disk"
}

search() {
  oci_ search resource structured-search --limit 1000 \
    --query-text "query $1 resources where lifeCycleState != 'TERMINATED'" | jq -r '.data.items[].identifier'
}
add() { awk -v a="$1" -v b="$2" 'BEGIN { print a + b }'; }
at_most() { awk -v a="$1" -v b="$2" 'BEGIN { exit !(a <= b) }'; }

# Prints the id of our VM if there is one. Fails if Oracle cannot be asked.
find_vm() {
  local doc
  doc=$(oci_ compute instance list --compartment-id "$OCI_COMPARTMENT_ID" --display-name "$vm_name" --all) || return 1
  [[ -n $doc ]] || return 0  # the CLI prints nothing for an empty list
  jq -r '[.data[] | select(."lifecycle-state" | test("^TERMINAT") | not) | .id][0] // empty' <<<"$doc"
}

render_cloud_init() {
  local settings
  settings=$(printf 'HEADWAY_USER_AGENT=%s\nHEADWAY_REPO_URL=%s\nHEADWAY_BRANCH=%s\n' \
    "$HEADWAY_USER_AGENT" "$repo_url" "$branch" | base64 | tr -d '\n')
  sed "s|__HEADWAY_SETTINGS_B64__|$settings|" "$here/cloud-init.yaml"
}

# Tries one availability domain. Returns 0 launched, 10 no capacity, 11 try later, 1 hopeless.
launch() {
  local err=$state/launch.err
  if oci_ --no-retry compute instance launch \
    --availability-domain "$1" --compartment-id "$OCI_COMPARTMENT_ID" --display-name "$vm_name" \
    --shape "$shape" --shape-config "{\"ocpus\": $ocpus, \"memoryInGBs\": $memory_gb}" \
    --image-id "$OCI_IMAGE_ID" --boot-volume-size-in-gbs "$disk_gb" \
    --subnet-id "$OCI_SUBNET_ID" --assign-public-ip true \
    --ssh-authorized-keys-file "$key_path" --user-data-file "$state/cloud-init.yaml" \
    >/dev/null 2>"$err"; then
    return 0
  fi
  if grep -qiE 'out of (host )?capacity' "$err"; then return 10; fi
  if grep -qiE '"status": (429|5[0-9][0-9])|TooManyRequests|timed? ?out|ConnectionError|RequestException|Max retries' "$err"; then
    return 11
  fi
  return 1
}

report_vm() {
  local id=$1 vm_state="" ip="" _
  log "VM exists, waiting for it to run"
  for _ in $(seq 60); do
    vm_state=$(oci_ compute instance get --instance-id "$id" | jq -r '.data."lifecycle-state"') || vm_state=unknown
    if [[ $vm_state == RUNNING ]]; then
      ip=$(oci_ compute instance list-vnics --instance-id "$id" | jq -r '.data[0]."public-ip" // empty') || ip=""
      [[ -z $ip ]] || break
    fi
    sleep "$poll"
  done
  [[ -n $ip ]] || die "the VM exists but has no public IP yet (state: $vm_state); run this script again to see it"
  printf '%s\n' "$ip" > "$state/ip"
  local key=${key_path%.pub}
  log "PUBLIC IP: $ip"
  cat <<EOF

First boot takes a while to install and build. To follow it:
  ssh -i $key ubuntu@$ip 'cloud-init status --wait; tail -n 20 /var/log/headway-setup.log'
To open Headway at http://localhost:8000 (stop your local copy first):
  ssh -i $key -N -L 8000:localhost:8000 ubuntu@$ip
EOF
}

# ------------------------------------------------------------------ main
[[ $# -eq 0 || ( $# -eq 1 && $1 == --check ) ]] || { echo "usage: $0 [--check]" >&2; exit 2; }
check_settings
umask 077
mkdir -p "$state"

id=$(find_vm) || die "cannot list VMs; check ~/.oci/config and OCI_COMPARTMENT_ID"
if [[ -n $id ]]; then
  log "a VM named $vm_name already exists, so none will be created"
  report_vm "$id"
  exit 0
fi
check_free_limits
ads=$(oci_ iam availability-domain list --compartment-id "$OCI_COMPARTMENT_ID" | jq -r '.data[].name') ||
  die "cannot list availability domains"
[[ -n $ads ]] || die "no availability domains found"
log "availability domains: $(echo "$ads" | tr '\n' ' ')"
if [[ ${1:-} == --check ]]; then log "all checks passed; nothing was created"; exit 0; fi

lock=$state/lock
if ! mkdir "$lock" 2>/dev/null; then
  old=$(cat "$lock/pid" 2>/dev/null || true)
  if [[ -n $old ]] && kill -0 "$old" 2>/dev/null; then die "already running as process $old"; fi
  log "removing the lock of a run that is gone"
fi
echo $$ > "$lock/pid"
trap 'rm -rf "$lock" "$state/cloud-init.yaml" "$state/launch.err"' EXIT
trap 'log "stopped"; exit 130' INT TERM
render_cloud_init > "$state/cloud-init.yaml"

round=0 extra=0
while true; do
  round=$((round + 1))
  for ad in $ads; do
    # A request that timed out may still have worked, so look before every launch.
    if ! id=$(find_vm 2>/dev/null); then log "round $round: cannot reach Oracle"; extra=$interval; break; fi
    if [[ -n $id ]]; then report_vm "$id"; exit 0; fi
    rc=0; launch "$ad" || rc=$?
    case $rc in
      0) log "round $round, $ad: launched"; extra=0 ;;
      10) log "round $round, $ad: no capacity"; extra=0 ;;
      11)
        log "round $round, $ad: Oracle is busy or unreachable"
        extra=$((extra > 0 ? extra * 2 : interval)); [[ $extra -le 1800 ]] || extra=1800
        break ;;
      *) cat "$state/launch.err" >&2; die "Oracle refused the request, and retrying cannot fix that" ;;
    esac
    if [[ $rc -eq 0 ]]; then
      for _ in 1 2 3 4 5 6; do
        id=$(find_vm 2>/dev/null) || id=""
        if [[ -n $id ]]; then report_vm "$id"; exit 0; fi
        sleep "$poll"
      done
      die "launched, but the VM is not listed yet; run this script again to see it"
    fi
    sleep "$ad_pause"
  done
  log "next round in $((interval + extra)) s"
  sleep $((interval + extra)) &
  wait $!
done

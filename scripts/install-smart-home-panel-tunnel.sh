#!/usr/bin/env bash
# Install only the new Samsung -> VPS loopback reverse-forward boundary.
set -Eeuo pipefail
umask 077

readonly TUNNEL_USER=smart-home-panel-tunnel
readonly TUNNEL_HOME=/var/lib/smart-home-panel-tunnel
readonly SSHD_CONFIG=/etc/ssh/sshd_config
readonly TUNNEL_CONFIG=/etc/ssh/smart-home-panel-tunnel.conf
readonly BEGIN_MARKER='# BEGIN SMART HOME PANEL TUNNEL'
readonly END_MARKER='# END SMART HOME PANEL TUNNEL'

fail() { printf 'error: %s\n' "$1" >&2; exit "${2:-1}"; }
usage() {
    cat <<'EOF'
Usage: install-smart-home-panel-tunnel.sh [--dry-run] < samsung-public-key.pub

Creates a dedicated key-only SSH account allowing one remote TCP listener:
127.0.0.1:18787. It does not change the existing Control Center tunnel account.
--dry-run prints the intended SSH restrictions without changing the host.
EOF
}
config_text() {
    cat <<'EOF'
# Managed by AliceTG_Bot/scripts/install-smart-home-panel-tunnel.sh
Match User smart-home-panel-tunnel
    AuthenticationMethods publickey
    PubkeyAuthentication yes
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    AllowTcpForwarding remote
    AllowStreamLocalForwarding no
    PermitOpen none
    PermitListen 127.0.0.1:18787
    GatewayPorts no
    AllowAgentForwarding no
    X11Forwarding no
    PermitTTY no
    PermitTunnel no
    PermitUserRC no
    MaxSessions 0
EOF
}
case "${1:-}" in
    --dry-run) [[ $# == 1 ]] || fail 'unexpected argument' 64; config_text; exit 0 ;;
    -h|--help) usage; exit 0 ;;
    '') [[ $# == 0 ]] || fail 'unexpected argument' 64 ;;
    *) fail 'unexpected argument' 64 ;;
esac

[[ ${EUID:-$(id -u)} == 0 ]] || fail 'run as root' 77
[[ -f "$SSHD_CONFIG" && ! -L "$SSHD_CONFIG" ]] || fail 'expected a regular sshd_config file' 78
[[ ! -L "$TUNNEL_CONFIG" ]] || fail 'refusing a symlinked tunnel configuration' 78
command -v sshd >/dev/null || fail 'OpenSSH server is required' 69
command -v ssh-keygen >/dev/null || fail 'ssh-keygen is required' 69
command -v flock >/dev/null || fail 'flock is required' 69
exec 9>/run/lock/smart-home-panel-tunnel.lock
flock -n 9 || fail 'another panel tunnel installation is running' 69
IFS= read -r public_key || [[ -n "${public_key:-}" ]] || fail 'provide one Ed25519 public key on stdin' 64
public_key="${public_key%$'\r'}"
[[ "$public_key" =~ ^ssh-ed25519[[:space:]][A-Za-z0-9+/=]+([[:space:]][^[:cntrl:]]*)?$ ]] || fail 'invalid Ed25519 public key' 64
if IFS= read -r extra_line || [[ -n "${extra_line:-}" ]]; then fail 'provide exactly one public key line' 64; fi

work_dir="$(mktemp -d)"
rollback_needed=false
main_installed=false
reload_attempted=false
had_tunnel=false
had_keys=false
authorized_keys="$TUNNEL_HOME/.ssh/authorized_keys"
reload_sshd() {
    if command -v systemctl >/dev/null; then
        systemctl reload ssh >/dev/null 2>&1 || systemctl reload sshd >/dev/null 2>&1
    else
        service ssh reload >/dev/null 2>&1 || service sshd reload >/dev/null 2>&1
    fi
}
cleanup() {
    local result=$?
    set +e
    if [[ "$rollback_needed" == true ]]; then
        if [[ "$main_installed" == true ]]; then cp -p "$work_dir/sshd_config.before" "$SSHD_CONFIG"; fi
        if [[ "$had_tunnel" == true ]]; then cp -p "$work_dir/tunnel.before" "$TUNNEL_CONFIG"; else rm -f "$TUNNEL_CONFIG"; fi
        if [[ "$had_keys" == true ]]; then cp -p "$work_dir/keys.before" "$authorized_keys"; else rm -f "$authorized_keys"; fi
        if [[ "$reload_attempted" == true ]]; then
            if ! sshd -t >/dev/null 2>&1 || ! reload_sshd; then
                printf 'error: restored SSH files, but could not confirm the daemon reloaded them; inspect SSH through an existing administrative session.\n' >&2
            fi
        fi
    fi
    rm -rf "$work_dir"
    return "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP
printf '%s\n' "$public_key" > "$work_dir/key.pub"
ssh-keygen -l -f "$work_dir/key.pub" >/dev/null 2>&1 || fail 'invalid Ed25519 key encoding' 64

if id "$TUNNEL_USER" >/dev/null 2>&1; then
    [[ "$(getent passwd "$TUNNEL_USER" | cut -d: -f6)" == "$TUNNEL_HOME" ]] || fail 'existing tunnel account has an unexpected home' 78
    [[ "$(getent passwd "$TUNNEL_USER" | cut -d: -f7)" == /usr/sbin/nologin ]] || fail 'existing tunnel account has an unexpected shell' 78
    (( $(id -u "$TUNNEL_USER") >= 100 )) || fail 'refusing to alter a privileged account' 78
else
    # '*' is an unusable password, while avoiding a leading '!' account lock
    # that can also deny public-key SSH when the server does not use PAM.
    useradd --system --create-home --home-dir "$TUNNEL_HOME" --shell /usr/sbin/nologin --password '*' "$TUNNEL_USER"
fi
group="$(id -gn "$TUNNEL_USER")"
[[ ! -L "$TUNNEL_HOME/.ssh" && ! -L "$authorized_keys" ]] || fail 'refusing symlinked SSH state' 78
install -d -m 700 -o "$TUNNEL_USER" -g "$group" "$TUNNEL_HOME/.ssh"
cp -p "$SSHD_CONFIG" "$work_dir/sshd_config.before"
if [[ -f "$TUNNEL_CONFIG" ]]; then cp -p "$TUNNEL_CONFIG" "$work_dir/tunnel.before"; had_tunnel=true; fi
if [[ -f "$authorized_keys" ]]; then cp -p "$authorized_keys" "$work_dir/keys.before"; had_keys=true; fi
rollback_needed=true

# This is a dedicated account: exactly one managed key, no inherited admin keys.
printf 'restrict,port-forwarding,permitlisten="127.0.0.1:18787" %s\n' "$public_key" > "$work_dir/authorized_keys"
install -m 600 -o "$TUNNEL_USER" -g "$group" "$work_dir/authorized_keys" "$authorized_keys"
config_text > "$work_dir/tunnel.conf"
install -m 600 -o root -g root "$work_dir/tunnel.conf" "$TUNNEL_CONFIG"

# Include at EOF so global directives later in the main file cannot become
# part of a Match block. Preserve all unrelated SSH configuration verbatim.
awk -v begin="$BEGIN_MARKER" -v end="$END_MARKER" '
    $0 == begin { managed=1; next }
    $0 == end { managed=0; next }
    !managed { print }
    END { if (managed) exit 1 }
' "$SSHD_CONFIG" > "$work_dir/sshd_config.candidate" || fail 'unclosed existing managed configuration block' 78
{
    printf '\n%s\n' "$BEGIN_MARKER"
    printf 'Match all\nInclude %s\n' "$TUNNEL_CONFIG"
    printf '%s\n' "$END_MARKER"
} >> "$work_dir/sshd_config.candidate"

sshd -t -f "$work_dir/sshd_config.candidate" || fail 'sshd rejected the candidate configuration' 78
effective="$(sshd -T -f "$work_dir/sshd_config.candidate" -C "user=$TUNNEL_USER,host=localhost,addr=127.0.0.1")"
for setting in 'authenticationmethods publickey' 'pubkeyauthentication yes' 'allowtcpforwarding remote' 'allowstreamlocalforwarding no' 'permitopen none' 'permitlisten 127.0.0.1:18787' 'gatewayports no' 'maxsessions 0' 'passwordauthentication no' 'kbdinteractiveauthentication no' 'allowagentforwarding no' 'x11forwarding no' 'permittty no' 'permittunnel no' 'permituserrc no'; do
    [[ $'\n'"$effective"$'\n' == *$'\n'"$setting"$'\n'* ]] || fail 'existing SSH policy conflicts with the required tunnel restrictions' 78
done
cmp -s "$work_dir/sshd_config.before" "$SSHD_CONFIG" || fail 'sshd_config changed during validation; refusing to overwrite concurrent edits' 78
main_installed=true
install -m 600 -o root -g root "$work_dir/sshd_config.candidate" "$SSHD_CONFIG"
sshd -t || fail 'sshd rejected installed configuration' 78
reload_attempted=true
reload_sshd || fail 'could not reload the SSH service; restoring configuration' 69
rollback_needed=false
printf 'Installed dedicated reverse tunnel account. Allowed listener: 127.0.0.1:18787.\n'

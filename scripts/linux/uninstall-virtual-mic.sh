#!/usr/bin/env bash
# Removes what install-virtual-mic.sh installed for the current user. Idempotent; no root.
set -euo pipefail

CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
PIPEWIRE_DROP_IN="$CONFIG_HOME/pipewire/pipewire.conf.d/90-hushcore-virtual-mic.conf"
PULSE_DIR="$CONFIG_HOME/pulse"
PULSE_INCLUDE="$PULSE_DIR/hushcore-virtual-mic.pa"
PULSE_DEFAULT="$PULSE_DIR/default.pa"
BEGIN_MARK="# >>> hushcore virtual microphone >>>"
END_MARK="# <<< hushcore virtual microphone <<<"

if [ "$(id -u)" -eq 0 ]; then
    echo "uninstall-virtual-mic: run as your normal user, not root" >&2
    exit 1
fi

pactl_ok() {
    command -v pactl >/dev/null 2>&1 && pactl info >/dev/null 2>&1
}

# Unloads modules that create or remap the pair by name (on-demand or from PulseAudio's include).
# Compares whole arguments, so a user's own "hushcore_sink2" or a loopback onto the pair is kept.
unload_pulse_modules() {
    local index name args
    while read -r index name args; do
        case "$name $args " in
            "module-null-sink "*"sink_name=hushcore_sink "*|"module-remap-source "*"source_name=hushcore_mic "*)
                pactl unload-module "$index" || true
                ;;
        esac
    done < <(pactl list short modules 2>/dev/null)
}

# Returns 1 and keeps the included file when the block cannot be removed, because PulseAudio would
# then look for a file that is gone. That includes marks that do not pair up: what belongs to the
# user's own configuration is unknown then. `set -e` does not apply in here, as the caller uses ||.
remove_pulse_include() {
    if [ -f "$PULSE_DEFAULT" ] && grep -qxF -e "$BEGIN_MARK" -e "$END_MARK" "$PULSE_DEFAULT"; then
        local tmp
        tmp="$(mktemp "$PULSE_DIR/default.pa.XXXXXX")" || return 1
        if ! awk -v b="$BEGIN_MARK" -v e="$END_MARK" '
            $0 == b { if (skip) exit bad = 1; skip = 1; next }
            $0 == e { if (!skip) exit bad = 1; skip = 0; next }
            !skip
            END { exit (bad || skip) }
        ' "$PULSE_DEFAULT" >"$tmp"; then
            rm -f "$tmp"
            echo "uninstall-virtual-mic: the HushCore block in $PULSE_DEFAULT is damaged; the file was not" \
                 "changed. Delete the lines between and including \"$BEGIN_MARK\" and \"$END_MARK\"," \
                 "then run this again." >&2
            return 1
        fi
        if ! mv "$tmp" "$PULSE_DEFAULT"; then
            rm -f "$tmp"
            echo "uninstall-virtual-mic: $PULSE_DEFAULT could not be changed" >&2
            return 1
        fi
        echo "uninstall-virtual-mic: removed the include block from $PULSE_DEFAULT"
    fi
    if [ -f "$PULSE_INCLUDE" ]; then
        rm -f "$PULSE_INCLUDE" || return 1
        echo "uninstall-virtual-mic: removed $PULSE_INCLUDE"
    fi
}

remove_pipewire_drop_in() {
    if [ -f "$PIPEWIRE_DROP_IN" ]; then
        rm -f "$PIPEWIRE_DROP_IN"
        echo "uninstall-virtual-mic: removed $PIPEWIRE_DROP_IN"
        if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
            systemctl --user restart pipewire pipewire-pulse wireplumber
            echo "uninstall-virtual-mic: restarted the user audio services"
        else
            echo "uninstall-virtual-mic: restart PipeWire (or log out and back in) to drop the device" >&2
        fi
    fi
}

# Both servers' files and modules, whichever runs now: pipewire-pulse accepts the same modules, and
# the system may have switched servers since the install.
status=0
if pactl_ok; then
    unload_pulse_modules
fi
remove_pulse_include || status=1
remove_pipewire_drop_in

if pactl_ok; then
    if pactl list short sinks | awk -F'\t' '$2 == "hushcore_sink" { found = 1 } END { exit !found }' ||
        pactl list short sources | awk -F'\t' '$2 == "hushcore_mic" { found = 1 } END { exit !found }'; then
        echo "uninstall-virtual-mic: HushCore devices are still loaded in this session; they disappear on the next audio restart" >&2
    else
        echo "uninstall-virtual-mic: no HushCore devices are loaded"
    fi
fi
exit "$status"

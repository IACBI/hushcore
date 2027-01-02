#!/usr/bin/env bash
# Runs the engine against real ALSA drivers in a Debian virtual machine: a kernel loopback card as the
# microphone, and an emulated USB sound card as the output, which is unplugged. The machine also sleeps once.
# A container cannot do this, because it has no sound drivers of its own.
#
#   bash tools/linux-vm/run.sh <engine binary>
#
# Needs Linux with KVM, qemu-system-x86, qemu-utils, cloud-image-utils, curl and ssh.
set -euo pipefail

ENGINE="$(realpath "$1")"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMAGE_URL=https://cloud.debian.org/images/cloud/trixie/20261231-2709/debian-13-generic-amd64-20261231-2709.qcow2
IMAGE_SHA512=4fdebd4ab7a53cbda68137f4831551c8d64b0560ec406506bce3d4ecd515b75353ded910e9eb051144d2ef2b4e74d05221c2e6eb5c5b29dcdc9e30ffb88d9ab4
WORK="$(mktemp -d)"
VM=""

cleanup() {
    status=$?
    [ "$status" -eq 0 ] || grep -v cloud-init "$WORK/console.log" 2>/dev/null | tail -n 30 || true
    [ -z "$VM" ] || kill "$VM" 2>/dev/null || true
    rm -rf "$WORK"
}
trap cleanup EXIT

curl -fsSL --retry 3 -o "$WORK/base.qcow2" "$IMAGE_URL"
echo "$IMAGE_SHA512  $WORK/base.qcow2" | sha512sum --check --quiet
qemu-img create -q -f qcow2 -F qcow2 -b "$WORK/base.qcow2" "$WORK/disk.qcow2" 10G

ssh-keygen -q -t ed25519 -N "" -f "$WORK/key"
cat > "$WORK/user-data" <<DATA
#cloud-config
users:
  - name: hush
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    groups: [audio]
    ssh_authorized_keys: ["$(cat "$WORK/key.pub")"]
package_update: true
packages: [pipewire, pipewire-pulse, pipewire-alsa, wireplumber, pulseaudio-utils, alsa-utils, libpulse0, python3-numpy]
DATA
echo "instance-id: hushcore" > "$WORK/meta-data"
cloud-localds "$WORK/seed.iso" "$WORK/user-data" "$WORK/meta-data"

qemu-system-x86_64 -machine q35,accel=kvm -global ICH9-LPC.disable_s3=0 -cpu host -smp 2 -m 2048 \
    -display none -serial "file:$WORK/console.log" -qmp "unix:$WORK/qmp,server=on,wait=off" \
    -drive "file=$WORK/disk.qcow2,if=virtio" -drive "file=$WORK/seed.iso,if=virtio,format=raw" \
    -nic user,model=virtio,hostfwd=tcp:127.0.0.1:2222-:22 \
    -audiodev none,id=sound -device qemu-xhci,id=usb -device usb-audio,id=card,bus=usb.0,audiodev=sound &
VM=$!

vm() { ssh -q -i "$WORK/key" -p 2222 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=5 \
    -o ServerAliveInterval=5 hush@127.0.0.1 "$@"; }

for _ in $(seq 60); do vm true 2>/dev/null && break; sleep 2; done
vm 'sudo cloud-init status --wait >/dev/null; uname -r; command -v pipewire pactl aplay >/dev/null'
tar -C "$REPO" -cf - scripts/linux driver/linux tools | vm 'mkdir -p repo && tar -C repo -xf -'
vm 'cat > engine && chmod +x engine' < "$ENGINE"
vm 'set -e
    sudo modprobe snd-aloop
    cat /proc/asound/cards
    sudo loginctl enable-linger hush
    systemctl --user restart pipewire wireplumber pipewire-pulse
    pactl info >/dev/null
    bash repo/scripts/linux/install-virtual-mic.sh
    systemctl --user restart pipewire wireplumber pipewire-pulse
    sleep 2
    ./engine virtual-device'

# The test asks for what only the host can do by printing a line, and goes on when the file exists.
vm 'python3 -u repo/tools/linux-vm/hardware.py --engine ./engine --repo repo' | while IFS= read -r line; do
    case "$line" in
        HOST:unplug) python3 "$REPO/tools/linux-vm/qmp.py" "$WORK/qmp" unplug; vm 'touch host-done' </dev/null ;;
        HOST:plug) python3 "$REPO/tools/linux-vm/qmp.py" "$WORK/qmp" plug; vm 'touch host-done' </dev/null ;;
        *) printf '%s\n' "$line" ;;
    esac
done

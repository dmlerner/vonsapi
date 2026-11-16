#!/bin/bash
# Start the "Vons Emulator" Genymotion VM headlessly (Xvfb), wait for Android, pin a phone-shaped screen.
# Genymotion is QEMU-based: stop any KVM AVD first.
set -e
VM_NAME="${1:-Vons Emulator}"
GMTOOL="${GMTOOL:-$HOME/genymotion/gmtool}"
if $GMTOOL admin list | grep -q "On.*${VM_NAME}"; then echo "'${VM_NAME}' already running"; exit 0; fi
find_display() {
    for n in $(seq 99 109); do
        xdpyinfo -display ":$n" >/dev/null 2>&1 && { echo $n; return; }
        pgrep -f "Xvfb :$n\b" >/dev/null && continue
        Xvfb ":$n" -screen 0 1080x2280x24 >/tmp/xvfb-$n.log 2>&1 &
        sleep 2; xdpyinfo -display ":$n" >/dev/null 2>&1 && { echo $n; return; }
    done; return 1
}
export DISPLAY=:$(find_display); echo "display $DISPLAY"
openbox >/dev/null 2>&1 &
$GMTOOL admin start "$VM_NAME" &
for i in $(seq 1 90); do $GMTOOL admin list | grep -q "On.*${VM_NAME}" && break; sleep 1; done
SERIAL=$($GMTOOL admin list | grep "On.*${VM_NAME}" | awk -F'|' '{gsub(/ /,"",$2); print $2}')
echo "serial $SERIAL"; adb connect "$SERIAL" >/dev/null; adb -s "$SERIAL" wait-for-device
for i in $(seq 1 90); do [ "$(adb -s "$SERIAL" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = 1 ] && break; sleep 2; done
adb -s "$SERIAL" shell wm size 540x4000; adb -s "$SERIAL" shell wm density 240  # tall: ~10 search results per accessibility dump
echo "booted: $(adb -s "$SERIAL" shell getprop ro.product.model) $(adb -s "$SERIAL" shell wm size)"

set -euo pipefail
if [[ "$(uname -m)" != aarch64 ]]; then echo 'The x86_64 configuration has no PMBus drivers'; exit 77; fi
dnf -q install -y i2c-tools >/dev/null 2>&1
rmmod ltc4286 i2c-stub 2>/dev/null || true
modprobe i2c-dev
# An emulated I2C chip with the registers of an LTC4286.
modprobe i2c-stub chip_addr=0x40 functionality=0xffffffff
bus="$(i2cdetect -l | awk '/stub/ {sub("i2c-", "", $1); print $1; exit}')"
echo "Bus: $bus"
i2cset -y "$bus" 0x40 0x99 0x4c 0x54 0x43 s                          # Manufacturer LTC
i2cset -y "$bus" 0x40 0x9a 0x4c 0x54 0x43 0x34 0x32 0x38 0x36 s      # Model LTC4286
i2cset -y "$bus" 0x40 0x20 0x40 b                                    # VOUT_MODE: direct
i2cset -y "$bus" 0x40 0x88 15360 w                                   # 15360 / 320 = 48 V
i2cset -y "$bus" 0x40 0x8d 313 w                                     # 313 K = 40 degrees
echo ltc4286 0x40 >"/sys/bus/i2c/devices/i2c-$bus/new_device"
udevadm settle
sleep 3
dmesg | grep -iE 'ltc4286|pmbus' | tail -n 5 || true
lsmod | grep -E 'ltc4286|pmbus' || true
hwmon="$(echo /sys/bus/i2c/devices/"$bus"-0040/hwmon/hwmon*)"
[[ -d "$hwmon" ]] || { echo 'No driver took the sensor'; exit 1; }
grep . "$hwmon"/{name,in1_label,in1_input,temp1_input}
[[ "$(cat "$hwmon/name")" == ltc4286 ]]
[[ "$(cat "$hwmon/in1_input")" == 48000 ]]
[[ "$(cat "$hwmon/temp1_input")" == 40000 ]]
echo 0x40 >"/sys/bus/i2c/devices/i2c-$bus/delete_device"
modprobe -r ltc4286
echo 'Read 48 V and 40 degrees, and unloaded the driver'

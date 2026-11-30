#!/usr/bin/env bash
HA_DIR="/home/keensam04/homelab/homeassistant/config"

# 1. CPU Temperature
cat /sys/devices/platform/coretemp.0/hwmon/hwmon*/temp2_input > "$HA_DIR/cpu_temp.txt" 2>/dev/null

# 2. Battery Percentage & AC Status
cat /sys/class/power_supply/BAT0/capacity > "$HA_DIR/battery_pct.txt" 2>/dev/null
cat /sys/class/power_supply/AC/online > "$HA_DIR/ac_online.txt" 2>/dev/null

# 3. Battery Time Remaining
awk '
  BEGIN {
    getline st < "/sys/class/power_supply/BAT0/status"
    getline now < "/sys/class/power_supply/BAT0/charge_now"
    getline full < "/sys/class/power_supply/BAT0/charge_full"
    getline rate < "/sys/class/power_supply/BAT0/current_now"
    if (st == "Discharging" && rate > 0) {
      mins = int((now / rate) * 60)
      printf "%dh %02dm left\n", int(mins/60), mins%60
    } else if (st == "Charging" && rate > 0) {
      mins = int(((full - now) / rate) * 60)
      printf "%dh %02dm to full\n", int(mins/60), mins%60
    } else {
      print "On AC Power"
    }
  }' > "$HA_DIR/battery_time.txt"

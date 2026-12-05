import gc
import json
import machine
import network
import os
import socket
import sys
import utime

# A soft reboot does not free the ESP32 WiFi driver. Starting it again raises
# OSError: WiFi Out of Memory. Hard-reset once; the next boot has a clean heap.
if machine.reset_cause() == machine.SOFT_RESET:
  print("Soft reboot leaves WiFi memory allocated; hard-resetting.")
  machine.reset()

try:
  import ntptime
except ImportError:
  ntptime = None

try:
  from dht import DHT22
except ImportError:
  DHT22 = None

# ESP32-C3 pin map (see README for wiring)
FAN_GPIO = 21  # drives transistor/MOSFET gate/base (fan low-side switch)
BTN_GPIO = 5  # momentary button to GND
DHT_GPIO = 1  # ASAIR AM2302 / DHT22 data pin

fan_pin = machine.Pin(FAN_GPIO, machine.Pin.OUT, value=0)
btn_pin = machine.Pin(BTN_GPIO, machine.Pin.IN, machine.Pin.PULL_UP)

# Timing Constants (in milliseconds)
SECOND = 1000
MINUTE = 60 * SECOND
DAY_S = 24 * 60 * 60

# Defaults, used until schedule.cfg / settings.cfg are saved from the web page
DEFAULT_MANUAL_MIN = 5  # on-demand run length
MAX_MANUAL_MIN = 1440
DEFAULT_SENSOR_INTERVAL_MIN = 15  # AM2302 is read on this interval; minimum is 5
MIN_SENSOR_INTERVAL_MIN = 5
MAX_SENSOR_INTERVAL_MIN = 60
SENSOR_RETRY_MS = 30 * SECOND  # after a failed read; the AM2302 needs at least 2 s
DEFAULT_LOG_KEEP = 100
MIN_LOG_KEEP = 20
MAX_LOG_KEEP = 250
# Daily board reset from Advanced. Default on at 03:00 local time.
DEFAULT_DAILY_RESET = 1
DEFAULT_DAILY_RESET_HOUR = 3
DEFAULT_DAILY_RESET_MINUTE = 0
DAILY_RESET_GRACE_MS = 5 * MINUTE
DAILY_RESET_WINDOW_S = 60
# Climate history is folded as it ages: raw, 1h, 4h, 12h, then dropped after 30 days.
# 500 is only a guard. A 5-minute readout for 30 days is about 410 points.
HISTORY_HARD_CAP = 500
LOAD_GC_LINES = 20  # collect this often while reading history files at boot
# Collect after this many bytes are allocated, so the heap is cleaned before it
# fills. A full heap on the ESP32 port grows into IDF memory that WiFi/TCP need.
GC_THRESHOLD = 12 * 1024
FAN_KEEP_S = 7 * DAY_S
FAN_RUNS_MAX = 500  # guard for a stuck fan; a normal week stays well under this
CHART_MAX_POINTS = 200
SAMPLE_PAGE = 50
SLOT_S = 30 * 60
N_SLOTS = 48
MEM_LOG_MS = 60 * MINUTE
MAINT_KEEP_S = 30 * DAY_S
MAINT_MAX = 100
PAUSE_KEEP_S = 30 * DAY_S
PAUSE_MAX = 40
# Maintenance buttons. Note is always available and is not part of this list.
DEFAULT_CATEGORIES = ("Mist", "Feed", "Soil", "Deco")
MAX_CATEGORIES = 8
MAX_CATEGORY_LEN = 24
NOTE_MAX = 120
TAP_DEDUPE_S = 60  # an NFC tap skips a kind already logged this recently
# Rows written before categories were names, shown as the default labels.
LEGACY_KINDS = {"mist": "Mist", "feed": "Feed", "soil": "Soil", "deco": "Deco"}

DEBOUNCE_MS = 50  # button must be held this long to count
LONG_PRESS_MS = 5 * SECOND  # hold, then release, to open the WiFi setup network
# After the fan turns ON, ignore the button briefly. Fan motors inject noise into
# nearby GPIO lines; that noise can look like a second press and cancel a start.
EMI_BLANK_MS = 400
# Wait after boot before the fan can switch on, so USB (and Thonny) can connect
# before the fan's startup current dips the shared USB 5V.
STARTUP_DELAY_MS = 3 * SECOND
LOOP_MS = 10
ERROR_RESET_COUNT = 20  # consecutive loop errors before a reset
NTP_RETRY_MS = MINUTE
NTP_RESYNC_MS = 24 * 60 * MINUTE

# Files on the board
WIFI_CFG = "wifi.cfg"
SCHEDULE_CFG = "schedule.cfg"
SETTINGS_CFG = "settings.cfg"
LOG_FILE = "events.log"
HISTORY_FILE = "climate.hist"
FAN_HISTORY_FILE = "fan.hist"
MAINT_FILE = "maintenance.hist"
PAUSE_FILE = "pause.hist"
PAGE_FILE = "index.html"
PAGE_GZ = "index.html.gz"
SETUP_PAGE = "setup.html"
ICON_WEBP = "icon.webp"
FAVICON_ICO = "favicon.ico"
# Path -> (flash file, content type)
STATIC_FILES = {
  "/icon.webp": (ICON_WEBP, "image/webp"),
  "/favicon.ico": (FAVICON_ICO, "image/x-icon"),
}

WEB_PORT = 80
DEFAULT_HOSTNAME = "terrarium"  # reachable as http://terrarium.local/; override with hostname= in wifi.cfg
WIFI_RETRY_MIN_MS = 30 * SECOND
WIFI_RETRY_MAX_MS = 10 * MINUTE
# Reach the gateway on TCP/53. Success or a quick refuse means the path is up;
# a timeout means the STA/LWIP stack is wedged even if isconnected() is true.
NET_HEALTH_MS = 5 * MINUTE
NET_HEALTH_GRACE_MS = 2 * MINUTE
NET_HEALTH_TIMEOUT_S = 2
# After a failed probe: web restart, STA rejoin, then interface bounce.
# Gaps let association settle before the next check. Three full cycles → reset.
NET_RECOVER_GAP_MS = 30 * SECOND
NET_RECOVER_BOUNCE_GAP_MS = 2 * MINUTE
NET_RECOVER_MAX_CYCLES = 3
NET_BOUNCE_OFF_MS = 500
# Setup access point. Opens when wifi.cfg has no ssid, or the first join after
# boot keeps failing. SSID is <hostname>-setup; the page is at http://192.168.4.1/
AP_SSID_SUFFIX = "-setup"
DEFAULT_AP_PASSWORD = "terrarium"  # WPA2 needs 8-63 chars; override with ap_password= in wifi.cfg
AP_AFTER_FAIL_MS = 2 * MINUTE
AP_IP = "192.168.4.1"
AP_SCAN_MAX = 15
SEND_CHUNK = 1024

# State Variables
manual_ms = DEFAULT_MANUAL_MIN * MINUTE
sensor_interval_ms = DEFAULT_SENSOR_INTERVAL_MIN * MINUTE
log_keep = DEFAULT_LOG_KEEP
maint_categories = list(DEFAULT_CATEGORIES)
settings_timezone = ""  # empty: wifi.cfg timezone is used
settings_tz_rejected = ""
daily_reset_on = DEFAULT_DAILY_RESET == 1
daily_reset_hour = DEFAULT_DAILY_RESET_HOUR
daily_reset_minute = DEFAULT_DAILY_RESET_MINUTE
daily_reset_done_day = -1  # local day index already handled
boot_at = 0

manual_start = 0
manual_running = False
suppressed_until = 0  # device UTC seconds; schedule stays off until then
btn_blank_start = None
fan_was_active = False
# 48 half-hours from local midnight. 1 = fan scheduled on. Default 08:00-14:00.
segments = [0] * N_SLOTS
for _i in range(16, 28):
  segments[_i] = 1
# Monday is 0. Default every day, so an older schedule file keeps running all week.
weekdays = [1] * 7

# Button, set from the pin interrupt. btn_down_at is -1 while released.
btn_down_at = -1
btn_press = False
btn_long = False

# WiFi / web state
wlan = None
wifi_cfg = {}
wifi_connected = False
wifi_attempt_at = 0
wifi_retry_ms = WIFI_RETRY_MIN_MS
net_joined_at = 0
net_health_at = 0
# -1 = normal probing; 0/1/2 = waiting after web / rejoin / bounce recovery.
net_recover_step = -1
net_recover_cycles = 0
net_recover_at = 0
# Setup access point state. ap_ssids is scanned once, before the AP goes up,
# because a scan later would knock phones off the AP.
ap = None
ap_active = False
ap_ssids = []
ever_joined = False
wifi_started_at = 0
# Set after credentials are saved, so the reply is sent before the reset.
RESET_AFTER_SAVE_MS = 1500
reset_due_at = None
# History stays on flash until WiFi has joined (or a short offline wait), so the
# driver still has a large free heap block while associating.
history_loaded = False
HISTORY_LOAD_WAIT_MS = 30 * SECOND
device_ip = None
hostname = None
server = None
# #region agent log
# Kept across resets so a power-cycle does not erase the failure. When the file
# reaches DBG_MAX_BYTES it becomes DBG_OLD_FILE (the previous one is dropped),
# so at most 2 x DBG_MAX_BYTES of flash is used: about a day per file at the
# heartbeat rate below.
DBG_FILE = "dbg.ndjson"
DBG_OLD_FILE = "dbg.old.ndjson"
DBG_MAX_BYTES = 96 * 1024
dbg_size = -1  # bytes in DBG_FILE; read from flash on the first write
web_accepts = 0
web_accept_errs = 0
dbg_beat_at = 0
DBG_BEAT_MS = 5 * MINUTE
DBG_ACCEPT_EVERY = 100
# #endregion
send_buf = bytearray(SEND_CHUNK)
time_synced = False
ntp_at = None  # ticks of the last sync attempt
ntp_failed = False
tz_offset_s = 0
tz_name = "Europe/London"
tz_fixed = False  # True when an old utc_offset_hours is in use (no summer time)
tz_checked_at = 0

# The page refetches the log and maintenance only when these change.
try:
  BOOT_ID = int.from_bytes(os.urandom(3), "big")
except (AttributeError, OSError):
  BOOT_ID = utime.ticks_cpu()
log_rev = 0
maint_rev = 0

# Log state
log_lines = []
log_file_lines = 0

# Climate sensor (AM2302 / DHT22)
dht = None
temp_c = None
humidity = None
sensor_ok = False
sensor_error = None
sensor_due_at = None
sensor_at = None  # device UTC seconds of the last good reading
sensor_read_ticks = None  # ticks of the last measure, so a second read can wait 2 s

# Climate history: (device UTC seconds, temp tenths, humidity tenths, span seconds,
# readings averaged). span 0 = raw reading. Tenths keep these small ints, not floats.
history = []
history_stored_at = 0
# Fan runs: (start, end, manual) device UTC seconds. manual 1 = on-demand.
fan_runs = []
fan_run_start = None
fan_run_manual = 0
fan_file_lines = 0
# Maintenance: (device UTC seconds, kind, note text), oldest first
maintenance = []
# False while Advanced has paused temperature, humidity, and fan history.
recording = True
pause_since = 0  # device UTC seconds the open pause started; 0 when recording
# Closed pauses: (start, end) device UTC seconds. The chart draws these gray.
pauses = []
# Scheduled fan stops at or below humidity_limit and stays off until humidity
# rises above the limit plus the gate. 0 means the limit is off.
humidity_limit = 0
humidity_gate = 5
humidity_hold = False
mem_logged_at = 0


# ---------------------------------------------------------------- helpers

def fmt_duration(ms):
  # Format a millisecond duration for logs, e.g. 300000 -> '5m', 90000 -> '1m 30s'.
  total_s = ms // SECOND
  hours = total_s // 3600
  minutes = (total_s % 3600) // 60
  seconds = total_s % 60
  parts = []
  if hours:
    parts.append("%dh" % hours)
  if minutes:
    parts.append("%dm" % minutes)
  if seconds or not parts:
    parts.append("%ds" % seconds)
  return " ".join(parts)


def read_lines(path):
  # Yield non-empty lines without the line ending. A missing file yields nothing.
  try:
    f = open(path)
  except OSError:
    return
  with f:
    for line in f:
      line = line.rstrip("\r\n")
      if line:
        yield line


def write_lines(path, lines):
  # Replace the file with these lines. Returns False if the write failed.
  try:
    with open(path, "w") as f:
      for line in lines:
        f.write(line)
        f.write("\n")
    return True
  except OSError:
    return False


def append_line(path, line):
  try:
    with open(path, "a") as f:
      f.write(line)
      f.write("\n")
    return True
  except OSError:
    return False


def read_cfg(path):
  # Read a simple key=value file. Blank lines and lines starting with # are ignored.
  cfg = {}
  for line in read_lines(path):
    line = line.strip()
    if line.startswith("#") or "=" not in line:
      continue
    key, value = line.split("=", 1)
    cfg[key.strip()] = value.strip()
  return cfg


def cfg_int(cfg, key, lo, hi, default):
  # An int from a cfg dict, or default when it is missing, invalid, or out of range.
  try:
    value = int(cfg[key])
  except (KeyError, ValueError):
    return default
  return value if lo <= value <= hi else default


def check_range(value, lo, hi, what):
  if not lo <= value <= hi:
    raise ValueError("%s must be %d-%d." % (what, lo, hi))


def is_bits(text, n):
  return len(text) == n and all(c in "01" for c in text)


def bits_text(bits):
  return "".join("1" if b else "0" for b in bits)


def set_bits(bits, text):
  for i, c in enumerate(text):
    bits[i] = 1 if c == "1" else 0


def trim_rows(rows, col, cutoff, cap):
  # Drop rows whose column col is before cutoff, then keep the newest cap. Oldest first.
  while rows and rows[0][col] < cutoff:
    rows.pop(0)
  if len(rows) > cap:
    del rows[:len(rows) - cap]


def div_round(a, n):
  # a / n rounded to the nearest int, without floats.
  if a < 0:
    return -((-2 * a + n) // (2 * n))
  return (2 * a + n) // (2 * n)


def timestamp():
  if time_synced:
    t = utime.localtime(utime.time() + tz_offset_s)
    return "%04d-%02d-%02d %02d:%02d:%02d" % t[:6]
  return "uptime %ds" % (utime.ticks_ms() // SECOND)


def timezone_label():
  if tz_name:
    return tz_name
  sign = "+" if tz_offset_s >= 0 else "-"
  minutes = abs(int(tz_offset_s)) // 60
  hours, mins = minutes // 60, minutes % 60
  if mins:
    return "UTC%s%d:%02d" % (sign, hours, mins)
  return "UTC%s%d" % (sign, hours)


# Some MicroPython builds count time from 2000-01-01 instead of 1970; the browser needs 1970
EPOCH_OFFSET_S = 946684800 if utime.gmtime(0)[0] == 2000 else 0


# name -> (standard offset hours, summer offset hours, rule)
# "eu": last Sunday of March 01:00 UTC through last Sunday of October 01:00 UTC
# "us": second Sunday of March 02:00 local standard through first Sunday of November 02:00 local daylight
ZONES = {
  "UTC": (0, 0, ""),
  "Europe/London": (0, 1, "eu"),
  "Europe/Paris": (1, 2, "eu"),
  "America/New_York": (-5, -4, "us"),
  "America/Chicago": (-6, -5, "us"),
  "America/Denver": (-7, -6, "us"),
  "America/Los_Angeles": (-8, -7, "us"),
}


def days_from_civil(y, m, d):
  # Days since 1970-01-01 (Howard Hinnant).
  y -= m <= 2
  era = (y if y >= 0 else y - 399) // 400
  yoe = y - era * 400
  doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
  doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
  return era * 146097 + doe - 719468


def civil_from_days(z):
  # Inverse of days_from_civil. Returns (year, month, day).
  z += 719468
  era = (z if z >= 0 else z - 146096) // 146097
  doe = z - era * 146097
  yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
  y = yoe + era * 400
  doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
  mp = (5 * doy + 2) // 153
  d = doy - (153 * mp + 2) // 5 + 1
  m = mp + 3 if mp < 10 else mp - 9
  return y + (m <= 2), m, d


def unix_ts(y, m, d, hh=0):
  return days_from_civil(y, m, d) * DAY_S + hh * 3600


def weekday_mon0(y, m, d):
  # Monday is 0. 1970-01-01 was a Thursday.
  return (days_from_civil(y, m, d) + 3) % 7


def last_day(y, m):
  if m == 12:
    return days_from_civil(y + 1, 1, 1) - days_from_civil(y, m, 1)
  return days_from_civil(y, m + 1, 1) - days_from_civil(y, m, 1)


def nth_sunday(y, m, n):
  # n = 1, 2, ... or -1 for the last Sunday. Sunday's Monday-based weekday is 6.
  if n < 0:
    ld = last_day(y, m)
    return ld - (weekday_mon0(y, m, ld) - 6) % 7
  first = 1 + (6 - weekday_mon0(y, m, 1)) % 7
  return first + (n - 1) * 7


def zone_offset_s(name, device_ts):
  std_h, dst_h, rule = ZONES.get(name, ZONES["UTC"])
  if not rule:
    return std_h * 3600
  unix = device_ts + EPOCH_OFFSET_S
  y, _, _ = civil_from_days(unix // DAY_S)
  if rule == "eu":
    start = unix_ts(y, 3, nth_sunday(y, 3, -1), 1)
    end = unix_ts(y, 10, nth_sunday(y, 10, -1), 1)
  else:
    start = unix_ts(y, 3, nth_sunday(y, 3, 2), 2) - std_h * 3600
    end = unix_ts(y, 11, nth_sunday(y, 11, 1), 2) - dst_h * 3600
  return (dst_h if start <= unix < end else std_h) * 3600


def refresh_tz(force=False):
  # Recompute the cached local offset. Summer time flips without a restart.
  global tz_offset_s, tz_checked_at
  if tz_fixed:
    return
  now_ms = utime.ticks_ms()
  if not force and tz_checked_at and utime.ticks_diff(now_ms, tz_checked_at) < MINUTE:
    return
  tz_checked_at = now_ms
  tz_offset_s = zone_offset_s(tz_name, utime.time())


def apply_zone(cfg):
  # timezone= wins. An old utc_offset_hours file keeps that fixed offset.
  global tz_name, tz_fixed, tz_offset_s
  name = cfg.get("timezone", "").strip()
  if name:
    if name not in ZONES:
      log("Timezone '%s' is not built in; using UTC." % name)
      tz_name = "UTC"
    else:
      tz_name = name
    tz_fixed = False
  elif "utc_offset_hours" in cfg:
    tz_fixed = True
    tz_name = ""
    try:
      tz_offset_s = int(float(cfg["utc_offset_hours"]) * 3600)
    except ValueError:
      tz_offset_s = 0
    log("Timezone: fixed UTC offset %+gh (no summer time)." % (tz_offset_s / 3600.0))
    return
  else:
    tz_name = "Europe/London"
    tz_fixed = False
  refresh_tz(True)
  log("Timezone: %s." % tz_name)


def apply_settings_zone(name):
  # A timezone saved from Advanced wins over wifi.cfg. No log when it is unchanged.
  global tz_name, tz_fixed, settings_timezone
  if name not in ZONES:
    raise ValueError("Unknown timezone.")
  settings_timezone = name
  if not tz_fixed and tz_name == name:
    refresh_tz(True)
    return
  tz_name = name
  tz_fixed = False
  refresh_tz(True)
  log("Timezone: %s." % tz_name)


def parse_categories(text):
  # Comma-separated button names. "Note" is reserved and dropped. First spelling wins.
  names = []
  seen = []
  for part in str(text).split(","):
    name = " ".join(part.split())
    if not name or name.lower() == "note":
      continue
    if len(name) > MAX_CATEGORY_LEN:
      name = name[:MAX_CATEGORY_LEN].rstrip()
    if not name:
      continue
    key = name.lower()
    if key in seen:
      continue
    seen.append(key)
    names.append(name)
    if len(names) >= MAX_CATEGORIES:
      break
  return names


def canonical_kind(kind):
  kind = " ".join(str(kind).split())
  if kind.lower() == "note":
    return "note"
  return LEGACY_KINDS.get(kind, kind)


def match_category(kind):
  kind = canonical_kind(kind)
  if kind == "note":
    return "note"
  for name in maint_categories:
    if name.lower() == kind.lower():
      return name
  return None


# ---------------------------------------------------------------- logging

def rewrite_log_file():
  global log_file_lines
  if write_lines(LOG_FILE, log_lines):
    log_file_lines = len(log_lines)


def trim_log_memory():
  if len(log_lines) > log_keep:
    del log_lines[:len(log_lines) - log_keep]


def load_log():
  for line in read_lines(LOG_FILE):
    log_lines.append(line)
    if len(log_lines) > log_keep:
      log_lines.pop(0)
  rewrite_log_file()


def log(msg):
  # Print, keep the last log_keep lines in memory, and append to the rolling log file.
  global log_file_lines, log_rev
  line = "[%s] %s" % (timestamp(), msg)
  print(line)
  log_lines.append(line)
  trim_log_memory()
  log_rev += 1
  if append_line(LOG_FILE, line):
    log_file_lines += 1
  # Let the file grow to 2x before trimming, so flash isn't rewritten on every line
  if log_file_lines > 2 * log_keep:
    rewrite_log_file()


# #region agent log
def dbg(hid, loc, msg, data=None):
  # Compact NDJSON for pull_dbg.py → debug-0cf5c2.log. Keep payloads tiny.
  global dbg_size
  try:
    payload = {
      "sessionId": "0cf5c2",
      "hypothesisId": hid,
      "location": loc,
      "message": msg,
      "data": data if data is not None else {},
      "timestamp": utime.ticks_ms(),
      "time": timestamp(),
    }
    line = json.dumps(payload)
  except (TypeError, ValueError, MemoryError):
    return
  if dbg_size < 0:
    info = file_size_mtime(DBG_FILE)
    dbg_size = info[0] if info else 0
  if dbg_size + len(line) + 1 > DBG_MAX_BYTES:
    dbg_rotate()
  try:
    with open(DBG_FILE, "a") as f:
      f.write(line)
      f.write("\n")
    dbg_size += len(line) + 1
  except OSError:
    pass


def dbg_rotate():
  global dbg_size
  try:
    os.remove(DBG_OLD_FILE)
  except OSError:
    pass
  try:
    os.rename(DBG_FILE, DBG_OLD_FILE)
  except OSError:
    pass
  dbg_size = 0


def dbg_idf_free():
  try:
    import esp32
    info = esp32.idf_heap_info(esp32.HEAP_DATA)
    free = 0
    largest = 0
    for region in info:
      free += region[2]
      if region[3] > largest:
        largest = region[3]
    return free, largest
  except (ImportError, AttributeError, OSError, TypeError, MemoryError):
    return -1, -1


def dbg_snap(extra=None):
  data = {
    "server": 0 if server is None else 1,
    "wifi": 1 if wifi_connected else 0,
    "mem_free": gc.mem_free(),
    "accepts": web_accepts,
    "accept_errs": web_accept_errs,
    "recover": net_recover_step,
  }
  idf_free, idf_largest = dbg_idf_free()
  data["idf_free"] = idf_free
  data["idf_largest"] = idf_largest
  if extra:
    for k, v in extra.items():
      data[k] = v
  return data
# #endregion


def purge_log():
  log_lines[:] = []
  rewrite_log_file()
  log("Log purged.")


# ---------------------------------------------------------------- settings

def load_settings():
  global sensor_interval_ms, log_keep, maint_categories, settings_timezone, settings_tz_rejected
  global recording, pause_since, daily_reset_on, daily_reset_hour, daily_reset_minute
  cfg = read_cfg(SETTINGS_CFG)
  # sensor_interval_s from older builds is ignored so a saved 10 seconds becomes 15 minutes
  interval = cfg_int(cfg, "sensor_interval_min", MIN_SENSOR_INTERVAL_MIN, MAX_SENSOR_INTERVAL_MIN,
                     DEFAULT_SENSOR_INTERVAL_MIN)
  sensor_interval_ms = interval * MINUTE
  log_keep = cfg_int(cfg, "log_keep", MIN_LOG_KEEP, MAX_LOG_KEEP, DEFAULT_LOG_KEEP)
  if "maint_categories" in cfg:
    maint_categories = parse_categories(cfg["maint_categories"])
  else:
    maint_categories = list(DEFAULT_CATEGORIES)
  name = cfg.get("timezone", "").strip()
  settings_tz_rejected = name if name and name not in ZONES else ""
  settings_timezone = "" if settings_tz_rejected else name
  recording = cfg_int(cfg, "record", 0, 1, 1) == 1
  daily_reset_on = cfg_int(cfg, "daily_reset", 0, 1, DEFAULT_DAILY_RESET) == 1
  daily_reset_hour = cfg_int(cfg, "daily_reset_hour", 0, 23, DEFAULT_DAILY_RESET_HOUR)
  daily_reset_minute = cfg_int(cfg, "daily_reset_minute", 0, 59, DEFAULT_DAILY_RESET_MINUTE)
  pause_since = 0
  if not recording:
    try:
      pause_since = int(cfg.get("pause_since", "0") or "0")
    except ValueError:
      pause_since = 0
    if pause_since < 0:
      pause_since = 0


def write_settings_file():
  parts = [
    "sensor_interval_min=%d" % (sensor_interval_ms // MINUTE),
    "log_keep=%d" % log_keep,
  ]
  if settings_timezone:
    parts.append("timezone=%s" % settings_timezone)
  parts.append("maint_categories=%s" % ", ".join(maint_categories))
  parts.append("record=%d" % (1 if recording else 0))
  if not recording and pause_since:
    parts.append("pause_since=%d" % pause_since)
  parts.append("daily_reset=%d" % (1 if daily_reset_on else 0))
  parts.append("daily_reset_hour=%d" % daily_reset_hour)
  parts.append("daily_reset_minute=%d" % daily_reset_minute)
  with open(SETTINGS_CFG, "w") as f:
    f.write("\n".join(parts) + "\n")


def apply_recording(on):
  # Open or close the chart pause. An open pause stays in settings across reboots.
  global recording, pause_since
  on = bool(on)
  now_ts = utime.time()
  if on:
    if not recording and pause_since and time_synced and pause_since < now_ts:
      pauses.append((pause_since, now_ts))
      trim_rows(pauses, 1, now_ts - PAUSE_KEEP_S, PAUSE_MAX)
      rewrite_pauses_file()
      log("Recording resumed.")
    pause_since = 0
    recording = True
    return
  if recording and time_synced and fan_run_start is not None:
    close_fan_run(now_ts)
  if recording:
    log("Recording paused.")
  recording = False
  if not pause_since and time_synced:
    pause_since = now_ts


def ensure_pause_open():
  # A pause that started before the clock synced gets its start time on the first sync.
  global pause_since
  if recording or pause_since or not time_synced:
    return
  pause_since = utime.time()
  try:
    write_settings_file()
  except OSError:
    pass


def save_settings(interval, keep, zone, categories, record, reset_on, reset_hour, reset_minute):
  global sensor_interval_ms, log_keep, sensor_due_at, maint_categories
  global daily_reset_on, daily_reset_hour, daily_reset_minute, daily_reset_done_day
  check_range(interval, MIN_SENSOR_INTERVAL_MIN, MAX_SENSOR_INTERVAL_MIN, "Sensor interval (minutes)")
  check_range(keep, MIN_LOG_KEEP, MAX_LOG_KEEP, "Log lines kept")
  check_range(int(record), 0, 1, "Recording")
  check_range(int(reset_on), 0, 1, "Daily reset")
  check_range(int(reset_hour), 0, 23, "Daily reset hour")
  check_range(int(reset_minute), 0, 59, "Daily reset minute")
  zone = str(zone).strip()
  if zone not in ZONES:
    raise ValueError("Unknown timezone.")
  names = parse_categories(categories)
  apply_recording(int(record) != 0)
  sensor_interval_ms = interval * MINUTE
  sensor_due_at = None  # read now; the next one follows the new interval
  log_keep = keep
  trim_log_memory()
  rewrite_log_file()
  maint_categories = names
  apply_settings_zone(zone)
  daily_reset_on = int(reset_on) == 1
  daily_reset_hour = int(reset_hour)
  daily_reset_minute = int(reset_minute)
  daily_reset_done_day = -1
  write_settings_file()
  if daily_reset_on:
    reset_txt = ", daily reset at %02d:%02d" % (daily_reset_hour, daily_reset_minute)
  else:
    reset_txt = ", daily reset off"
  log("Settings changed: sensor every %d min, keep %d log lines, %d maintenance categories%s%s." % (
    interval, keep, len(names), "" if recording else ", recording paused", reset_txt))


def daily_reset_poll(now):
  # Local-time window once per day. Skip the first minutes after boot so a reset
  # at 03:00 does not loop when the board comes back still inside that minute.
  global daily_reset_done_day
  if not daily_reset_on or not time_synced or boot_at == 0:
    return
  if utime.ticks_diff(now, boot_at) < DAILY_RESET_GRACE_MS:
    return
  _ts, local, _slot, _into = local_parts()
  sec_day = int(local % DAY_S)
  day = int(local) // DAY_S
  if day == daily_reset_done_day:
    return
  target = daily_reset_hour * 3600 + daily_reset_minute * 60
  if sec_day < target:
    return
  if sec_day >= target + DAILY_RESET_WINDOW_S:
    # Booted after today's window; wait until tomorrow.
    daily_reset_done_day = day
    return
  daily_reset_done_day = day
  log("Scheduled daily reset at %02d:%02d." % (daily_reset_hour, daily_reset_minute))
  fan_pin.value(0)
  machine.reset()


# ---------------------------------------------------------------- schedule

def load_schedule():
  global manual_ms, humidity_limit, humidity_gate
  cfg = read_cfg(SCHEDULE_CFG)
  manual_ms = cfg_int(cfg, "manual_min", 1, MAX_MANUAL_MIN, DEFAULT_MANUAL_MIN) * MINUTE
  humidity_limit = cfg_int(cfg, "humidity_limit", 0, 100, 0)
  humidity_gate = cfg_int(cfg, "humidity_gate", 1, 20, 5)
  # A missing line (including an old period/duration file) keeps the default:
  # 08:00-14:00, every day.
  for key, bits in (("segments", segments), ("weekdays", weekdays)):
    text = cfg.get(key, "")
    if is_bits(text, len(bits)):
      set_bits(bits, text)


def save_schedule(text, manual, days, limit, gate):
  global manual_ms, suppressed_until, humidity_limit, humidity_gate
  if not is_bits(text, N_SLOTS):
    raise ValueError("Schedule must be 48 half-hour segments of 0 or 1.")
  if not is_bits(days, 7):
    raise ValueError("Weekdays must be 7 values of 0 or 1, Monday first.")
  check_range(manual, 1, MAX_MANUAL_MIN, "On-demand run (minutes)")
  check_range(limit, 0, 100, "Humidity limit")
  check_range(gate, 1, 20, "Humidity gate")
  with open(SCHEDULE_CFG, "w") as f:
    f.write("manual_min=%d\nsegments=%s\nweekdays=%s\nhumidity_limit=%d\nhumidity_gate=%d\n" % (
      manual, text, days, limit, gate))
  manual_ms = manual * MINUTE
  humidity_limit = limit
  humidity_gate = gate
  set_bits(segments, text)
  set_bits(weekdays, days)
  suppressed_until = 0
  log("Schedule changed: %s" % schedule_text())


def slot_clock(i):
  i = i % N_SLOTS
  return "%02d:%02d" % (i // 2, (i % 2) * 30)


def segments_text():
  if not any(segments):
    return "schedule off"
  if all(segments):
    return "00:00-24:00"
  i0 = 0
  guard = 0
  while segments[i0] and guard < N_SLOTS:
    i0 = (i0 + 1) % N_SLOTS
    guard += 1
  parts = []
  start = None
  for step in range(N_SLOTS):
    idx = (i0 + step) % N_SLOTS
    if segments[idx]:
      if start is None:
        start = idx
    elif start is not None:
      parts.append("%s-%s" % (slot_clock(start), slot_clock(idx)))
      start = None
  if start is not None:
    parts.append("%s-%s" % (slot_clock(start), slot_clock(i0)))
  return ", ".join(parts)


def weekdays_text():
  if not any(weekdays):
    return "no days"
  if all(weekdays):
    return ""
  names = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
  parts = []
  start = None
  for i in range(8):
    on = i < 7 and weekdays[i]
    if on and start is None:
      start = i
    elif not on and start is not None:
      parts.append(names[start] if start == i - 1 else "%s-%s" % (names[start], names[i - 1]))
      start = None
  return ", ".join(parts)


def schedule_summary():
  picked = weekdays_text()
  base = segments_text()
  if picked:
    return "%s, %s" % (base, picked)
  return base


def schedule_text():
  text = "%s | on-demand run: %s" % (schedule_summary(), fmt_duration(manual_ms))
  if humidity_limit:
    text += " | humidity <= %d%%, resume above %d%%" % (humidity_limit, humidity_limit + humidity_gate)
  return text


def schedule_enabled():
  return time_synced and any(segments) and any(weekdays)


def local_parts(ts=None):
  # Return (device UTC seconds, local seconds, slot index 0-47, seconds into the slot).
  if ts is None:
    ts = utime.time()
  local = ts + tz_offset_s
  sec_day = int(local % DAY_S)
  return ts, local, sec_day // SLOT_S, sec_day % SLOT_S


def local_weekday(local):
  # Monday is 0. local is device-epoch seconds plus the timezone offset.
  y, m, d = civil_from_days((int(local) + EPOCH_OFFSET_S) // DAY_S)
  return weekday_mon0(y, m, d)


def slot_selected(idx, weekday):
  return segments[idx] and weekdays[weekday % 7]


def stretch_remaining_s(idx, sec_into, weekday):
  # Seconds until this run of selected slots ends. An off day ends it at midnight.
  n = 0
  i = idx
  wd = weekday
  while n < N_SLOTS * 7 and slot_selected(i, wd):
    n += 1
    i = (i + 1) % N_SLOTS
    if i == 0:
      wd = (wd + 1) % 7
  return n * SLOT_S - sec_into


def next_run_delay_s():
  # Seconds from now until the next selected slot on a selected day.
  if not schedule_enabled():
    return None
  now_ts = utime.time()
  origin = suppressed_until if suppressed_until and now_ts < suppressed_until else now_ts
  _, local, idx, sec_into = local_parts(origin)
  weekday = local_weekday(local)
  for step in range(N_SLOTS * 7):
    if step == 0 and sec_into != 0:
      continue
    slot = (idx + step) % N_SLOTS
    wd = (weekday + (idx + step) // N_SLOTS) % 7
    if slot_selected(slot, wd):
      return step * SLOT_S - sec_into + (origin - now_ts)
  return None


def update_humidity_hold():
  # Stop a scheduled run at the limit. Leave it stopped until humidity clears the gate.
  # On-demand runs do not call this. A missing sensor keeps the previous hold.
  global humidity_hold
  if not recording or humidity_limit <= 0:
    humidity_hold = False
    return False
  if humidity is None or not sensor_ok:
    return humidity_hold
  if humidity_hold:
    if humidity > humidity_limit + humidity_gate:
      humidity_hold = False
      log("Humidity hold ended: %.1f%%." % humidity)
  elif humidity <= humidity_limit:
    humidity_hold = True
    log("Humidity hold: %.1f%% at or below %d%%." % (humidity, humidity_limit))
  return humidity_hold


def schedule_state():
  # Return (schedule_running, in_selected_slot, seconds_left_in_stretch).
  held = update_humidity_hold()
  if not schedule_enabled():
    return False, False, 0
  now_ts, local, idx, sec_into = local_parts()
  weekday = local_weekday(local)
  if not slot_selected(idx, weekday):
    return False, False, 0
  if (suppressed_until and now_ts < suppressed_until) or held:
    return False, True, 0
  return True, True, stretch_remaining_s(idx, sec_into, weekday)


def toggle_fan(now):
  # Same action as the physical button: stop if running, otherwise start an on-demand run.
  # Fan on/off is recorded in fan.hist, so it is not written to the log.
  global manual_running, manual_start, suppressed_until, btn_blank_start
  sched_running, _, sched_left = schedule_state()
  if sched_running or manual_running:
    manual_running = False
    if sched_running:
      suppressed_until = utime.time() + sched_left
  else:
    manual_running = True
    manual_start = now
    # Ignore button while the fan spins up (noise looks like another press)
    btn_blank_start = now


def climate_averages():
  # Mean of every stored reading. An averaged point counts once per reading it holds.
  st = sh = w = 0
  for _, t, h, _span, n in history:
    st += t * n
    sh += h * n
    w += n
  if w <= 0:
    return None, None
  return st / w / 10, sh / w / 10


def storage_usage():
  # Used and free bytes on the filesystem. None if the port cannot report it.
  try:
    st = os.statvfs("/")
  except (OSError, AttributeError):
    return None, None
  if len(st) < 5:
    return None, None
  block = st[1] or st[0]
  if not block:
    return None, None
  total = st[2] * block
  free = st[4] * block
  return max(0, total - free), free


def status(now):
  sched_running, in_slot, sched_left = schedule_state()
  manual_left = 0
  if manual_running:
    manual_left = max(0, (manual_ms - utime.ticks_diff(now, manual_start)) // SECOND)
  if sched_running:
    mode = "Scheduled run"
  elif manual_running:
    mode = "On-demand run"
  elif in_slot and humidity_hold:
    mode = "Humidity hold"
  elif not time_synced:
    mode = "Waiting for clock"
  elif not schedule_enabled():
    mode = "Schedule off"
  else:
    mode = "Idle"
  temp_avg, hum_avg = climate_averages()
  store_used, store_free = storage_usage()
  return {
    "fan_on": sched_running or manual_running,
    "mode": mode,
    "remaining_s": max(manual_left, sched_left),
    "next_run_s": None if sched_running else next_run_delay_s(),
    "manual_min": manual_ms // MINUTE,
    "segments": bits_text(segments),
    "weekdays": bits_text(weekdays),
    "schedule": schedule_summary(),
    "temp_c": temp_c,
    "humidity": humidity,
    "temp_avg": temp_avg,
    "hum_avg": hum_avg,
    "sensor_ok": sensor_ok,
    "sensor_error": sensor_error,
    "sensor_at": None if sensor_at is None else sensor_at + EPOCH_OFFSET_S,
    "sensor_interval_min": sensor_interval_ms // MINUTE,
    "record": 1 if recording else 0,
    "daily_reset": 1 if daily_reset_on else 0,
    "daily_reset_hour": daily_reset_hour,
    "daily_reset_minute": daily_reset_minute,
    "humidity_limit": humidity_limit,
    "humidity_gate": humidity_gate,
    "humidity_hold": bool(in_slot and humidity_hold),
    "categories": maint_categories,
    "log_keep": log_keep,
    "log_count": len(log_lines),
    "history_points": len(history),
    "time_synced": bool(time_synced),
    "ip": device_ip,
    "hostname": hostname,
    "time": timestamp(),
    "timezone": timezone_label(),
    "mem_used": gc.mem_alloc(),
    "mem_free": gc.mem_free(),
    "storage_used": store_used,
    "storage_free": store_free,
    "boot": BOOT_ID,
    "log_rev": log_rev,
    "maint_rev": maint_rev,
  }


# ---------------------------------------------------------------- climate history

def tier_span(age):
  # 0 keeps the reading. Positive is the average bucket. -1 drops the point.
  if age <= DAY_S:
    return 0
  if age <= 3 * DAY_S:
    return 3600
  if age <= 7 * DAY_S:
    return 4 * 3600
  if age <= 30 * DAY_S:
    return 12 * 3600
  return -1


def bucket_start(ts, span):
  local = ts + tz_offset_s
  return local - (local % span) - tz_offset_s


def compact_history(now_ts=None):
  # Fold aged samples into hour, 4-hour, and 12-hour averages. Drop past 30 days.
  if now_ts is None:
    now_ts = utime.time()
  merged = []
  for ts, t, h, span, n in history:
    tier = tier_span(now_ts - ts)
    if tier < 0:
      continue
    # An average never becomes finer again, even if the clock steps back.
    tier = max(tier, span)
    if tier:
      ts = bucket_start(ts, tier)
    last = merged[-1] if merged else None
    if last and last[0] == ts and last[3] == tier:
      last[1] += t * n
      last[2] += h * n
      last[4] += n
    else:
      merged.append([ts, t * n, h * n, tier, n])
  history[:] = [(ts, div_round(st, n), div_round(sh, n), span, n) for ts, st, sh, span, n in merged]
  if len(history) > HISTORY_HARD_CAP:
    del history[:len(history) - HISTORY_HARD_CAP]


def rewrite_history_file():
  write_lines(HISTORY_FILE, ("%d,%.1f,%.1f,%d,%d" % (ts, t / 10, h / 10, span, n)
                             for ts, t, h, span, n in history))


def load_history():
  # Do not rewrite the file here. Rebuilding every line peaks the MicroPython
  # heap into IDF socket memory (idf_largest dropped to ~3KB after boot load),
  # and new TCP accepts then fail while the listen socket still looks fine.
  # Compaction is persisted on the next store/delete.
  # Collect every few lines too: when the heap fills, the ESP32 port grows it
  # from IDF memory instead of collecting, and the history rows then pin it.
  global history_stored_at
  history[:] = []
  interval_s = max(1, sensor_interval_ms // SECOND)
  seen = 0
  for line in read_lines(HISTORY_FILE):
    seen += 1
    if seen % LOAD_GC_LINES == 0:
      gc.collect()
    parts = line.split(",")
    if len(parts) < 3:
      continue
    try:
      span = int(parts[3]) if len(parts) > 3 else 0
      # Files from before the reading count: estimate it from the span.
      n = int(parts[4]) if len(parts) > 4 else max(1, span // interval_s)
      history.append((int(parts[0]), round(float(parts[1]) * 10), round(float(parts[2]) * 10), span, n))
    except ValueError:
      continue
    # Fold as we read so a per-minute file is never held whole
    if len(history) > HISTORY_HARD_CAP + 40:
      compact_history()
      gc.collect()
  compact_history()
  history_stored_at = history[-1][0] if history else 0
  gc.collect()


def store_history_sample(t, h):
  # Store one raw reading, then fold anything that has aged into a coarser tier.
  global history_stored_at
  if not recording or not time_synced:
    return
  now_ts = utime.time()
  gap = sensor_interval_ms // SECOND
  if history_stored_at and now_ts - history_stored_at < gap:
    return
  history.append((now_ts, round(t * 10), round(h * 10), 0, 1))
  history_stored_at = now_ts
  compact_history(now_ts)
  rewrite_history_file()


def rewrite_fan_runs_file():
  global fan_file_lines
  if write_lines(FAN_HISTORY_FILE, ("%d,%d,%d" % run for run in fan_runs)):
    fan_file_lines = len(fan_runs)


def load_fan_runs():
  global fan_file_lines
  now_ts = utime.time()
  cutoff = now_ts - FAN_KEEP_S
  fan_runs[:] = []
  seen = 0
  for line in read_lines(FAN_HISTORY_FILE):
    seen += 1
    if seen % LOAD_GC_LINES == 0:
      gc.collect()
    parts = line.split(",")
    if len(parts) < 2:
      continue
    try:
      start = int(parts[0])
      end = int(parts[1])
      manual = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
      continue
    if end < cutoff:
      continue
    fan_runs.append((start, end, 1 if manual else 0))
    if len(fan_runs) > FAN_RUNS_MAX:
      fan_runs.pop(0)
  trim_rows(fan_runs, 1, cutoff, FAN_RUNS_MAX)
  # Skip rewrite when nothing expired — same IDF-heap reason as load_history.
  if len(fan_runs) < seen:
    rewrite_fan_runs_file()
  else:
    fan_file_lines = len(fan_runs)
  gc.collect()


def close_fan_run(now_ts):
  global fan_run_start, fan_file_lines
  if fan_run_start is None:
    return
  run = (fan_run_start, now_ts, fan_run_manual)
  fan_run_start = None
  fan_runs.append(run)
  trim_rows(fan_runs, 1, now_ts - FAN_KEEP_S, FAN_RUNS_MAX)
  if not fan_runs or fan_runs[-1] is not run:
    return
  if append_line(FAN_HISTORY_FILE, "%d,%d,%d" % run):
    fan_file_lines += 1
  # Appending is cheap; rewrite once expired runs make up a good part of the file
  if fan_file_lines > len(fan_runs) + 50:
    rewrite_fan_runs_file()


def track_fan_run(fan_active, manual):
  # Record fan on/off periods. Schedule (manual=0) replaces on-demand mid-run.
  # A pause closes the open run and does not start another, so the hatch ends
  # where the gray band starts. The fan itself still follows the schedule.
  global fan_run_start, fan_run_manual
  if not recording:
    if fan_run_start is not None and time_synced:
      close_fan_run(utime.time())
    return
  kind = 1 if manual else 0
  if fan_active and time_synced:
    if fan_run_start is None:
      fan_run_start = utime.time()
      fan_run_manual = kind
    elif fan_run_manual != kind:
      now_ts = utime.time()
      close_fan_run(now_ts)
      fan_run_start = now_ts
      fan_run_manual = kind
  elif fan_run_start is not None:
    close_fan_run(utime.time())


def point_json(p):
  return [p[0] + EPOCH_OFFSET_S, p[1] / 10, p[2] / 10, p[3]]


# Sample row flags: climate reading and/or a fan start/end at this timestamp.
SAMPLE_HAS_CLIMATE = 1
SAMPLE_HAS_FAN_EDGE = 2


def fan_on_at(ts, runs, open_start):
  if open_start is not None and open_start <= ts:
    return 1
  for start, end, _manual in runs:
    if start <= ts < end:
      return 1
  return 0


def fan_runs_for_window(cutoff, now_ts):
  runs = [r for r in fan_runs if r[1] >= cutoff]
  open_start = None
  open_manual = 0
  if fan_run_start is not None and fan_run_start >= cutoff:
    open_start = fan_run_start
    open_manual = fan_run_manual
  return runs, open_start, open_manual


def history_sample_events(window, cutoff, now_ts, include_fan):
  # Ascending (device_ts, climate_point_or_None, fan_on, flags).
  runs = []
  open_start = None
  if include_fan:
    runs, open_start, _m = fan_runs_for_window(cutoff, now_ts)
  edges = {}
  if include_fan:
    for start, end, _manual in runs:
      if start >= cutoff:
        edges[start] = 1
      if end >= cutoff:
        edges[end] = 0
    if open_start is not None:
      edges[open_start] = 1
  events = []
  for p in window:
    ts = p[0]
    if ts in edges:
      fan = edges.pop(ts)
      events.append((ts, p, fan, SAMPLE_HAS_CLIMATE | SAMPLE_HAS_FAN_EDGE))
    else:
      fan = fan_on_at(ts, runs, open_start) if include_fan else 0
      events.append((ts, p, fan, SAMPLE_HAS_CLIMATE))
  for ts, fan in edges.items():
    events.append((ts, None, fan, SAMPLE_HAS_FAN_EDGE))
  # Fan-only stamps may sit between climate points; keep time order.
  if edges:
    events.sort(key=lambda row: row[0])
  return events


def sample_json(row):
  ts, point, fan, flags = row
  unix = ts + EPOCH_OFFSET_S
  if point is None:
    return [unix, None, None, 0, fan, flags]
  return [unix, point[1] / 10, point[2] / 10, point[3], fan, flags]


def rewrite_pauses_file():
  write_lines(PAUSE_FILE, ("%d,%d" % row for row in pauses))


def load_pauses():
  now_ts = utime.time()
  cutoff = now_ts - PAUSE_KEEP_S
  pauses[:] = []
  seen = 0
  for line in read_lines(PAUSE_FILE):
    seen += 1
    parts = line.split(",")
    if len(parts) < 2:
      continue
    try:
      start = int(parts[0])
      end = int(parts[1])
    except ValueError:
      continue
    if end <= start or end < cutoff:
      continue
    pauses.append((start, end))
    if len(pauses) > PAUSE_MAX:
      pauses.pop(0)
  trim_rows(pauses, 1, cutoff, PAUSE_MAX)
  if len(pauses) < seen:
    rewrite_pauses_file()
  gc.collect()


def clear_pauses():
  pauses[:] = []
  rewrite_pauses_file()


def pause_spans(cutoff, now_ts):
  # Closed pauses plus the open one, clipped to the chart window.
  spans = []
  for start, end in pauses:
    if end <= cutoff:
      continue
    start = cutoff if start < cutoff else start
    if end > start:
      spans.append((start, end))
  if not recording and pause_since:
    start = cutoff if pause_since < cutoff else pause_since
    if now_ts > start:
      spans.append((start, now_ts))
  return spans


def history_json(days, page):
  if days not in (1, 3, 7, 30):
    days = 7
  now_ts = utime.time()
  cutoff = now_ts - days * DAY_S
  window = [p for p in history if p[0] >= cutoff]
  include_fan = days * DAY_S <= FAN_KEEP_S
  if page is not None:
    page = max(0, page)
    events = history_sample_events(window, cutoff, now_ts, include_fan)
    total = len(events)
    # Newest first
    end = total - page * SAMPLE_PAGE
    chunk = events[max(0, end - SAMPLE_PAGE):max(0, end)]
    samples = [sample_json(row) for row in reversed(chunk)]
    return {"days": days, "total": total, "page": page, "samples": samples}
  total = len(window)
  pts = window
  if total > CHART_MAX_POINTS:
    pts = pts[::(total + CHART_MAX_POINTS - 1) // CHART_MAX_POINTS]
  # A window longer than the fan history would show only the recent slice.
  fan = None
  if include_fan:
    runs, open_start, open_manual = fan_runs_for_window(cutoff, now_ts)
    if open_start is not None:
      runs.append((open_start, now_ts, open_manual))
    fan = [[s + EPOCH_OFFSET_S, e + EPOCH_OFFSET_S, m] for s, e, m in runs]
  spans = [[s + EPOCH_OFFSET_S, e + EPOCH_OFFSET_S] for s, e in pause_spans(cutoff, now_ts)]
  return {"days": days, "count": total, "points": [point_json(p) for p in pts], "fan": fan, "pauses": spans}


def delete_climate_at(device_ts):
  global history_stored_at
  kept = [p for p in history if p[0] != device_ts]
  if len(kept) == len(history):
    raise ValueError("Sample not found.")
  history[:] = kept
  if not history or history_stored_at == device_ts:
    history_stored_at = history[-1][0] if history else 0
  rewrite_history_file()


def fan_run_matches(device_ts, start, end):
  # Start/end edge, or a climate sample taken while the run was on.
  return start == device_ts or end == device_ts or (start <= device_ts < end)


def delete_fan_at(device_ts):
  if fan_run_start is not None and fan_run_start <= device_ts:
    raise ValueError("Active fan run cannot be deleted.")
  kept = []
  removed = False
  for run in fan_runs:
    if not removed and fan_run_matches(device_ts, run[0], run[1]):
      removed = True
      continue
    kept.append(run)
  if not removed:
    raise ValueError("Fan run not found.")
  fan_runs[:] = kept
  rewrite_fan_runs_file()


def delete_history_point(unix_ts, which=None):
  # which is "climate", "fan", or None when only one record exists at ts.
  device_ts = int(unix_ts) - EPOCH_OFFSET_S
  has_climate = any(p[0] == device_ts for p in history)
  has_fan = any(fan_run_matches(device_ts, r[0], r[1]) for r in fan_runs)
  if fan_run_start is not None and fan_run_start <= device_ts:
    has_fan = True
  if which is None:
    if has_climate and has_fan:
      raise ValueError("Choose climate or fan.")
    if has_climate:
      which = "climate"
    elif has_fan:
      which = "fan"
    else:
      raise ValueError("Sample not found.")
  which = str(which)
  if which == "climate":
    delete_climate_at(device_ts)
  elif which == "fan":
    delete_fan_at(device_ts)
  else:
    raise ValueError("Choose climate or fan.")


def purge_history():
  global history_stored_at, fan_run_start
  history[:] = []
  fan_runs[:] = []
  history_stored_at = 0
  if fan_run_start is not None:
    fan_run_start = utime.time()
  clear_pauses()
  rewrite_history_file()
  rewrite_fan_runs_file()
  log("Climate history purged.")


def purge_all():
  # One status line. Purging the log last would erase the other two messages.
  global history_stored_at, fan_run_start, maint_rev
  history[:] = []
  fan_runs[:] = []
  history_stored_at = 0
  if fan_run_start is not None:
    fan_run_start = utime.time()
  maintenance[:] = []
  maint_rev += 1
  log_lines[:] = []
  clear_pauses()
  rewrite_history_file()
  rewrite_fan_runs_file()
  rewrite_maintenance_file()
  rewrite_log_file()
  log("All stored history purged.")


# ---------------------------------------------------------------- maintenance

def rewrite_maintenance_file():
  write_lines(MAINT_FILE, ("%d,%s,%s" % row if row[2] else "%d,%s" % row[:2] for row in maintenance))


def load_maintenance():
  global maint_rev
  now_ts = utime.time()
  maintenance[:] = []
  seen = 0
  for line in read_lines(MAINT_FILE):
    seen += 1
    parts = line.split(",")
    if len(parts) < 2:
      continue
    kind = canonical_kind(parts[1])
    if not kind:
      continue
    text = ""
    if kind == "note":
      text = " ".join(",".join(parts[2:]).split())[:NOTE_MAX]
    try:
      maintenance.append((int(parts[0]), kind, text))
    except ValueError:
      continue
    if len(maintenance) > MAINT_MAX:
      maintenance.pop(0)
  trim_rows(maintenance, 0, now_ts - MAINT_KEEP_S, MAINT_MAX)
  if len(maintenance) < seen:
    rewrite_maintenance_file()
  maint_rev += 1
  gc.collect()


def record_maintenance(kind, text="", save=True):
  global maint_rev
  stored = match_category(kind)
  if stored is None:
    raise ValueError("Unknown maintenance kind.")
  if not time_synced:
    raise ValueError("Clock not synced.")
  note = ""
  if stored == "note":
    note = " ".join(str(text).split())
    if not note:
      raise ValueError("Note is empty.")
    note = note[:NOTE_MAX]
  now_ts = utime.time()
  maintenance.append((now_ts, stored, note))
  trim_rows(maintenance, 0, now_ts - MAINT_KEEP_S, MAINT_MAX)
  if save:
    rewrite_maintenance_file()
  maint_rev += 1


def maintenance_json():
  events = [[ts + EPOCH_OFFSET_S, kind, text] for ts, kind, text in reversed(maintenance)]
  return {"events": events}


def delete_maintenance(unix_ts, kind, text):
  global maint_rev
  device_ts = int(unix_ts) - EPOCH_OFFSET_S
  stored = match_category(kind)
  if stored is None:
    raise ValueError("Unknown maintenance kind.")
  note = ""
  if stored == "note":
    note = " ".join(str(text).split())[:NOTE_MAX]
  for i in range(len(maintenance) - 1, -1, -1):
    row = maintenance[i]
    if row[0] == device_ts and row[1] == stored and row[2] == note:
      del maintenance[i]
      rewrite_maintenance_file()
      maint_rev += 1
      return
  raise ValueError("Record not found.")


def purge_maintenance():
  global maint_rev
  maintenance[:] = []
  rewrite_maintenance_file()
  maint_rev += 1
  log("Maintenance history purged.")


# ---------------------------------------------------------------- climate sensor

def sensor_start():
  global dht
  if DHT22 is None:
    log("Sensor: dht module missing; climate readings disabled.")
    return
  try:
    dht = DHT22(machine.Pin(DHT_GPIO))
    log("Sensor: AM2302/DHT22 on GPIO%d" % DHT_GPIO)
  except Exception as e:
    dht = None
    log("Sensor: could not init: %s" % e)


def sensor_measure(now):
  # One AM2302 read. Failures log once until the next success.
  global temp_c, humidity, sensor_ok, sensor_error, sensor_due_at, sensor_at, sensor_read_ticks
  sensor_read_ticks = now
  try:
    dht.measure()
    t = dht.temperature()
    h = dht.humidity()
  except Exception as e:
    sensor_due_at = utime.ticks_add(now, SENSOR_RETRY_MS)
    if sensor_error is None:
      log("Sensor: read failed (%s); retrying every %s." % (e, fmt_duration(SENSOR_RETRY_MS)))
    sensor_ok = False
    sensor_error = str(e) or "read failed"
    return
  if sensor_error is not None:
    log("Sensor: reading again.")
  sensor_due_at = utime.ticks_add(now, sensor_interval_ms)
  temp_c = t
  humidity = h
  sensor_ok = True
  sensor_error = None
  if time_synced:
    sensor_at = utime.time()
  store_history_sample(t, h)


def sensor_poll(now):
  # Read the AM2302 every sensor_interval_ms, retrying sooner after a failure.
  # Paused recording leaves the sensor alone so a removed probe does not fill the log.
  if not recording or dht is None:
    return
  if sensor_due_at is not None and utime.ticks_diff(now, sensor_due_at) < 0:
    return
  sensor_measure(now)


def sensor_read_now(now):
  # Page request. Inside the 2 s gap the current values are already the answer.
  if dht is None:
    raise ValueError("Sensor unavailable.")
  if sensor_read_ticks is not None and utime.ticks_diff(now, sensor_read_ticks) < 2 * SECOND:
    return
  sensor_measure(now)


# ---------------------------------------------------------------- button

def btn_irq(_pin):
  # Latch a press on release, so a press counts even while the loop is busy sending.
  # Runs as a hard interrupt where possible: no allocation here.
  # A hold of LONG_PRESS_MS or more opens the setup network instead of toggling the fan.
  global btn_down_at, btn_press, btn_long
  t = utime.ticks_ms()
  if btn_pin.value() == 0:
    btn_down_at = t
  elif btn_down_at >= 0:
    held = utime.ticks_diff(t, btn_down_at)
    if held >= LONG_PRESS_MS:
      btn_long = True
    elif held >= DEBOUNCE_MS:
      btn_press = True
    btn_down_at = -1


def button_start():
  trigger = machine.Pin.IRQ_FALLING | machine.Pin.IRQ_RISING
  try:
    btn_pin.irq(trigger=trigger, handler=btn_irq, hard=True)
  except TypeError:
    btn_pin.irq(trigger=trigger, handler=btn_irq)


def button_pressed():
  # True once per press since the last call.
  global btn_press
  if not btn_press:
    return False
  btn_press = False
  return True


# ---------------------------------------------------------------- wifi

def wifi_connect(now):
  global wifi_attempt_at
  wifi_attempt_at = now
  try:
    wlan.disconnect()
  except OSError:
    pass
  try:
    wlan.connect(wifi_cfg["ssid"], wifi_cfg.get("password", ""))
  except OSError as e:
    log("WiFi: connect error: %s" % e)


def log_memory():
  # Heap as it actually is: do not collect first.
  log("Memory: free=%d alloc=%d history=%d fan=%d log=%d maint=%d" % (
    gc.mem_free(), gc.mem_alloc(), len(history), len(fan_runs), len(log_lines), len(maintenance)))


def wifi_set_hostname():
  # Hostname must be set before the interface comes up; the ESP32 port's mDNS
  # responder then answers for <hostname>.local
  global hostname
  name = wifi_cfg.get("hostname", DEFAULT_HOSTNAME)
  hostname = None
  try:
    network.hostname(name)
    hostname = name
  except (ValueError, OSError):
    log("WiFi: could not set hostname '%s'; use the IP address instead." % name)


def wifi_power_save_off():
  # Modem sleep (the default) keeps outbound traffic working but drops inbound
  # TCP and mDNS multicast on some APs, so the page stops loading while the
  # gateway probe still passes. Mains powered: keep the radio awake.
  try:
    wlan.config(pm=wlan.PM_NONE)
  except (AttributeError, ValueError, OSError) as e:
    log("WiFi: could not disable power save (%s)." % e)


def sta_start():
  # Bring up the station interface. Returns False if the driver refused.
  global wlan
  if wlan is not None:
    return True
  gc.collect()
  try:
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
  except OSError as e:
    wlan = None
    log("WiFi: could not start (%s)." % e)
    return False
  wifi_power_save_off()
  return True


def ap_scan():
  # Nearby network names for the setup page, strongest first. Runs before the
  # AP is up; a scan with phones on the AP would drop them.
  ap_ssids[:] = []
  # The driver refuses to scan while a join attempt is in progress.
  try:
    if not wlan.isconnected():
      wlan.disconnect()
  except OSError:
    pass
  try:
    found = wlan.scan()
  except OSError as e:
    log("WiFi: scan failed (%s)." % e)
    return
  found.sort(key=lambda row: row[3], reverse=True)
  for row in found:
    try:
      name = row[0].decode()
    except (UnicodeError, AttributeError):
      continue
    if name and name not in ap_ssids:
      ap_ssids.append(name)
      if len(ap_ssids) >= AP_SCAN_MAX:
        break
  found = None
  gc.collect()


def ap_start(now, reason):
  # Open the setup network. The station keeps retrying the saved network beside it.
  global ap, ap_active
  if ap_active or not sta_start():
    return
  ap_scan()
  essid = (hostname or DEFAULT_HOSTNAME) + AP_SSID_SUFFIX
  password = wifi_cfg.get("ap_password", "") or DEFAULT_AP_PASSWORD
  if not 8 <= len(password) <= 63:
    log("WiFi: ap_password must be 8-63 characters; using the default.")
    password = DEFAULT_AP_PASSWORD
  gc.collect()
  try:
    ap = network.WLAN(network.AP_IF)
    ap.active(True)
    ap.config(essid=essid, password=password,
              authmode=getattr(network, "AUTH_WPA2_PSK", 3))
  except OSError as e:
    log("WiFi: could not open setup network (%s)." % e)
    try:
      if ap is not None:
        ap.active(False)
    except OSError:
      pass
    ap = None
    return
  ap_active = True
  log("WiFi: setup network '%s' open (%s). Join it and open http://%s/%s" % (
    essid, reason, AP_IP, "setup" if wifi_connected else ""))
  web_start()
  load_runtime_data()


def ap_stop():
  global ap, ap_active
  if ap is None:
    return
  try:
    ap.active(False)
  except OSError:
    pass
  ap = None
  ap_active = False
  log("WiFi: setup network closed.")


def ap_has_clients():
  # A phone on the setup network means someone is configuring; hold STA retries.
  try:
    return len(ap.status("stations")) > 0
  except (OSError, TypeError, AttributeError, ValueError):
    return False


def save_wifi_credentials(ssid, password):
  # Replace ssid= and password= in wifi.cfg. Comments, hostname, timezone and
  # ap_password stay as they are.
  ssid = str(ssid).strip()
  password = str(password)
  if not 1 <= len(ssid) <= 32:
    raise ValueError("Network name must be 1-32 characters.")
  if password and not 8 <= len(password) <= 63:
    raise ValueError("Password must be 8-63 characters, or empty for an open network.")
  for text in (ssid, password):
    if "\r" in text or "\n" in text:
      raise ValueError("Line breaks are not allowed.")
  lines = []
  try:
    with open(WIFI_CFG) as f:
      for line in f:
        lines.append(line.rstrip("\r\n"))
  except OSError:
    pass
  new = {"ssid": "ssid=" + ssid, "password": "password=" + password}
  out = []
  for line in lines:
    key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else ""
    if key in new:
      # First occurrence is replaced in place; any duplicate is dropped.
      if new[key] is not None:
        out.append(new[key])
        new[key] = None
    else:
      out.append(line)
  for key in ("ssid", "password"):
    if new[key] is not None:
      out.append(new[key])
  if not write_lines(WIFI_CFG, out):
    raise ValueError("Could not write %s." % WIFI_CFG)


def wifi_start(now):
  global wifi_cfg, wifi_started_at
  wifi_cfg = read_cfg(WIFI_CFG)
  apply_zone(wifi_cfg)
  if settings_timezone:
    apply_settings_zone(settings_timezone)
  wifi_started_at = now
  wifi_set_hostname()
  if not wifi_cfg.get("ssid"):
    log("WiFi: no %s with ssid=... found." % WIFI_CFG)
    ap_start(now, "no WiFi configured")
    return
  if not sta_start():
    return
  log("WiFi: connecting to '%s'..." % wifi_cfg["ssid"])
  wifi_connect(now)


def sync_time(now):
  # Set the clock from NTP. Only the first failure in a row is logged.
  global time_synced, ntp_at, ntp_failed
  if ntptime is None:
    return
  ntp_at = now
  try:
    ntptime.settime()
  except Exception as e:
    if not ntp_failed:
      log("Clock sync failed (%s); retrying every %s." % (e, fmt_duration(NTP_RETRY_MS)))
    ntp_failed = True
    return
  if not time_synced or ntp_failed:
    log("Clock synced from the internet.")
  time_synced = True
  ntp_failed = False
  refresh_tz(True)


def clock_poll(now):
  # Retry every minute until the clock is set, then re-sync daily against drift.
  # A connected board with no attempt yet syncs immediately.
  if not wifi_connected or ntptime is None:
    return
  if ntp_at is None:
    sync_time(now)
    return
  wait = NTP_RESYNC_MS if time_synced else NTP_RETRY_MS
  if utime.ticks_diff(now, ntp_at) >= wait:
    sync_time(now)


def net_health_ok():
  # True when the board can still talk to the LAN gateway. Do not connect to our
  # own :80 here: this loop cannot accept while blocked in connect.
  try:
    _ip, _mask, gw, _dns = wlan.ifconfig()
  except OSError:
    # #region agent log
    dbg("B", "main.py:net_health_ok", "ifconfig_fail", dbg_snap())
    # #endregion
    return False
  if not gw or gw == "0.0.0.0":
    # #region agent log
    dbg("B", "main.py:net_health_ok", "no_gateway", dbg_snap({"gw": str(gw)}))
    # #endregion
    return False
  s = None
  try:
    s = socket.socket()
    s.settimeout(NET_HEALTH_TIMEOUT_S)
    s.connect(socket.getaddrinfo(gw, 53)[0][-1])
    # #region agent log
    dbg("A", "main.py:net_health_ok", "probe_ok", dbg_snap({"gw": gw}))
    # #endregion
    return True
  except OSError as e:
    # Refused/reset still means L3 works. Timeout means a dead path.
    code = e.args[0] if e.args else 0
    if code in (110, 116):
      # #region agent log
      dbg("B", "main.py:net_health_ok", "probe_timeout", dbg_snap({"code": code, "gw": gw}))
      # #endregion
      return False
    msg = str(e).lower()
    if "timed out" in msg or "timeout" in msg:
      # #region agent log
      dbg("B", "main.py:net_health_ok", "probe_timeout_msg", dbg_snap({"gw": gw}))
      # #endregion
      return False
    # #region agent log
    dbg("A", "main.py:net_health_ok", "probe_refuse_ok", dbg_snap({"code": code, "gw": gw}))
    # #endregion
    return True
  finally:
    if s is not None:
      try:
        s.close()
      except OSError:
        pass


def net_health_diag():
  # One line for events.log when the path looks dead.
  parts = ["Network: health check failed"]
  try:
    parts.append("connected=%s" % wlan.isconnected())
  except OSError:
    pass
  try:
    parts.append("status=%s" % wlan.status())
  except (OSError, TypeError, AttributeError):
    pass
  try:
    parts.append("rssi=%s" % wlan.status("rssi"))
  except (OSError, TypeError, AttributeError, ValueError):
    pass
  try:
    ip, _mask, gw, _dns = wlan.ifconfig()
    parts.append("ip=%s" % ip)
    parts.append("gw=%s" % gw)
  except OSError:
    pass
  parts.append("mem_free=%d" % gc.mem_free())
  log(" ".join(parts))


def net_recover_run(now, step):
  # 0 = rebind HTTP, 1 = STA rejoin, 2 = radio bounce + hostname (mDNS) refresh.
  global wifi_connected
  # #region agent log
  dbg("B", "main.py:net_recover_run", "begin", dbg_snap({"step": step}))
  # #endregion
  if step == 0:
    log("Network: recovering (web)...")
    web_stop()
    if wlan.isconnected():
      web_start()
    # #region agent log
    dbg("D", "main.py:net_recover_run", "after_web", dbg_snap({"step": 0}))
    # #endregion
    return
  if step == 1:
    log("Network: recovering (rejoin)...")
    web_stop()
    wifi_connected = False
    wifi_connect(now)
    return
  log("Network: recovering (bounce)...")
  web_stop()
  wifi_connected = False
  try:
    wlan.active(False)
  except OSError:
    pass
  utime.sleep_ms(NET_BOUNCE_OFF_MS)
  gc.collect()
  wifi_set_hostname()
  try:
    wlan.active(True)
  except OSError as e:
    log("Network: bounce failed (%s)." % e)
    return
  wifi_power_save_off()
  wifi_connect(now)


def net_recover_begin(now):
  global net_recover_step, net_recover_at
  net_recover_run(now, 0)
  net_recover_step = 0
  net_recover_at = now


def net_recover_poll(now):
  # After each recovery action, wait, re-probe, then escalate or reset.
  global net_recover_step, net_recover_cycles, net_recover_at, net_health_at
  gap = NET_RECOVER_BOUNCE_GAP_MS if net_recover_step == 2 else NET_RECOVER_GAP_MS
  if utime.ticks_diff(now, net_recover_at) < gap:
    return
  if net_recover_step >= 1:
    if not wlan.isconnected():
      if utime.ticks_diff(now, net_recover_at) < gap + NET_HEALTH_GRACE_MS:
        return
    elif utime.ticks_diff(now, net_joined_at) < NET_HEALTH_GRACE_MS:
      return
  if net_health_ok():
    names = ("web", "rejoin", "bounce")
    log("Network: recovered after %s." % names[net_recover_step])
    net_recover_step = -1
    net_recover_cycles = 0
    net_health_at = now
    return
  if net_recover_step == 0:
    net_recover_run(now, 1)
    net_recover_step = 1
    net_recover_at = now
    return
  if net_recover_step == 1:
    net_recover_run(now, 2)
    net_recover_step = 2
    net_recover_at = now
    return
  net_recover_cycles += 1
  log("Network: recovery cycle %d/%d failed." % (net_recover_cycles, NET_RECOVER_MAX_CYCLES))
  if net_recover_cycles >= NET_RECOVER_MAX_CYCLES:
    log("Network: still unreachable; resetting.")
    fan_pin.value(0)
    machine.reset()
  net_recover_run(now, 0)
  net_recover_step = 0
  net_recover_at = now


def net_health_poll(now):
  # Probe on a slow interval after join grace; escalate when the path is dead.
  global net_health_at
  if net_recover_step >= 0:
    net_recover_poll(now)
    return
  if utime.ticks_diff(now, net_joined_at) < NET_HEALTH_GRACE_MS:
    return
  if utime.ticks_diff(now, net_health_at) < NET_HEALTH_MS:
    return
  net_health_at = now
  if not net_health_ok():
    net_health_diag()
    net_recover_begin(now)


def load_runtime_data():
  # Climate/fan/maintenance from flash. Deferred until after WiFi joins.
  global history_loaded, mem_logged_at
  if history_loaded:
    return
  # #region agent log
  dbg("C", "main.py:load_runtime_data", "before_loads", dbg_snap())
  # #endregion
  load_history()
  # #region agent log
  dbg("C", "main.py:load_runtime_data", "after_history", dbg_snap({"history": len(history)}))
  # #endregion
  load_fan_runs()
  load_maintenance()
  load_pauses()
  gc.collect()
  log_memory()
  mem_logged_at = utime.ticks_ms()
  history_loaded = True
  log("History loaded.")


def wifi_poll(now):
  global wifi_connected, device_ip, wifi_retry_ms, net_joined_at, net_health_at, ever_joined
  if wlan is None:
    return
  if not wifi_cfg.get("ssid"):
    # Setup network only; nothing to join until credentials are saved.
    return
  if wlan.isconnected():
    if not wifi_connected:
      wifi_connected = True
      ever_joined = True
      if ap_active:
        # Rebind the web server once the setup network is gone.
        web_stop()
        ap_stop()
      wifi_retry_ms = WIFI_RETRY_MIN_MS
      net_joined_at = now
      net_health_at = now
      device_ip = wlan.ifconfig()[0]
      if not time_synced:
        sync_time(now)
      log("WiFi: connected. Device IP: %s  ->  http://%s/" % (device_ip, device_ip))
      if hostname:
        log("Web: also at http://%s.local/" % hostname)
      gc.collect()
      web_start()
      # #region agent log
      dbg("D", "main.py:wifi_poll", "joined_web", dbg_snap({"ip": device_ip}))
      # #endregion
      load_runtime_data()
      # #region agent log
      dbg("C", "main.py:wifi_poll", "history_loaded", dbg_snap({
        "history": len(history), "fan": len(fan_runs), "maint": len(maintenance),
      }))
      # #endregion
    else:
      net_health_poll(now)
  elif wifi_connected:
    wifi_connected = False
    # Drop the listen socket so the next join rebinds instead of keeping a stale one.
    web_stop()
    # #region agent log
    dbg("D", "main.py:wifi_poll", "wifi_lost", dbg_snap())
    # #endregion
    log("WiFi: connection lost, reconnecting...")
    wifi_connect(now)
  elif (not ever_joined and not ap_active and
        utime.ticks_diff(now, wifi_started_at) >= AP_AFTER_FAIL_MS):
    ap_start(now, "could not join '%s'" % wifi_cfg["ssid"])
  elif ap_active and ap_has_clients():
    # Someone is on the setup network; a join attempt would hop channels under them.
    pass
  elif utime.ticks_diff(now, wifi_attempt_at) >= wifi_retry_ms:
    log("WiFi: not connected yet, retrying (next retry in %s)." % fmt_duration(wifi_retry_ms))
    wifi_retry_ms = min(wifi_retry_ms * 2, WIFI_RETRY_MAX_MS)
    wifi_connect(now)
  if net_recover_step >= 0 and not wifi_connected:
    # Rejoin/bounce left us offline; keep the ladder moving on its gaps.
    net_recover_poll(now)


# ---------------------------------------------------------------- web

def web_stop():
  global server
  if server is None:
    return
  try:
    server.close()
  except OSError:
    pass
  server = None


def web_start():
  global server
  if server is not None:
    return
  try:
    addr = socket.getaddrinfo("0.0.0.0", WEB_PORT)[0][-1]
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(addr)
    s.listen(4)
    s.setblocking(False)
    server = s
    # #region agent log
    dbg("D", "main.py:web_start", "listen_ok", dbg_snap())
    # #endregion
  except OSError as e:
    log("Web: could not start server: %s" % e)
    # #region agent log
    dbg("D", "main.py:web_start", "listen_fail", dbg_snap({"err": str(e)}))
    # #endregion


def send_head(conn, status_line, content_type, length, extra=""):
  conn.sendall(((
    "HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n%s"
    "Cache-Control: no-store\r\nConnection: close\r\n\r\n"
  ) % (status_line, content_type, length, extra)).encode())


def send(conn, status_line, content_type, body):
  if isinstance(body, str):
    body = body.encode()
  send_head(conn, status_line, content_type, len(body))
  conn.sendall(body)


def send_json(conn, data):
  gc.collect()
  body = json.dumps(data)
  send(conn, "200 OK", "application/json", body)
  body = None
  gc.collect()


def file_size_mtime(path):
  try:
    st = os.stat(path)
  except OSError:
    return None
  return st[6], st[8]


def send_static(conn, path, content_type):
  info = file_size_mtime(path)
  if not info:
    send(conn, "404 Not Found", "text/plain", "%s is missing." % path)
    return
  send_head(conn, "200 OK", content_type, info[0])
  stream_file(conn, path)


def send_page(conn):
  # Stream the page from flash. The gzipped copy is used unless index.html is newer.
  plain = file_size_mtime(PAGE_FILE)
  packed = file_size_mtime(PAGE_GZ)
  if packed and (plain is None or packed[1] >= plain[1]):
    path, size, extra = PAGE_GZ, packed[0], "Content-Encoding: gzip\r\n"
  elif plain:
    path, size, extra = PAGE_FILE, plain[0], ""
  else:
    send(conn, "404 Not Found", "text/plain", "%s is missing. Copy it to the board next to main.py." % PAGE_FILE)
    return
  send_head(conn, "200 OK", "text/html; charset=utf-8", size, extra)
  stream_file(conn, path)


def stream_file(conn, path):
  view = memoryview(send_buf)
  with open(path, "rb") as f:
    while True:
      n = f.readinto(send_buf)
      if not n:
        break
      conn.sendall(view[:n])


def download_filename(name):
  # Stamp before the extension so a new download does not replace the last one.
  stamp = timestamp().replace(" ", "-").replace(":", "")
  dot = name.rfind(".")
  if dot < 0:
    return "%s-%s" % (name, stamp)
  return "%s-%s%s" % (name[:dot], stamp, name[dot:])


def attachment_header(filename):
  return "Content-Disposition: attachment; filename=\"%s\"\r\n" % filename


def send_attachment(conn, path, filename):
  info = file_size_mtime(path)
  size = info[0] if info else 0
  send_head(conn, "200 OK", "text/plain; charset=utf-8", size, attachment_header(filename))
  if info:
    stream_file(conn, path)


def send_sections(conn, filename, sections):
  # Each section is a header line, the file (if it exists), and a trailing newline.
  prepared = []
  total = 0
  for title, path in sections:
    head = ("# %s\n" % title).encode()
    info = file_size_mtime(path)
    size = info[0] if info else 0
    prepared.append((head, path if info else None))
    total += len(head) + size + 1
  send_head(conn, "200 OK", "text/plain; charset=utf-8", total, attachment_header(filename))
  for head, path in prepared:
    conn.sendall(head)
    if path:
      stream_file(conn, path)
    conn.sendall(b"\n")


def send_download(conn, which):
  if which == "log":
    send_attachment(conn, LOG_FILE, download_filename("events.log"))
  elif which == "maintenance":
    send_attachment(conn, MAINT_FILE, download_filename("maintenance.hist"))
  elif which == "fan":
    send_attachment(conn, FAN_HISTORY_FILE, download_filename("fan.hist"))
  elif which == "debug":
    # Older file first so the download reads oldest to newest.
    send_sections(conn, download_filename("debug.txt"), (
      (DBG_OLD_FILE, DBG_OLD_FILE),
      (DBG_FILE, DBG_FILE),
    ))
  elif which == "history":
    send_sections(conn, download_filename("climate.txt"), (
      (HISTORY_FILE, HISTORY_FILE),
      (FAN_HISTORY_FILE, FAN_HISTORY_FILE),
      (PAUSE_FILE, PAUSE_FILE),
    ))
  elif which == "all":
    send_sections(conn, download_filename("terrarium.txt"), (
      (LOG_FILE, LOG_FILE),
      (HISTORY_FILE, HISTORY_FILE),
      (FAN_HISTORY_FILE, FAN_HISTORY_FILE),
      (PAUSE_FILE, PAUSE_FILE),
      (MAINT_FILE, MAINT_FILE),
    ))
  else:
    send(conn, "404 Not Found", "text/plain", "Not found")


def read_request(conn):
  # Return (method, path, query, body, content type).
  data = b""
  while data.find(b"\r\n\r\n") < 0 and len(data) < 4096:
    chunk = conn.recv(512)
    if not chunk:
      break
    data += chunk
  split = data.find(b"\r\n\r\n")
  if split < 0:
    raise ValueError("Bad request")
  head = data[:split].decode()
  body = data[split + 4:]
  lines = head.split("\r\n")
  parts = lines[0].split(" ")
  if len(parts) < 2:
    raise ValueError("Bad request")
  raw_path = parts[1]
  if "?" in raw_path:
    path, qs = raw_path.split("?", 1)
  else:
    path, qs = raw_path, ""
  length = 0
  ctype = ""
  for line in lines[1:]:
    key, _, value = line.partition(":")
    key = key.strip().lower()
    if key == "content-length":
      length = int(value.strip())
    elif key == "content-type":
      ctype = value.strip().lower()
  while len(body) < min(length, 2048):
    chunk = conn.recv(512)
    if not chunk:
      break
    body += chunk
  return parts[0], path, qs, body, ctype


def query_int(qs, key, default):
  for part in qs.split("&"):
    if part.startswith(key + "="):
      try:
        return int(part.split("=", 1)[1])
      except ValueError:
        return default
  return default


def api_button(data, now):
  toggle_fan(now)


def api_schedule(data, now):
  save_schedule(str(data["segments"]), int(data["manual_min"]), str(data["weekdays"]),
                int(data["humidity_limit"]), int(data["humidity_gate"]))


def api_settings(data, now):
  save_settings(int(data["sensor_interval_min"]), int(data["log_keep"]),
                str(data["timezone"]), str(data.get("maint_categories", "")),
                int(data.get("record", 1)),
                int(data.get("daily_reset", DEFAULT_DAILY_RESET)),
                int(data.get("daily_reset_hour", DEFAULT_DAILY_RESET_HOUR)),
                int(data.get("daily_reset_minute", DEFAULT_DAILY_RESET_MINUTE)))


def api_history_delete(data, now):
  delete_history_point(int(data["ts"]), data.get("which"))


def api_maintenance_delete(data, now):
  text = data.get("text")
  delete_maintenance(int(data["ts"]), str(data["kind"]), "" if text is None else str(text))
  return maintenance_json()


def api_wifi_setup(data, now):
  # Only while the setup network is open, so the LAN page cannot change WiFi.
  global reset_due_at
  if not ap_active:
    raise ValueError("WiFi setup is only available on the setup network.")
  ssid = str(data["ssid"])
  save_wifi_credentials(ssid, str(data.get("password", "")))
  log("WiFi: credentials saved for '%s' from the setup page; restarting." % ssid.strip())
  reset_due_at = utime.ticks_add(now, RESET_AFTER_SAVE_MS)
  return {"ok": True}


def api_sensor(data, now):
  sensor_read_now(now)


def api_maintenance(data, now):
  text = data.get("text")
  record_maintenance(str(data["kind"]), "" if text is None else str(text))
  return maintenance_json()


def api_tap(data, now):
  # NFC tag: log each kind unless it was already logged in the last TAP_DEDUPE_S.
  kinds = data["kinds"]
  if not isinstance(kinds, list) or not kinds:
    raise ValueError("No kind given.")
  if not time_synced:
    raise ValueError("Clock not synced.")
  wanted = []
  for kind in kinds[:MAX_CATEGORIES]:
    stored = match_category(str(kind).strip())
    if stored is None or stored == "note":
      raise ValueError("Unknown kind: %s" % kind)
    if stored not in wanted:
      wanted.append(stored)
  now_ts = utime.time()
  logged, skipped = [], []
  for stored in wanted:
    recent = False
    for ts, k, _ in maintenance:
      if k == stored and ts >= now_ts - TAP_DEDUPE_S:
        recent = True
        break
    if recent:
      skipped.append(stored)
    else:
      record_maintenance(stored, save=False)
      logged.append(stored)
  if logged:
    rewrite_maintenance_file()
    log("NFC tap: logged %s" % ", ".join(logged))
  t = utime.localtime(now_ts + tz_offset_s)
  return {"logged": logged, "skipped": skipped, "time": "%02d:%02d" % (t[3], t[4])}


# Opened by an NFC tag (/tap?kind=Mist,Feed). The script posts JSON to /api/tap
# so the write keeps the same cross-site protection as the dashboard.
TAP_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Terrarium</title>
<style>body{font-family:system-ui,sans-serif;display:flex;flex-direction:column;align-items:center;
justify-content:center;min-height:90vh;margin:0;text-align:center;background:#f4f6f4;color:#1c241f}
@media(prefers-color-scheme:dark){body{background:#141a16;color:#e4ebe6}}
#i{font-size:5rem;line-height:1}#m{font-size:1.4rem;margin:1rem}a{color:inherit;opacity:.7}
.ok #i{color:#2e9d5b}.bad #i{color:#d0453c}</style></head>
<body><div id="i">&hellip;</div><div id="m">Logging&hellip;</div><a href="/">Open dashboard</a>
<script>
var I=document.getElementById("i"),M=document.getElementById("m");
function done(ok,t){document.body.className=ok?"ok":"bad";I.textContent=ok?"\\u2713":"\\u2717";M.textContent=t}
var k=(new URLSearchParams(location.search).get("kind")||"").split(",").map(function(s){return s.trim()}).filter(Boolean);
if(!k.length)done(false,"No kind in the URL. Use /tap?kind=Mist");
else fetch("/api/tap",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({kinds:k})})
.then(function(r){return r.ok?r.json():r.text().then(function(t){throw new Error(t)})})
.then(function(d){var p=[];if(d.logged.length)p.push(d.logged.join(" + ")+" logged \\u00b7 "+d.time);
if(d.skipped.length)p.push(d.skipped.join(" + ")+" already logged");done(true,p.join(". "))})
.catch(function(e){done(false,e.message||"Could not reach the board.")});
</script></body></html>"""


# Each returns the reply body, or None to reply with the status.
POST_ROUTES = {
  "/api/button": api_button,
  "/api/schedule": api_schedule,
  "/api/settings": api_settings,
  "/api/maintenance": api_maintenance,
  "/api/tap": api_tap,
  "/api/sensor": api_sensor,
  "/api/wifi-setup": api_wifi_setup,
  "/api/history-delete": api_history_delete,
  "/api/maintenance-delete": api_maintenance_delete,
  "/api/purge-log": lambda data, now: purge_log(),
  "/api/purge-history": lambda data, now: purge_history(),
  "/api/purge-maintenance": lambda data, now: purge_maintenance(),
  "/api/purge-all": lambda data, now: purge_all(),
}


def handle(conn, method, path, qs, body, ctype, now):
  if method == "GET":
    # While the home network is joined (setup opened by the button), / stays the
    # normal page for LAN users and the setup page is at /setup.
    if ap_active and (path == "/setup" or (path == "/" and not wifi_connected)):
      send_static(conn, SETUP_PAGE, "text/html; charset=utf-8")
    elif path == "/":
      send_page(conn)
    elif path == "/api/wifi-scan":
      send_json(conn, {"ssids": ap_ssids, "hostname": hostname or DEFAULT_HOSTNAME})
    elif path in STATIC_FILES:
      send_static(conn, STATIC_FILES[path][0], STATIC_FILES[path][1])
    elif path == "/api/status":
      send_json(conn, status(now))
    elif path == "/api/logs":
      gc.collect()
      body = "\n".join(log_lines)
      send(conn, "200 OK", "text/plain; charset=utf-8", body)
      body = None
      gc.collect()
    elif path == "/api/history":
      page = query_int(qs, "page", 0) if "page=" in qs else None
      gc.collect()
      send_json(conn, history_json(query_int(qs, "days", 7), page))
    elif path == "/api/maintenance":
      send_json(conn, maintenance_json())
    elif path == "/tap":
      send(conn, "200 OK", "text/html; charset=utf-8", TAP_PAGE)
    elif path == "/api/download":
      which = ""
      for part in qs.split("&"):
        if part.startswith("which="):
          which = part.split("=", 1)[1]
          break
      send_download(conn, which)
    else:
      send(conn, "404 Not Found", "text/plain", "Not found")
    return
  route = POST_ROUTES.get(path) if method == "POST" else None
  if route is None:
    send(conn, "404 Not Found", "text/plain", "Not found")
    return
  # Another site can send a plain-text POST here without asking. JSON needs the
  # browser to ask first, and this server never says yes.
  if not ctype.startswith("application/json"):
    send(conn, "415 Unsupported Media Type", "text/plain", "Send JSON.")
    return
  try:
    data = json.loads(body.decode()) if body else {}
    reply = route(data, now)
  except (ValueError, KeyError, TypeError, AttributeError) as e:
    send(conn, "400 Bad Request", "text/plain", str(e) or "Invalid request.")
    return
  send_json(conn, status(now) if reply is None else reply)


def web_poll(now):
  global web_accepts, web_accept_errs
  if server is None:
    return
  try:
    conn, _ = server.accept()
  except OSError as e:
    code = e.args[0] if e.args else 0
    # Non-blocking: EAGAIN/EWOULDBLOCK when idle. Anything else may mean wedged PCBs.
    if code not in (11, 35, 116):
      web_accept_errs += 1
      # #region agent log
      if web_accept_errs <= 5 or web_accept_errs % 50 == 0:
        dbg("A", "main.py:web_poll", "accept_err", dbg_snap({"code": code}))
      # #endregion
    return
  web_accepts += 1
  # #region agent log
  if web_accepts <= 3 or web_accepts % DBG_ACCEPT_EVERY == 0:
    path_hint = "?"
    try:
      conn.settimeout(1)
      method, path, qs, body, ctype = read_request(conn)
      path_hint = path
      dbg("A", "main.py:web_poll", "accept_ok", dbg_snap({"path": path_hint, "n": web_accepts}))
      handle(conn, method, path, qs, body, ctype, now)
    except Exception as e:
      dbg("E", "main.py:web_poll", "handle_err", dbg_snap({"err": str(e), "path": path_hint}))
      try:
        send(conn, "500 Internal Server Error", "text/plain", str(e))
      except Exception:
        pass
    finally:
      conn.close()
      gc.collect()
    return
  # #endregion
  try:
    conn.settimeout(1)
    method, path, qs, body, ctype = read_request(conn)
    handle(conn, method, path, qs, body, ctype, now)
  except Exception as e:
    # #region agent log
    dbg("E", "main.py:web_poll", "handle_err", dbg_snap({"err": str(e)}))
    # #endregion
    try:
      send(conn, "500 Internal Server Error", "text/plain", str(e))
    except Exception:
      pass
  finally:
    conn.close()
    gc.collect()


# ---------------------------------------------------------------- boot

RESET_CAUSE_NAMES = {}
for _name in ("PWRON_RESET", "HARD_RESET", "WDT_RESET", "DEEPSLEEP_RESET", "SOFT_RESET"):
  if hasattr(machine, _name):
    RESET_CAUSE_NAMES[getattr(machine, _name)] = _name

# Safe mode: holding the button during power-up/reset skips the controller and
# leaves the board at the REPL, so Thonny/mpremote can always get back in.
# Checked before any file is read, so a damaged file cannot block it.
if btn_pin.value() == 0:
  log("SAFE MODE: button held at boot, controller NOT started.")
  print("--> Board is idle at the REPL; edit files, then reset to run normally.")
  print("--> (Not holding it? The button is miswired: use the DIAGONAL legs.)")
  sys.exit()

try:
  gc.threshold(GC_THRESHOLD)
except AttributeError:
  pass
load_settings()
load_log()
load_schedule()
# #region agent log
dbg("E", "main.py:boot", "boot", {
  "cause": RESET_CAUSE_NAMES.get(machine.reset_cause(), machine.reset_cause()),
  "mem_free": gc.mem_free(),
})
# #endregion
if settings_tz_rejected:
  log("Settings timezone '%s' is not built in; keeping the wifi.cfg timezone." % settings_tz_rejected)

_cause = machine.reset_cause()
log("Terrarium Climate Controller starting (ESP32-C3), reset cause: %s" % RESET_CAUSE_NAMES.get(_cause, _cause))
log("Pins: fan=GPIO%d  button=GPIO%d  sensor=GPIO%d" % (FAN_GPIO, BTN_GPIO, DHT_GPIO))
log("Schedule: %s" % schedule_text())
if daily_reset_on:
  _reset_txt = ", daily reset at %02d:%02d" % (daily_reset_hour, daily_reset_minute)
else:
  _reset_txt = ", daily reset off"
log("Settings: sensor every %d min, keep %d log lines%s%s." % (
  sensor_interval_ms // MINUTE, log_keep, "" if recording else ", recording paused", _reset_txt))

button_start()
sensor_start()
# WiFi needs one large free block, so history stays on flash until the join
# finishes (see load_runtime_data). Flash reads during association stall the
# radio on this single-core chip and leave the heap too tight for the stack.
wifi_start(utime.ticks_ms())

print("Waiting %s before enabling the fan..." % fmt_duration(STARTUP_DELAY_MS))
utime.sleep_ms(STARTUP_DELAY_MS)
boot_at = utime.ticks_ms()
mem_logged_at = boot_at
log_memory()
log("Controller ready.")


# ---------------------------------------------------------------- main loop

def control_step(now):
  global manual_running, btn_blank_start, fan_was_active, mem_logged_at, dbg_beat_at, btn_long

  if reset_due_at is not None and utime.ticks_diff(now, reset_due_at) >= 0:
    fan_pin.value(0)
    machine.reset()
  refresh_tz()
  wifi_poll(now)
  # #region agent log
  if dbg_beat_at == 0:
    dbg_beat_at = now
  elif utime.ticks_diff(now, dbg_beat_at) >= DBG_BEAT_MS:
    dbg_beat_at = now
    dbg("A", "main.py:control_step", "heartbeat", dbg_snap())
  # #endregion
  # No wifi.cfg: load history after a short wait so the fan schedule still works.
  if (not history_loaded and wlan is None and
      utime.ticks_diff(now, boot_at) >= HISTORY_LOAD_WAIT_MS):
    load_runtime_data()
  clock_poll(now)
  ensure_pause_open()
  sensor_poll(now)
  daily_reset_poll(now)
  if history_loaded and utime.ticks_diff(now, mem_logged_at) >= MEM_LOG_MS:
    log_memory()
    mem_logged_at = now

  # 1. Check Manual Run Expiration. The run itself is stored in fan.hist.
  if manual_running and utime.ticks_diff(now, manual_start) >= manual_ms:
    manual_running = False

  # 2. Handle Button Press (debounced in the interrupt, EMI-blanked here)
  blanked = btn_blank_start is not None and utime.ticks_diff(now, btn_blank_start) < EMI_BLANK_MS
  if not blanked:
    btn_blank_start = None
  if button_pressed() and not blanked:
    toggle_fan(now)
  if btn_long:
    btn_long = False
    ap_start(now, "button held")

  # 3. Handle one web request, if any
  web_poll(now)

  # 4. Drive Fan Output. Schedule wins, so an on-demand run splits when a slot starts.
  sched_running, _, _ = schedule_state()
  fan_active = sched_running or manual_running
  if fan_active and not fan_was_active:
    # Also blank when a scheduled run starts the fan for the same reason
    btn_blank_start = now
  fan_was_active = fan_active
  fan_pin.value(1 if fan_active else 0)
  track_fan_run(fan_active, manual_running and not sched_running)


errors = 0
last_error = None
error_logged_at = 0
try:
  while True:
    now = utime.ticks_ms()
    try:
      control_step(now)
      errors = 0
    except Exception as e:
      errors += 1
      text = "%s: %s" % (type(e).__name__, e)
      # #region agent log
      dbg("E", "main.py:loop", "loop_error", dbg_snap({"n": errors, "err": text}))
      # #endregion
      if text != last_error or utime.ticks_diff(now, error_logged_at) >= MINUTE:
        log("Loop error (%d in a row): %s" % (errors, text))
        last_error = text
        error_logged_at = now
      if errors >= ERROR_RESET_COUNT:
        log("Too many loop errors; resetting.")
        fan_pin.value(0)
        machine.reset()
      utime.sleep_ms(500)
    utime.sleep_ms(LOOP_MS)
finally:
  fan_pin.value(0)
  track_fan_run(False, False)
  log("Program stopped: fan OFF.")

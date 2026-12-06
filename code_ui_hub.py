"""
CircuitPython entry point for the ESP32-S3 UI hub.

Initializes the ST7789 SPI display (``UI_Hub``) and Adafruit I2C QT pushbutton
rotary encoder (Seesaw), displays live Wi-Fi / NTP / ThingSpeak / ESP-NOW boot
progress, pairs with configured sensor nodes, and continuously polls them while
handling rotary page navigation and pushbutton on-demand air-quality refreshes.
"""

import os
import json
import asyncio
import board
import rtc
import adafruit_ticks
from wifi_manager import WifiManager
from espnow_manager import ESPNowManager
from ThingSpeak import ThingSpeak
from IFTTT import IFTTT
from UI_Hub import (
    UI_Hub,
    LEVEL_POOR,
    LEVEL_STYLES,
    classify_tvoc,
    classify_eco2,
    classify_pm1,
    classify_pm25,
    classify_pm10,
    normalize_mac,
    normalize_sensor_data,
)

try:
    from adafruit_seesaw import seesaw as seesaw_mod
    from adafruit_seesaw import rotaryio as seesaw_rotaryio
    from adafruit_seesaw import digitalio as seesaw_digitalio
except ImportError:
    seesaw_mod = None
    seesaw_rotaryio = None
    seesaw_digitalio = None

# --- ST7789 SPI Display Pins (ESP32-S3 Feather) ---
# Display SCL -> board.SCK, Display SDA -> board.MOSI (4-wire SPI, NOT I2C!)
# Do NOT use board.D5 if reserved for a 24-LED NeoPixel ring.
TFT_CS_PIN = board.D14
TFT_DC_PIN = board.D13
TFT_RST_PIN = board.D12
TFT_ROTATION = 90  # 320x240 landscape

# --- Adafruit I2C QT Rotary Encoder (Seesaw, Product ID 4991) ---
ENCODER_I2C_ADDR = 0x36
ENCODER_BUTTON_PIN = 24
ENCODER_INVERT = True       # Negate position so clockwise = next page
ENCODER_POLL_SEC = 0.03     # 30ms input scan interval for responsive UI
BUTTON_DEBOUNCE_MS = 250    # Ignore bounce / rapid re-triggers within 250ms

# Optional friendly room names mapped by sensor node MAC address.
# Unmapped sensors automatically display as "Room 1", "Room 2", etc.
ROOM_NAMES = {
    # "28:37:2f:8c:b7:e8": "Living Room",
    # "aa:bb:cc:dd:ee:02": "Bedroom",
}

# ThingSpeak configuration and ESP-NOW polling/re-pairing intervals
SENSOR_MAC_FIELD = 8             # ThingSpeak field storing registered sensor MACs
SENSOR_NAME_FIELD = 1            # ThingSpeak field ("name") storing [mac, name] JSON list
# Sensor measurement columns mapped across ThingSpeak fields 2-7
THINGSPEAK_SENSOR_FIELDS = (
    (2, "tvoc"),
    (3, "eco2"),
    (4, "aqi"),
    (5, "pm1_0"),
    (6, "pm2_5"),
    (7, "pm10_0"),
)
POLL_INTERVAL_SEC = 5            # Delay between automatic sensor poll cycles
REQUEST_REPLY_TIMEOUT_MS = 2000  # Max wait for a sensor's data packet after ACK
MAX_MISSED_POLLS = 2             # Consecutive failed polls before dropping a peer
REPAIR_TIMEOUT_SEC = 16          # Broadcast window when other sensors are still online
REPAIR_RETRY_INTERVAL_MS = 30000 # Periodic retry cadence for still-missing sensors
EMPTY_REPAIR_DELAY_SEC = 2       # Short pause between retries when 0 sensors are paired

# IFTTT push alert settings (triggers when a metric reaches ALERT_MIN_LEVEL or worse)
# Default LEVEL_POOR = 3: TVOC > 220 ppb, eCO2 >= 1000 ppm, PM2.5 > 50 / PM10 > 75 / PM1.0 > 34 ug/m3
ALERT_MIN_LEVEL = LEVEL_POOR
ALERT_COOLDOWN_MS = 15 * 60 * 1000  # 15 minutes between repeat alerts per room & type

THINGSPEAK_CHANNEL_ID = os.getenv("THINGSPEAK_CHANNEL_ID")
THINGSPEAK_READ_API_KEY = os.getenv("THINGSPEAK_READ_API_KEY")
THINGSPEAK_WRITE_API_KEY = os.getenv("THINGSPEAK_WRITE_API_KEY")


def init_display() -> UI_Hub:
    """Initialize the ST7789 SPI display and return the ``UI_Hub`` controller."""
    spi = board.SPI()
    return UI_Hub(
        spi_bus=spi,
        cs=TFT_CS_PIN,
        dc=TFT_DC_PIN,
        rst=TFT_RST_PIN,
        rotation=TFT_ROTATION,
        room_names=ROOM_NAMES,
    )


def init_rotary_encoder():
    """
    Initialize the Adafruit I2C QT Rotary Encoder over STEMMA QT / I2C.

    Returns:
        tuple: ``(encoder, button)`` or ``(None, None)`` if unavailable.
    """
    if seesaw_mod is None:
        print("[!] adafruit_seesaw not found in /lib - rotary encoder disabled")
        return None, None

    try:
        i2c = board.STEMMA_I2C() if hasattr(board, "STEMMA_I2C") else board.I2C()
        ss = seesaw_mod.Seesaw(i2c, addr=ENCODER_I2C_ADDR)
        product_id = (ss.get_version() >> 16) & 0xFFFF
        print(f"[+] Rotary encoder Seesaw found (product {product_id}) at 0x{ENCODER_I2C_ADDR:02x}")
        if product_id != 4991:
            print(f"[!] Unexpected Seesaw product ID {product_id} (expected 4991)")

        ss.pin_mode(ENCODER_BUTTON_PIN, ss.INPUT_PULLUP)
        button = seesaw_digitalio.DigitalIO(ss, ENCODER_BUTTON_PIN)
        encoder = seesaw_rotaryio.IncrementalEncoder(ss)
        return encoder, button
    except Exception as err:
        print(f"[!] Rotary encoder init error: {err}")
        return None, None


def get_sensor_macs(ts, field_id=SENSOR_MAC_FIELD):
    """
    Fetch ``field_id`` from ThingSpeak and return unique, non-empty MAC strings.

    Args:
        ts: Initialized ``ThingSpeak`` client.
        field_id: ThingSpeak channel field number (1-8) containing sensor MACs.

    Returns:
        list[str]: Deduplicated MAC address strings in discovery order.
    """
    data = ts.read_channel_field(field_id)
    field_key = f"field{field_id}"
    macs = []
    seen = set()

    for entry in data.get("feeds", []):
        mac = entry.get(field_key)
        if mac is not None:
            mac = str(mac).strip()
            # Normalize delimiters and case so equivalent MAC formats are deduplicated
            normalized = mac.replace(":", "").replace("-", "").replace(" ", "").lower()
            if mac and normalized not in seen:
                seen.add(normalized)
                macs.append(mac)

    return macs


# ------------------------------------------------------------------
# Boot Sequence (Display First -> Wi-Fi -> NTP/ThingSpeak -> Encoder)
# ------------------------------------------------------------------

ui_hub = init_display()
ui_hub.show_startup()
ui_hub.set_startup_footer("Initializing peripherals...")

rotary_encoder, rotary_button = init_rotary_encoder()

espnow_manager = ESPNowManager()
myRTC = rtc.RTC()

# Step 1: Connect to Wi-Fi with live startup screen feedback
wifi_ssid = os.getenv("CIRCUITPY_WIFI_SSID") or "Wi-Fi"
ui_hub.set_wifi_status("active", f"Connecting to {wifi_ssid}...")
ui_hub.set_startup_footer("Connecting to Wi-Fi...")
wifi_manager = WifiManager(auto_connect=False)
wifi_ok = False
try:
    wifi_ok = wifi_manager.connect()
except Exception as err:
    print(f"[!] Wi-Fi connect error: {err}")

if wifi_ok and wifi_manager.connected:
    ip_str = str(wifi_manager.ip_address)
    rssi = wifi_manager.signal_strength
    rssi_txt = f" ({rssi} dBm)" if rssi is not None else ""
    ui_hub.set_wifi_status("ok", f"{ip_str}{rssi_txt}")
else:
    ui_hub.set_wifi_status("error", "Wi-Fi failed (offline mode)")

# Step 2: Sync onboard RTC via NTP, initialize IFTTT, and load sensor MACs from ThingSpeak
SENSOR_MACS = []
ifttt_client = None
thingspeak = None
if wifi_manager.connected:
    ui_hub.set_cloud_status("active", "Syncing NTP & ThingSpeak...")
    ui_hub.set_startup_footer("Loading sensor list from ThingSpeak...")
    rtc_ok = False
    try:
        myRTC.datetime = wifi_manager.utc_time
        rtc_ok = True
        print("RTC synced with NTP time")
    except Exception as e:
        print("RTC Sync Error:", e)

    try:
        ifttt_client = IFTTT(session=wifi_manager.requests)
        print("[+] IFTTT webhook alerts initialized")
    except Exception as e:
        print(f"[!] IFTTT init error (alerts disabled): {e}")

    try:
        thingspeak = ThingSpeak(
            THINGSPEAK_READ_API_KEY,
            THINGSPEAK_WRITE_API_KEY,
            THINGSPEAK_CHANNEL_ID,
            session=wifi_manager.requests,
        )
        SENSOR_MACS = get_sensor_macs(thingspeak)
        print(f"Loaded sensor MACs from ThingSpeak field {SENSOR_MAC_FIELD}: {SENSOR_MACS}")
        rtc_label = "RTC OK" if rtc_ok else "RTC err"
        ui_hub.set_cloud_status("ok", f"{rtc_label} | {len(SENSOR_MACS)} sensors found")
    except Exception as e:
        print("ThingSpeak Error:", e)
        ui_hub.set_cloud_status("error", "ThingSpeak load failed")
else:
    ui_hub.set_cloud_status("warn", "Skipped (no Wi-Fi)")

ui_hub.register_sensors(SENSOR_MACS, room_names=ROOM_NAMES)

# Tracks (last_sent_ms, last_level) per (normalized_mac, alert_type) to avoid alert spam
_alert_history = {}


def check_and_send_alerts(mac, raw_data: dict):
    """
    Inspect incoming sensor readings against IAQ limits and POST IFTTT push
    notifications (``tvoc``, ``eco2``, ``particles``) when limits are broken.

    Respects ``ALERT_COOLDOWN_MS`` per room/alert type while still sending an
    immediate notification if a metric escalates to a worse severity tier.
    """
    if ifttt_client is None or not wifi_manager.connected:
        return

    data = normalize_sensor_data(raw_data)
    mac_key = normalize_mac(mac)
    room_name = ui_hub.get_room_name(mac_key)
    now_ms = adafruit_ticks.ticks_ms()

    alerts_to_check = []

    # 1. TVOC (UBA 2007 limit: > 220 ppb = POOR)
    tvoc = data.get("tvoc")
    tvoc_lvl = classify_tvoc(tvoc)
    if tvoc_lvl >= ALERT_MIN_LEVEL:
        lvl_name = LEVEL_STYLES[tvoc_lvl][2]
        alerts_to_check.append(
            ("tvoc", tvoc_lvl, f"{room_name}: TVOC {lvl_name} ({tvoc:.0f} ppb)")
        )

    # 2. eCO2 (Atmotube limit: >= 1000 ppm = POOR)
    eco2 = data.get("eco2")
    eco2_lvl = classify_eco2(eco2)
    if eco2_lvl >= ALERT_MIN_LEVEL:
        lvl_name = LEVEL_STYLES[eco2_lvl][2]
        alerts_to_check.append(
            ("eco2", eco2_lvl, f"{room_name}: eCO2 {lvl_name} ({eco2:.0f} ppm)")
        )

    # 3. Particulate matter (Atmotube limits: PM1 > 34, PM2.5 > 50, PM10 > 75 ug/m3)
    pm1 = data.get("pm1_0")
    pm25 = data.get("pm2_5")
    pm10 = data.get("pm10_0")
    pm_lvl = max(classify_pm1(pm1), classify_pm25(pm25), classify_pm10(pm10))
    if pm_lvl >= ALERT_MIN_LEVEL:
        lvl_name = LEVEL_STYLES[pm_lvl][2]
        parts = []
        if pm25 is not None:
            parts.append(f"PM2.5 {pm25:.1f}")
        if pm10 is not None:
            parts.append(f"PM10 {pm10:.1f}")
        if pm1 is not None:
            parts.append(f"PM1 {pm1:.1f}")
        pm_summary = ", ".join(parts)
        alerts_to_check.append(
            ("particles", pm_lvl, f"{room_name}: Particles {lvl_name} ({pm_summary} ug/m3)")
        )

    active_types = set()
    for alert_type, level, message in alerts_to_check:
        active_types.add(alert_type)
        key = (mac_key, alert_type)
        prev = _alert_history.get(key)
        should_send = (
            prev is None
            or level > prev[1]
            or adafruit_ticks.ticks_diff(now_ms, prev[0]) >= ALERT_COOLDOWN_MS
        )
        if should_send:
            try:
                if ifttt_client.trigger_push(alert_type, message):
                    _alert_history[key] = (now_ms, level)
                    print(f"[!] Sent IFTTT '{alert_type}' alert: {message}")
            except Exception as err:
                print(f"[!] IFTTT '{alert_type}' alert failed: {err}")

    # Clear expired history for metrics that have returned to safe levels
    for alert_type in IFTTT.VALID_ALERT_TYPES:
        if alert_type not in active_types:
            key = (mac_key, alert_type)
            prev = _alert_history.get(key)
            if prev is not None and adafruit_ticks.ticks_diff(now_ms, prev[0]) >= ALERT_COOLDOWN_MS:
                _alert_history.pop(key, None)


def push_to_thingspeak(mac, raw_data: dict) -> bool:
    """
    Push a sensor node's identifier and readings to ThingSpeak fields 1-7:
      field1 (name): JSON list ``[mac, sensor_name]``
      field2: tvoc
      field3: eco2
      field4: aqi
      field5: pm1_0
      field6: pm2_5
      field7: pm10_0

    Returns:
        bool: True if ThingSpeak accepted the update (entry ID > 0).
    """
    if thingspeak is None or not wifi_manager.connected:
        return False

    data = normalize_sensor_data(raw_data)
    payload = {}
    for field_num, key in THINGSPEAK_SENSOR_FIELDS:
        val = data.get(key)
        if val is not None:
            payload[f"field{field_num}"] = val

    if not payload:
        return False

    mac_str = normalize_mac(mac)
    sensor_name = ui_hub.get_room_name(mac_str)
    payload[f"field{SENSOR_NAME_FIELD}"] = json.dumps([mac_str, sensor_name])

    try:
        entry_id = thingspeak.write_fields(payload)
        if entry_id > 0:
            print(f"[+] Pushed reading from {sensor_name} ({mac_str}) to ThingSpeak (entry {entry_id})")
            return True
        print(f"[!] ThingSpeak rejected update for {sensor_name} ({mac_str}) (entry_id=0; check rate limit/key)")
        return False
    except Exception as err:
        print(f"[!] ThingSpeak push failed for {sensor_name} ({mac_str}): {err}")
        return False


async def _monitor_pairing_progress(expected_count: int, stop_flag: list):
    """Background helper that updates the startup progress bar during ESP-NOW pairing."""
    last_count = -1
    while not stop_flag[0]:
        paired_count = len(espnow_manager.paired_sensors)
        if paired_count != last_count:
            last_count = paired_count
            ch = espnow_manager._channel
            ch_str = f" (ch {ch})" if ch is not None else ""
            ui_hub.set_espnow_status(
                paired_count,
                expected_count,
                state="active",
                detail=f"Paired {paired_count}/{expected_count} sensors{ch_str}",
            )
        await asyncio.sleep(0.15)


async def encoder_input_task(manual_poll_event: asyncio.Event, priority_mac_ref: list):
    """
    Continuously poll the Adafruit I2C QT rotary encoder and pushbutton.

    - Rotating changes UI pages (Overview <-> Room 1 <-> Room 2 ...).
    - Pressing the pushbutton triggers an immediate air-quality poll over ESP-NOW.
    """
    if rotary_encoder is None and rotary_button is None:
        return

    last_pos = None
    if rotary_encoder is not None:
        try:
            raw = rotary_encoder.position
            last_pos = -raw if ENCODER_INVERT else raw
        except Exception as err:
            print(f"[!] Encoder initial read error: {err}")

    button_held = False
    last_press_ms = adafruit_ticks.ticks_ms()

    while True:
        # 1. Check rotary knob movement for page switching
        if rotary_encoder is not None:
            try:
                raw = rotary_encoder.position
                pos = -raw if ENCODER_INVERT else raw
                if last_pos is None:
                    last_pos = pos
                elif pos != last_pos:
                    delta = pos - last_pos
                    last_pos = pos
                    ui_hub.change_page(delta)
            except Exception as err:
                print(f"[!] Encoder read error: {err}")

        # 2. Check pushbutton (active LOW on Seesaw pin 24) for immediate poll
        if rotary_button is not None:
            try:
                pressed = not rotary_button.value
                now_ms = adafruit_ticks.ticks_ms()
                if pressed and not button_held:
                    button_held = True
                    if adafruit_ticks.ticks_diff(now_ms, last_press_ms) >= BUTTON_DEBOUNCE_MS:
                        last_press_ms = now_ms
                        print("[*] Encoder button pressed - requesting immediate air quality poll")
                        priority_mac_ref[0] = ui_hub.current_sensor_mac
                        ui_hub.set_polling_status(True, "POLLING NOW...")
                        manual_poll_event.set()
                elif not pressed and button_held:
                    button_held = False
            except Exception as err:
                print(f"[!] Encoder button read error: {err}")

        await asyncio.sleep(ENCODER_POLL_SEC)


async def _wait_for_next_poll(delay_sec: float, manual_poll_event: asyncio.Event):
    """Sleep up to ``delay_sec`` seconds, waking early if the pushbutton is pressed."""
    if manual_poll_event.is_set():
        manual_poll_event.clear()
        return
    try:
        await asyncio.wait_for(manual_poll_event.wait(), timeout=delay_sec)
        manual_poll_event.clear()
    except asyncio.TimeoutError:
        pass


async def main():
    """Pair with sensor nodes and run the continuous polling and re-pairing loop."""
    expected_count = len(SENSOR_MACS)
    ui_hub.set_espnow_status(
        0,
        expected_count,
        state="active" if expected_count > 0 else "warn",
        detail=f"Pairing 0/{expected_count} sensors..." if expected_count > 0 else "No sensor MACs configured",
    )
    ui_hub.set_startup_footer("Waiting for ESP-NOW sensor nodes...")

    # Step 3: Initialize ESP-NOW as hub and pair while updating the startup UI
    print("Initializing ESP-NOW hub...")
    stop_flag = [False]
    progress_task = asyncio.create_task(_monitor_pairing_progress(expected_count, stop_flag))
    try:
        paired_sensors = await espnow_manager.init_hub(SENSOR_MACS)
    finally:
        stop_flag[0] = True
        try:
            await progress_task
        except Exception:
            pass

    print(f"Paired sensors: {[espnow_manager.mac_to_str(m) for m in paired_sensors]}")

    # Show final pairing result on the startup screen before opening the dashboard
    if expected_count == 0:
        ui_hub.set_espnow_status(0, 0, state="warn", detail="0 sensors configured")
    elif len(paired_sensors) >= expected_count:
        ui_hub.set_espnow_status(
            len(paired_sensors), expected_count, state="ok", detail=f"All {len(paired_sensors)} sensors paired!"
        )
    elif len(paired_sensors) > 0:
        ui_hub.set_espnow_status(
            len(paired_sensors),
            expected_count,
            state="warn",
            detail=f"Paired {len(paired_sensors)}/{expected_count} (will retry)",
        )
    else:
        ui_hub.set_espnow_status(0, expected_count, state="error", detail="0 paired (will keep retrying)")

    ui_hub.set_startup_footer("Launching Air Quality Dashboard...")
    for mac in paired_sensors:
        ui_hub.set_sensor_online(mac, True)
    await asyncio.sleep(1.0)

    # Transition to Main Overview (Page 0) and start the rotary encoder task
    ui_hub.finish_startup()

    manual_poll_event = asyncio.Event()
    priority_mac_ref = [None]
    asyncio.create_task(encoder_input_task(manual_poll_event, priority_mac_ref))

    missed_polls = {mac: 0 for mac in paired_sensors}
    last_repair_ms = adafruit_ticks.ticks_ms()

    while True:
        needs_immediate_repair = False

        # If Wi-Fi switched channels, previously paired sensors are on the old channel
        if espnow_manager.sync_hub_channel() and paired_sensors:
            print("[!] Wi-Fi channel changed, clearing peers to re-pair...")
            for mac in list(paired_sensors):
                espnow_manager.remove_peer(mac)
                ui_hub.set_sensor_online(mac, False)
            paired_sensors = []
            missed_polls.clear()
            needs_immediate_repair = True

        # If user pressed the button while viewing a specific room, poll that room first
        poll_order = list(paired_sensors)
        priority_norm = priority_mac_ref[0]
        priority_mac_ref[0] = None
        if priority_norm is not None:
            poll_order.sort(key=lambda m: 0 if normalize_mac(m) == priority_norm else 1)

        # Request readings from each paired sensor node
        if poll_order:
            ui_hub.set_polling_status(True, "POLLING...")

        for mac in poll_order:
            mac_str = espnow_manager.mac_to_str(mac)
            print(f"Requesting data from {mac_str}...")
            poll_ok = False

            if await espnow_manager.send_message(mac, espnow_manager.REQUEST_MESSAGE):
                reply = await espnow_manager.read_message(mac, timeout_ms=REQUEST_REPLY_TIMEOUT_MS)
                if reply:
                    sender_mac, data = reply
                    print(f"Received from {espnow_manager.mac_to_str(sender_mac)}: {data}")
                    ui_hub.update_sensor(sender_mac, data)
                    check_and_send_alerts(sender_mac, data)
                    push_to_thingspeak(sender_mac, data)
                    poll_ok = True
                else:
                    print(f"No response from {mac_str}")
            else:
                print(f"Failed to send request to {mac_str}")

            if poll_ok:
                missed_polls[mac] = 0
            else:
                missed_polls[mac] = missed_polls.get(mac, 0) + 1
                print(f"[!] Missed poll for {mac_str} ({missed_polls[mac]}/{MAX_MISSED_POLLS})")
                if missed_polls[mac] >= MAX_MISSED_POLLS:
                    print(f"[!] Sensor {mac_str} disconnected, removing peer to re-pair...")
                    espnow_manager.remove_peer(mac)
                    paired_sensors.remove(mac)
                    missed_polls.pop(mac, None)
                    ui_hub.set_sensor_online(mac, False)
                    needs_immediate_repair = True

        ui_hub.set_polling_status(False)

        # Re-pair if any configured sensors are missing or disconnected
        if len(paired_sensors) < expected_count:
            all_disconnected = len(paired_sensors) == 0
            repair_due = (
                all_disconnected
                or needs_immediate_repair
                or adafruit_ticks.ticks_diff(adafruit_ticks.ticks_ms(), last_repair_ms) >= REPAIR_RETRY_INTERVAL_MS
            )
            if repair_due:
                timeout_sec = espnow_manager.PAIR_TIMEOUT_SEC if all_disconnected else REPAIR_TIMEOUT_SEC
                print(
                    f"[*] Attempting to re-pair missing sensors "
                    f"({len(paired_sensors)}/{expected_count} currently paired)..."
                )
                ui_hub.set_polling_status(True, "RE-PAIRING...")
                paired_sensors = await espnow_manager.repair_hub(SENSOR_MACS, timeout_sec=timeout_sec)
                ui_hub.set_polling_status(False)
                last_repair_ms = adafruit_ticks.ticks_ms()
                for mac in paired_sensors:
                    missed_polls.setdefault(mac, 0)
                    ui_hub.set_sensor_online(mac, True)
                print(f"Paired sensors: {[espnow_manager.mac_to_str(m) for m in paired_sensors]}")

        # Wait for the normal interval, or wake immediately on rotary button press
        if expected_count > 0 and len(paired_sensors) == 0:
            await _wait_for_next_poll(EMPTY_REPAIR_DELAY_SEC, manual_poll_event)
        else:
            await _wait_for_next_poll(POLL_INTERVAL_SEC, manual_poll_event)


if __name__ == "__main__":
    asyncio.run(main())

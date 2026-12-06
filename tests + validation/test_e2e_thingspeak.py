"""
End-to-end test for sensor data parsing, UI_Hub room naming,
code_ui_hub.push_to_thingspeak, and ThingSpeak.write_fields with field1 ("name")
carrying a JSON list ``[mac, sensor_name]``.
"""

import json
import os
import sys
import types

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


# ---------------------------------------------------------------------------
# Lightweight mocks for CircuitPython hardware / display / networking modules
# ---------------------------------------------------------------------------
class _FakeResponse:
    def __init__(self, text="", json_data=None, status_code=200):
        self.text = text
        self._json = json_data
        self.status_code = status_code

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _MockSession:
    def __init__(self):
        self.gets = []
        self.posts = []
        self.next_entry_id = 100
        self.force_entry_id = None

    def get(self, url):
        self.gets.append(url)
        if "feeds.json" in url:
            return _FakeResponse(
                json_data={
                    "channel": {
                        "id": 3564817,
                        "name": "IAQ Monitor",
                        "field1": "name",
                        "field2": "TVOC (ppb)",
                        "field3": "eCO2 (ppm)",
                        "field4": "AQI",
                        "field5": "PM 1.0 (ug/m3)",
                        "field6": "PM 2.5 (ug/m3)",
                        "field7": "PM 10 (ug/m3)",
                        "field8": "Sensor MACs",
                    },
                    "feeds": [],
                }
            )
        if "fields/8.json" in url:
            return _FakeResponse(
                json_data={
                    "channel": {"id": 3564817, "field8": "Sensor MACs"},
                    "feeds": [
                        {"field8": "28:37:2F:8C:B7:E8"},
                        {"field8": "aa-bb-cc-dd-ee-02"},
                    ],
                }
            )
        raise AssertionError(f"Unexpected GET URL: {url}")

    def post(self, url, data=None):
        self.posts.append({"url": url, "data": dict(data or {})})
        if self.force_entry_id is not None:
            eid = self.force_entry_id
        else:
            self.next_entry_id += 1
            eid = self.next_entry_id
        return _FakeResponse(text=str(eid))


def _install_circuitpython_mocks(mock_session):
    # board
    board_mod = types.ModuleType("board")
    for pin in ("D6", "D9", "D10", "D12", "D13", "D14", "SCL", "SDA"):
        setattr(board_mod, pin, pin)
    board_mod.SPI = lambda: object()
    sys.modules["board"] = board_mod

    # rtc
    rtc_mod = types.ModuleType("rtc")

    class _FakeRTC:
        datetime = None

    rtc_mod.RTC = _FakeRTC
    sys.modules["rtc"] = rtc_mod

    # adafruit_ticks
    ticks_mod = types.ModuleType("adafruit_ticks")
    ticks_mod.ticks_ms = lambda: 1000
    ticks_mod.ticks_diff = lambda a, b: a - b
    sys.modules["adafruit_ticks"] = ticks_mod

    # displayio / terminalio / adafruit_display_text / adafruit_display_shapes / adafruit_st7789
    displayio_mod = types.ModuleType("displayio")
    displayio_mod.release_displays = lambda: None

    class _Group(list):
        hidden = False

    class _FourWire:
        def __init__(self, *a, **kw):
            pass

    displayio_mod.Group = _Group
    displayio_mod.FourWire = _FourWire
    sys.modules["displayio"] = displayio_mod

    term_mod = types.ModuleType("terminalio")
    term_mod.FONT = object()
    sys.modules["terminalio"] = term_mod

    adt_mod = types.ModuleType("adafruit_display_text")
    label_mod = types.ModuleType("adafruit_display_text.label")

    class _Label:
        def __init__(self, font, text="", color=0, scale=1, x=0, y=0):
            self.text = text
            self.color = color
            self.scale = scale
            self.x = x
            self.y = y

    label_mod.Label = _Label
    adt_mod.label = label_mod
    sys.modules["adafruit_display_text"] = adt_mod
    sys.modules["adafruit_display_text.label"] = label_mod

    ads_mod = types.ModuleType("adafruit_display_shapes")
    rect_mod = types.ModuleType("adafruit_display_shapes.rect")

    class _Rect:
        def __init__(self, x, y, w, h, fill=0):
            self.fill = fill

    rect_mod.Rect = _Rect
    ads_mod.rect = rect_mod
    sys.modules["adafruit_display_shapes"] = ads_mod
    sys.modules["adafruit_display_shapes.rect"] = rect_mod

    st_mod = types.ModuleType("adafruit_st7789")

    class _ST7789:
        def __init__(self, *a, **kw):
            self.root_group = None

    st_mod.ST7789 = _ST7789
    sys.modules["adafruit_st7789"] = st_mod

    # wifi_manager
    wm_mod = types.ModuleType("wifi_manager")

    class _FakeWifiManager:
        def __init__(self, auto_connect=False):
            self.connected = False
            self.ip_address = "192.168.1.50"
            self.signal_strength = -55
            self.utc_time = (2026, 12, 6, 12, 0, 0, 0, 0, 0)
            self.requests = mock_session

        def connect(self):
            self.connected = True
            return True

    wm_mod.WifiManager = _FakeWifiManager
    sys.modules["wifi_manager"] = wm_mod

    # espnow_manager
    en_mod = types.ModuleType("espnow_manager")

    class _FakeESPNowManager:
        REQUEST_MESSAGE = "REQ"
        PAIR_TIMEOUT_SEC = 10
        paired_sensors = []
        _channel = 6

        def mac_to_str(self, mac):
            if isinstance(mac, (bytes, bytearray)):
                return ":".join(f"{b:02x}" for b in mac)
            return str(mac)

    en_mod.ESPNowManager = _FakeESPNowManager
    sys.modules["espnow_manager"] = en_mod

    # IFTTT
    ifttt_mod = types.ModuleType("IFTTT")

    class _FakeIFTTT:
        VALID_ALERT_TYPES = ("tvoc", "eco2", "particles")

        def __init__(self, session=None):
            pass

        def trigger_push(self, alert_type, message):
            return True

    ifttt_mod.IFTTT = _FakeIFTTT
    sys.modules["IFTTT"] = ifttt_mod


def run_tests():
    os.environ["THINGSPEAK_CHANNEL_ID"] = "3564817"
    os.environ["THINGSPEAK_READ_API_KEY"] = "READ_KEY"
    os.environ["THINGSPEAK_WRITE_API_KEY"] = "WRITE_KEY"
    os.environ["CIRCUITPY_WIFI_SSID"] = "TestWiFi"

    mock_session = _MockSession()
    _install_circuitpython_mocks(mock_session)

    # Import real UI_Hub, ThingSpeak, and code_ui_hub
    import UI_Hub
    import code_ui_hub

    print("=== 1. Sensor Data Parsing (normalize_sensor_data) ===")
    canonical_payload = {
        "type": "data",
        "temp_f": 71.25,
        "humidity": 44.1,
        "tvoc": 85.0,
        "eco2": 620.0,
        "aqi": 2,
        "pm1_0": 3.5,
        "pm2_5": 7.2,
        "pm10_0": 12.8,
    }
    parsed = UI_Hub.normalize_sensor_data(canonical_payload)
    assert parsed["temp_f"] == 71.25
    assert parsed["humidity"] == 44.1
    assert parsed["tvoc"] == 85.0
    assert parsed["eco2"] == 620.0
    assert parsed["aqi"] == 2
    assert parsed["pm1_0"] == 3.5
    assert parsed["pm2_5"] == 7.2
    assert parsed["pm10_0"] == 12.8
    assert parsed["room"] is None

    legacy_payload = {
        "Temp (F)": 73.0,
        "Humidity (%RH)": 50.0,
        "TVOC (ppb)": 120,
        "eCO2 (ppm)": 700,
        "AQI": 2,
        "PM 1.0 (ug/m3)": 4.0,
        "PM 2.5 (ug/m3)": 8.0,
        "PM 10 (ug/m3)": 15.0,
        "name": "Study",
    }
    parsed_legacy = UI_Hub.normalize_sensor_data(legacy_payload)
    assert parsed_legacy["tvoc"] == 120
    assert parsed_legacy["pm2_5"] == 8.0
    assert parsed_legacy["room"] == "Study"
    assert UI_Hub.normalize_sensor_data(None) == {}
    assert UI_Hub.normalize_sensor_data("bad") == {}
    print("  [PASS] Canonical, legacy, and invalid payloads parsed correctly.")

    print("=== 2. ThingSpeak Channel Field Mapping ===")
    assert code_ui_hub.thingspeak.fields.get("name") == "1", f"Got {code_ui_hub.thingspeak.fields}"
    assert code_ui_hub.thingspeak._resolve_field_key("name") == "field1"
    # Verify ThingSpeak.write_fields rejects a raw Python list (must be JSON string)
    try:
        code_ui_hub.thingspeak.write_fields({"name": ["aa:bb:cc:dd:ee:01", "Room 1"]})
        raise AssertionError("Expected TypeError for raw list value")
    except TypeError:
        pass
    print("  [PASS] 'name' resolves to field1 and raw list is rejected with TypeError.")

    print("=== 3. End-to-End: Named Sensor -> UI_Hub -> push_to_thingspeak ===")
    mac1_bytes = bytes.fromhex("28372f8cb7e8")
    code_ui_hub.ui_hub.update_sensor(mac1_bytes, canonical_payload, room_name="Living Room")
    mock_session.posts.clear()

    ok = code_ui_hub.push_to_thingspeak(mac1_bytes, canonical_payload)
    assert ok is True
    assert len(mock_session.posts) == 1
    posted = mock_session.posts[-1]
    assert posted["url"] == "https://api.thingspeak.com/update"
    form = posted["data"]
    assert form["api_key"] == "WRITE_KEY"
    decoded_field1 = json.loads(form["field1"])
    assert decoded_field1 == ["28:37:2f:8c:b7:e8", "Living Room"], f"Unexpected field1: {form['field1']}"
    assert form["field2"] == "85.0"
    assert form["field3"] == "620.0"
    assert form["field4"] == "2"
    assert form["field5"] == "3.5"
    assert form["field6"] == "7.2"
    assert form["field7"] == "12.8"
    assert "71.25" not in form.values(), "temp_f should NOT be uploaded to ThingSpeak!"
    print(f"  [PASS] Posted form: {form}")

    print("=== 4. End-to-End: Default Room Name ('Room 2') ===")
    mac2_bytes = bytes.fromhex("aabbccddee02")
    code_ui_hub.ui_hub.update_sensor(mac2_bytes, canonical_payload)
    mock_session.posts.clear()

    ok = code_ui_hub.push_to_thingspeak(mac2_bytes, canonical_payload)
    assert ok is True
    form = mock_session.posts[-1]["data"]
    assert json.loads(form["field1"]) == ["aa:bb:cc:dd:ee:02", "Room 2"]
    print(f"  [PASS] Default room name uploaded: field1={form['field1']}")

    print("=== 5. End-to-End: Room Name from Sensor Payload ('Kitchen') ===")
    mac3_str = "11:22:33:44:55:66"
    payload_with_room = dict(canonical_payload, room="Kitchen")
    code_ui_hub.ui_hub.update_sensor(mac3_str, payload_with_room)
    mock_session.posts.clear()

    ok = code_ui_hub.push_to_thingspeak(mac3_str, payload_with_room)
    assert ok is True
    form = mock_session.posts[-1]["data"]
    assert json.loads(form["field1"]) == ["11:22:33:44:55:66", "Kitchen"]
    print(f"  [PASS] Payload room name uploaded: field1={form['field1']}")

    print("=== 6. Edge Case: Climate-Only Payload (No Fields 2-7) ===")
    mock_session.posts.clear()
    ok = code_ui_hub.push_to_thingspeak(mac1_bytes, {"temp_f": 72.0, "humidity": 45.0})
    assert ok is False
    assert len(mock_session.posts) == 0, "Should not push empty sensor reading row"
    print("  [PASS] Skipped upload when fields 2-7 are all missing.")

    print("=== 7. Edge Case: Partial Sensor Readings (Particles Only) ===")
    mock_session.posts.clear()
    partial = {"temp_f": 70.0, "tvoc": None, "eco2": None, "aqi": None, "pm1_0": 1.1, "pm2_5": 2.2, "pm10_0": 3.3}
    ok = code_ui_hub.push_to_thingspeak(mac1_bytes, partial)
    assert ok is True
    form = mock_session.posts[-1]["data"]
    assert json.loads(form["field1"]) == ["28:37:2f:8c:b7:e8", "Living Room"]
    assert "field2" not in form and "field3" not in form and "field4" not in form
    assert form["field5"] == "1.1" and form["field6"] == "2.2" and form["field7"] == "3.3"
    print(f"  [PASS] Partial reading uploaded cleanly: {form}")

    print("=== 8. Edge Case: ThingSpeak Rate Limit (entry_id=0) & Offline Wi-Fi ===")
    mock_session.force_entry_id = 0
    assert code_ui_hub.push_to_thingspeak(mac1_bytes, canonical_payload) is False
    mock_session.force_entry_id = None

    code_ui_hub.wifi_manager.connected = False
    mock_session.posts.clear()
    assert code_ui_hub.push_to_thingspeak(mac1_bytes, canonical_payload) is False
    assert len(mock_session.posts) == 0
    print("  [PASS] Rate limit and offline Wi-Fi handled cleanly.")

    print("\nALL END-TO-END TESTS PASSED!")


if __name__ == "__main__":
    run_tests()

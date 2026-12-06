"""
Display UI controller for the ESP32-S3 Indoor Air Quality (IAQ) Hub.

Drives a 320x240 ST7789 SPI TFT display using pre-allocated ``displayio`` groups
and labels (to avoid heap fragmentation on CircuitPython) with three views:
  1. Startup progress screen (Wi-Fi, NTP/ThingSpeak, and ESP-NOW pairing)
  2. Main Overview page (Page 0): overall color-coded IAQ across all sensors
     plus per-room color-coded summary rows
  3. Room Detail pages (Pages 1..N): full color-coded sensor cards per room

IAQ color-coding thresholds and scoring follow:
  - TVOC (5 stages): German Federal Environmental Agency (UBA 2007),
    Bundesgesundheitsblatt 50:990-1005 (DOI: 10.1007/s00103-007-0290-y)
  - eCO2, PM1.0, PM2.5, PM10, comfort ranges, and Indoor Air Quality Index
    (IAQI, 0-100): adapted from Atmotube's Indoor Air Quality Index
    (https://atmotube.com/blog/indoor-air-quality-index-iaqi) and
    Atmotube Indoor Air Quality Standards
    (https://atmotube.com/blog/standards-for-indoor-air-quality-iaq),
    which use piecewise linear interpolation based on the U.S. EPA's
    outdoor AQI breakpoint tables. The 0-100 scale is flipped upside down
    here so 0 represents clean air (Good) and 100 represents severely
    polluted air (Severe), matching the EPA AQI direction (lower = better).
"""

import time

_DISPLAY_IMPORT_ERROR = None
try:
    import board
    import displayio
    import terminalio
    from adafruit_display_text import label
    from adafruit_display_shapes.rect import Rect
    from adafruit_st7789 import ST7789

    try:
        from fourwire import FourWire
    except ImportError:
        from displayio import FourWire
except ImportError as err:
    # Allow importing pure IAQ scoring/classification helpers on CPython for tests
    _DISPLAY_IMPORT_ERROR = err
    board = None
    displayio = None
    terminalio = None
    label = None
    Rect = None
    ST7789 = None
    FourWire = None


# Default ESP32-S3 Feather GPIO assignments for the ST7789 SPI display.
# Note: Do NOT use board.D5 if reserved for a NeoPixel ring.
DEFAULT_CS_PIN = board.D6 if board is not None and hasattr(board, "D6") else None
DEFAULT_DC_PIN = board.D9 if board is not None and hasattr(board, "D9") else None
DEFAULT_RST_PIN = board.D10 if board is not None and hasattr(board, "D10") else None

# IAQ severity tiers (0 = unknown/no data, 1 = best, 5 = worst)
LEVEL_UNKNOWN = 0
LEVEL_GOOD = 1
LEVEL_MODERATE = 2
LEVEL_POOR = 3
LEVEL_VERY_POOR = 4
LEVEL_SEVERE = 5

# 24-bit RGB palette tuned for high legibility on ST7789 TFT panels
BG_COLOR = 0x0F172A
CARD_BG = 0x1E293B
TRACK_BG = 0x0B1120
BADGE_BG = 0x334155
TEXT_PRIMARY = 0xF8FAFC
TEXT_MUTED = 0x94A3B8
TEXT_DARK = 0x0F172A
ACCENT_BLUE = 0x2563EB

# (bar_fill_color, text_color, full_label, short_label, action_advice)
LEVEL_STYLES = {
    LEVEL_UNKNOWN: (0x334155, 0xCBD5E1, "NO DATA", "N/A", "Waiting for sensor readings..."),
    LEVEL_GOOD: (0x16A34A, 0xFFFFFF, "GOOD", "GOOD", "Air is clean - no action needed"),
    LEVEL_MODERATE: (0xEAB308, 0x0F172A, "MODERATE", "MOD", "Acceptable - consider airing out"),
    LEVEL_POOR: (0xEA580C, 0xFFFFFF, "POOR", "POOR", "Ventilate room - open a window"),
    LEVEL_VERY_POOR: (0xDC2626, 0xFFFFFF, "VERY POOR", "BAD", "Open window & turn on fan!"),
    LEVEL_SEVERE: (0x9333EA, 0xFFFFFF, "SEVERE", "SEV", "Unhealthy! Ventilate immediately"),
}

# Boot step badge styles
STEP_STYLES = {
    "pending": (0x334155, 0xCBD5E1, "WAIT"),
    "active": (0x2563EB, 0xFFFFFF, "BUSY"),
    "ok": (0x16A34A, 0xFFFFFF, "DONE"),
    "warn": (0xEAB308, 0x0F172A, "WARN"),
    "error": (0xDC2626, 0xFFFFFF, "FAIL"),
}


def normalize_mac(mac) -> str:
    """Normalize a MAC address (bytes or str) to lowercase colon-separated hex."""
    if isinstance(mac, (bytes, bytearray)):
        return ":".join(f"{b:02x}" for b in mac)
    cleaned = str(mac).strip().replace(":", "").replace("-", "").replace(" ", "").lower()
    if len(cleaned) == 12:
        return ":".join(cleaned[i : i + 2] for i in range(0, 12, 2))
    return str(mac).strip().lower()


def _band_classify(value, thresholds) -> int:
    """Classify a numeric value against 4 ascending upper bounds into levels 1..5."""
    if value is None:
        return LEVEL_UNKNOWN
    try:
        v = float(value)
    except (TypeError, ValueError):
        return LEVEL_UNKNOWN

    t1, t2, t3, t4 = thresholds
    if v <= t1:
        return LEVEL_GOOD
    if v <= t2:
        return LEVEL_MODERATE
    if v <= t3:
        return LEVEL_POOR
    if v <= t4:
        return LEVEL_VERY_POOR
    return LEVEL_SEVERE


def _band_score(value, bounds) -> int | None:
    """
    Map a pollutant value to an inverted Atmotube-style 0-100 Indoor Air
    Quality Index (IAQI), where 0 is cleanest and 100 is most severe:
      Level 1 (Good):        0 - 20
      Level 2 (Moderate):   21 - 40
      Level 3 (Poor):       41 - 60
      Level 4 (Very Poor):  61 - 80
      Level 5 (Severe):     81 - 100

    Origin: Atmotube's Indoor Air Quality Index (IAQI)
    (https://atmotube.com/blog/indoor-air-quality-index-iaqi) adapts the
    U.S. EPA's outdoor AQI breakpoint tables and linear interpolation formula
    to indoor pollutants on a 0-100 scale (originally 100 = Good, 0 = Severe).
    This helper flips that scale upside down so 0 = Good and 100 = Severe,
    aligning the numeric direction with the EPA outdoor AQI scale.

    ``bounds`` is ``(b0, b1, b2, b3, b4, b5)`` where ``b0`` is clean baseline
    (score 0) and ``b5`` is the severe cap (score 100).
    """
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None

    b0, b1, b2, b3, b4, b5 = bounds
    if v <= b0:
        return 0
    if v <= b1:
        frac = (v - b0) / max(b1 - b0, 1e-6)
        return int(round(frac * 20))
    if v <= b2:
        frac = (v - b1) / max(b2 - b1, 1e-6)
        return int(round(21 + frac * 19))
    if v <= b3:
        frac = (v - b2) / max(b3 - b2, 1e-6)
        return int(round(41 + frac * 19))
    if v <= b4:
        frac = (v - b3) / max(b4 - b3, 1e-6)
        return int(round(61 + frac * 19))
    frac = min((v - b4) / max(b5 - b4, 1e-6), 1.0)
    return int(round(81 + frac * 19))


def classify_tvoc(tvoc_ppb) -> int:
    """
    Classify TVOC (ppb) using German UBA 2007 5-stage hygienic guide values
    (DOI: 10.1007/s00103-007-0290-y, converted to ppb as used by ENS160):
      <= 65 ppb   (< 0.3 mg/m3)    -> Level 1 (Good)
      <= 220 ppb  (0.3-1.0 mg/m3)  -> Level 2 (Moderate)
      <= 660 ppb  (1.0-3.0 mg/m3)  -> Level 3 (Poor)
      <= 2200 ppb (3.0-10.0 mg/m3) -> Level 4 (Very Poor)
      > 2200 ppb  (> 10.0 mg/m3)   -> Level 5 (Severe)
    """
    return _band_classify(tvoc_ppb, (65.0, 220.0, 660.0, 2200.0))


def classify_eco2(eco2_ppm) -> int:
    """
    Classify eCO2 (ppm) per Atmotube IAQ standards:
      < 600 ppm   -> Level 1 (Good)
      < 1000 ppm  -> Level 2 (Moderate)
      < 1500 ppm  -> Level 3 (Poor)
      < 2500 ppm  -> Level 4 (Very Poor)
      >= 2500 ppm -> Level 5 (Severe)
    """
    return _band_classify(eco2_ppm, (599.0, 999.0, 1499.0, 2499.0))


def classify_pm1(pm1_ug) -> int:
    """Classify PM1.0 (ug/m3) per Atmotube IAQ standards (14 / 34 / 61 / 95)."""
    return _band_classify(pm1_ug, (14.0, 34.0, 61.0, 95.0))


def classify_pm25(pm25_ug) -> int:
    """Classify PM2.5 (ug/m3) per Atmotube IAQ standards (20 / 50 / 90 / 140)."""
    return _band_classify(pm25_ug, (20.0, 50.0, 90.0, 140.0))


def classify_pm10(pm10_ug) -> int:
    """Classify PM10 (ug/m3) per Atmotube IAQ standards (30 / 75 / 125 / 200)."""
    return _band_classify(pm10_ug, (30.0, 75.0, 125.0, 200.0))


def classify_humidity(rh) -> int:
    """Classify relative humidity (%RH) against indoor comfort bands."""
    if rh is None:
        return LEVEL_UNKNOWN
    try:
        v = float(rh)
    except (TypeError, ValueError):
        return LEVEL_UNKNOWN
    if 30.0 <= v <= 50.0:
        return LEVEL_GOOD
    if 25.0 <= v <= 60.0:
        return LEVEL_MODERATE
    if 20.0 <= v <= 70.0:
        return LEVEL_POOR
    if 15.0 <= v <= 80.0:
        return LEVEL_VERY_POOR
    return LEVEL_SEVERE


def classify_temp_f(temp_f) -> int:
    """Classify indoor ambient temperature (F) against comfort bands."""
    if temp_f is None:
        return LEVEL_UNKNOWN
    try:
        v = float(temp_f)
    except (TypeError, ValueError):
        return LEVEL_UNKNOWN
    if 66.0 <= v <= 74.0:
        return LEVEL_GOOD
    if 62.0 <= v <= 78.0:
        return LEVEL_MODERATE
    if 55.0 <= v <= 84.0:
        return LEVEL_POOR
    if 45.0 <= v <= 90.0:
        return LEVEL_VERY_POOR
    return LEVEL_SEVERE


def normalize_sensor_data(raw: dict | None) -> dict:
    """
    Normalize incoming sensor payloads from ``code_sensor_node.py`` (or legacy
    dashboard keys) into a canonical dict of float/int/None readings.
    """
    if not isinstance(raw, dict):
        return {}

    def _pick(*keys):
        for k in keys:
            if k in raw and raw[k] is not None:
                return raw[k]
        return None

    return {
        "temp_f": _pick("temp_f", "Temp (F)"),
        "humidity": _pick("humidity", "Humidity (%RH)"),
        "tvoc": _pick("tvoc", "TVOC (ppb)"),
        "eco2": _pick("eco2", "eCO2 (ppm)"),
        "aqi": _pick("aqi", "AQI"),
        "pm1_0": _pick("pm1_0", "PM 1.0 (ug/m3)"),
        "pm2_5": _pick("pm2_5", "PM 2.5 (ug/m3)"),
        "pm10_0": _pick("pm10_0", "PM 10 (ug/m3)"),
        "room": _pick("room", "location", "name"),
    }


def evaluate_sensor_iaq(data: dict) -> tuple[int, int | None, str | None]:
    """
    Evaluate a normalized sensor payload and return ``(level, score, driver)``.

    The worst active pollutant (TVOC, eCO2, PM2.5, PM10, PM1.0) determines the
    overall severity level and inverted 0-100 IAQI score (0 = Good, 100 = Severe)
    so a single pollutant spike is never masked by averaging. Falls back to
    ENS160 ``aqi`` (1-5) if raw pollutant readings are absent.
    """
    checks = (
        ("TVOC", data.get("tvoc"), classify_tvoc, (0.0, 65.0, 220.0, 660.0, 2200.0, 5500.0)),
        ("eCO2", data.get("eco2"), classify_eco2, (400.0, 599.0, 999.0, 1499.0, 2499.0, 4000.0)),
        ("PM2.5", data.get("pm2_5"), classify_pm25, (0.0, 20.0, 50.0, 90.0, 140.0, 250.0)),
        ("PM10", data.get("pm10_0"), classify_pm10, (0.0, 30.0, 75.0, 125.0, 200.0, 300.0)),
        ("PM1.0", data.get("pm1_0"), classify_pm1, (0.0, 14.0, 34.0, 61.0, 95.0, 150.0)),
    )

    worst_level = LEVEL_UNKNOWN
    worst_score = None
    worst_driver = None

    for name, val, classifier, bounds in checks:
        lvl = classifier(val)
        if lvl == LEVEL_UNKNOWN:
            continue
        score = _band_score(val, bounds)
        if lvl > worst_level or (lvl == worst_level and score is not None and (worst_score is None or score > worst_score)):
            worst_level = lvl
            worst_score = score
            worst_driver = name

    if worst_level == LEVEL_UNKNOWN:
        "Sensor values are missing, use ENS160's 1–5 aqi directly if available"
        aqi = data.get("aqi")
        if isinstance(aqi, (int, float)) and 1 <= int(aqi) <= 5:
            worst_level = int(aqi)
            worst_score = {1: 10, 2: 30, 3: 50, 4: 70, 5: 90}[worst_level]
            worst_driver = "AQI"

    return worst_level, worst_score, worst_driver


def _fmt_num(val, decimals=1, max_val_int=100.0) -> str:
    """Format a sensor reading concisely to fit inside a 98px metric card bar."""
    if val is None:
        return "--"
    try:
        v = float(val)
    except (TypeError, ValueError):
        return "--"
    if abs(v) >= 10000.0:
        return f"{v / 1000.0:.1f}k"
    if decimals == 0 or abs(v) >= max_val_int:
        return f"{v:.0f}"
    return f"{v:.{decimals}f}"


def _truncate(text: str, max_len: int) -> str:
    """Truncate ``text`` cleanly to ``max_len`` characters."""
    if len(text) <= max_len:
        return text
    if max_len <= 2:
        return text[:max_len]
    return text[: max_len - 2] + ".."


class UI_Hub:
    """
    Holds display UI state and renders all views on a 320x240 ST7789 display.

    Pages:
      - Startup mode (shown during boot until ``finish_startup()`` is called)
      - Page 0: Main Overview (overall IAQ across all sensors + room summary)
      - Pages 1..N: Individual room detailed color-coded sensor cards
    """

    WIDTH = 320
    HEIGHT = 240
    MAX_OVERVIEW_ROWS = 4
    PROGRESS_SEGMENTS = 10

    def __init__(
        self,
        spi_bus=None,
        cs=None,
        dc=None,
        rst=None,
        rotation=90,
        room_names=None,
        display=None,
    ):
        """
        Initialize the ST7789 display and pre-allocate all UI views.

        Args:
            spi_bus: Configured SPI bus (defaults to ``board.SPI()``).
            cs: Chip-select GPIO pin (defaults to ``DEFAULT_CS_PIN`` / ``board.D6``).
            dc: Data/command GPIO pin (defaults to ``DEFAULT_DC_PIN`` / ``board.D9``).
            rst: Reset GPIO pin (defaults to ``DEFAULT_RST_PIN`` / ``board.D10``).
            rotation: Screen rotation in degrees (default: 90 for 320x240 landscape).
            room_names: Optional dict mapping sensor MAC strings to room names.
            display: Optional pre-initialized display object (useful for tests or
                custom bus setups; skips ``FourWire``/``ST7789`` creation).
        """
        if display is not None:
            self.display = display
        else:
            if board is None or displayio is None or ST7789 is None:
                detail = f": {_DISPLAY_IMPORT_ERROR}" if _DISPLAY_IMPORT_ERROR else ""
                raise ImportError(f"Missing display library{detail}")
            displayio.release_displays()
            spi = spi_bus if spi_bus is not None else board.SPI()
            cs_pin = cs if cs is not None else DEFAULT_CS_PIN
            dc_pin = dc if dc is not None else DEFAULT_DC_PIN
            rst_pin = rst if rst is not None else DEFAULT_RST_PIN
            display_bus = FourWire(spi, command=dc_pin, chip_select=cs_pin, reset=rst_pin)
            self.display = ST7789(display_bus, width=self.WIDTH, height=self.HEIGHT, rotation=rotation)

        # UI state
        self._mode = "startup"  # "startup", "overview", or "detail"
        self._page = 0          # 0 = overview, 1..N = room detail pages
        self._is_polling = False
        self._poll_status_text = None

        # Sensor registry: ordered list of normalized MACs + per-sensor state dict
        self._room_name_map = {}
        if room_names:
            for mac, name in room_names.items():
                self._room_name_map[normalize_mac(mac)] = str(name)
        self._sensor_order = []
        self._sensors = {}

        # Pre-allocate all 3 displayio view groups once to prevent MemoryError
        self._startup_group = self._build_startup_view()
        self._overview_group = self._build_overview_view()
        self._detail_group = self._build_detail_view()

        # Start on the boot progress view
        self.display.root_group = self._startup_group

    # ------------------------------------------------------------------
    # Pre-allocated displayio View Builders
    # ------------------------------------------------------------------

    def _build_startup_view(self):
        """Allocate the startup progress screen (Wi-Fi, Cloud/RTC, ESP-NOW)."""
        g = displayio.Group()
        g.append(Rect(0, 0, self.WIDTH, self.HEIGHT, fill=BG_COLOR))

        # Top header
        g.append(Rect(0, 0, self.WIDTH, 34, fill=CARD_BG))
        g.append(label.Label(terminalio.FONT, text="IAQ MONITOR HUB", color=TEXT_PRIMARY, scale=2, x=10, y=17))
        g.append(label.Label(terminalio.FONT, text="SETUP", color=TEXT_MUTED, scale=1, x=278, y=17))

        # Step 1: Wi-Fi
        self._wifi_step = self._make_startup_step(g, y=44, h=46, title="1. WI-FI NETWORK")
        # Step 2: NTP / ThingSpeak
        self._cloud_step = self._make_startup_step(g, y=98, h=46, title="2. NTP & THINGSPEAK")
        # Step 3: ESP-NOW Pairing (taller card with segmented progress bar)
        self._espnow_step = self._make_startup_step(g, y=152, h=62, title="3. ESP-NOW PAIRING")

        # 10-segment progress bar inside ESP-NOW card (zero reallocation updates)
        g.append(Rect(24, 196, 276, 10, fill=TRACK_BG))
        self._progress_segs = []
        seg_w = 24
        seg_gap = 4
        for i in range(self.PROGRESS_SEGMENTS):
            seg = Rect(26 + i * (seg_w + seg_gap), 198, seg_w, 6, fill=BADGE_BG)
            g.append(seg)
            self._progress_segs.append(seg)

        # Bottom footer
        self._startup_footer = label.Label(
            terminalio.FONT, text="Starting up...", color=TEXT_MUTED, scale=1, x=10, y=228
        )
        g.append(self._startup_footer)
        return g

    def _make_startup_step(self, group, y, h, title):
        """Create a startup step card with accent strip, status badge, and detail line."""
        group.append(Rect(10, y, 300, h, fill=CARD_BG))
        accent = Rect(10, y, 6, h, fill=BADGE_BG)
        group.append(accent)
        group.append(label.Label(terminalio.FONT, text=title, color=TEXT_PRIMARY, scale=1, x=24, y=y + 13))

        badge_rect = Rect(250, y + 6, 52, 16, fill=BADGE_BG)
        group.append(badge_rect)
        badge_lbl = label.Label(terminalio.FONT, text="WAIT", color=0xCBD5E1, scale=1, x=264, y=y + 14)
        group.append(badge_lbl)

        detail_lbl = label.Label(terminalio.FONT, text="Pending...", color=TEXT_MUTED, scale=1, x=24, y=y + 32)
        group.append(detail_lbl)
        return {
            "accent": accent,
            "badge_rect": badge_rect,
            "badge_lbl": badge_lbl,
            "detail_lbl": detail_lbl,
        }

    def _build_overview_view(self):
        """Allocate Page 0: Overall home IAQ banner + up to 4 room summary rows."""
        g = displayio.Group()
        g.append(Rect(0, 0, self.WIDTH, self.HEIGHT, fill=BG_COLOR))

        # Top header bar
        g.append(Rect(0, 0, self.WIDTH, 28, fill=CARD_BG))
        g.append(label.Label(terminalio.FONT, text="HOME IAQ", color=TEXT_PRIMARY, scale=2, x=8, y=14))
        self._ov_status_lbl = label.Label(
            terminalio.FONT, text="0/0 ONLINE", color=TEXT_MUTED, scale=1, x=130, y=14
        )
        g.append(self._ov_status_lbl)

        g.append(Rect(264, 5, 48, 18, fill=BADGE_BG))
        self._ov_page_lbl = label.Label(
            terminalio.FONT, text="1/1", color=TEXT_PRIMARY, scale=1, x=276, y=14
        )
        g.append(self._ov_page_lbl)

        # Overall IAQ color-coded hero banner
        self._ov_banner_rect = Rect(6, 33, 308, 56, fill=LEVEL_STYLES[LEVEL_UNKNOWN][0])
        g.append(self._ov_banner_rect)

        self._ov_banner_kicker = label.Label(
            terminalio.FONT, text="OVERALL AIR QUALITY", color=0xCBD5E1, scale=1, x=14, y=43
        )
        self._ov_banner_rating = label.Label(
            terminalio.FONT, text="NO DATA", color=0xCBD5E1, scale=2, x=14, y=61
        )
        self._ov_banner_advice = label.Label(
            terminalio.FONT, text="Waiting for sensor readings...", color=0xCBD5E1, scale=1, x=14, y=79
        )
        g.append(self._ov_banner_kicker)
        g.append(self._ov_banner_rating)
        g.append(self._ov_banner_advice)

        # Right-side numeric score box inside the hero banner
        g.append(Rect(244, 39, 62, 44, fill=BG_COLOR))
        self._ov_score_val = label.Label(
            terminalio.FONT, text="--", color=TEXT_PRIMARY, scale=2, x=258, y=55
        )
        self._ov_score_lbl = label.Label(
            terminalio.FONT, text="IAQ/100", color=TEXT_MUTED, scale=1, x=254, y=74
        )
        g.append(self._ov_score_val)
        g.append(self._ov_score_lbl)

        # Pre-allocated room summary rows (4 rows visible at once)
        self._ov_empty_lbl = label.Label(
            terminalio.FONT, text="No sensors paired yet...", color=TEXT_MUTED, scale=1, x=88, y=150
        )
        g.append(self._ov_empty_lbl)

        self._ov_rows = []
        for idx in range(self.MAX_OVERVIEW_ROWS):
            ry = 95 + idx * 31
            rg = displayio.Group()
            rg.append(Rect(6, ry, 308, 28, fill=CARD_BG))
            strip = Rect(6, ry, 6, 28, fill=BADGE_BG)
            rg.append(strip)
            name_lbl = label.Label(terminalio.FONT, text="", color=TEXT_PRIMARY, scale=1, x=16, y=ry + 9)
            metrics_lbl = label.Label(terminalio.FONT, text="", color=TEXT_MUTED, scale=1, x=16, y=ry + 21)
            rg.append(name_lbl)
            rg.append(metrics_lbl)

            pill_rect = Rect(242, ry + 4, 66, 20, fill=BADGE_BG)
            pill_lbl = label.Label(terminalio.FONT, text="--", color=TEXT_PRIMARY, scale=1, x=248, y=ry + 14)
            rg.append(pill_rect)
            rg.append(pill_lbl)

            rg.hidden = True
            g.append(rg)
            self._ov_rows.append(
                {
                    "group": rg,
                    "strip": strip,
                    "name": name_lbl,
                    "metrics": metrics_lbl,
                    "pill_rect": pill_rect,
                    "pill_lbl": pill_lbl,
                }
            )

        # Bottom footer bar
        g.append(Rect(0, 222, self.WIDTH, 18, fill=CARD_BG))
        self._ov_footer_lbl = label.Label(
            terminalio.FONT, text="Turn: Rooms  |  Press: Refresh", color=TEXT_MUTED, scale=1, x=8, y=231
        )
        g.append(self._ov_footer_lbl)
        return g

    def _build_detail_view(self):
        """Allocate Pages 1..N: Single room header, banner, and 6 color-coded cards."""
        g = displayio.Group()
        g.append(Rect(0, 0, self.WIDTH, self.HEIGHT, fill=BG_COLOR))

        # Top header
        g.append(Rect(0, 0, self.WIDTH, 28, fill=CARD_BG))
        self._dt_room_lbl = label.Label(
            terminalio.FONT, text="ROOM 1", color=TEXT_PRIMARY, scale=2, x=8, y=14
        )
        self._dt_status_lbl = label.Label(
            terminalio.FONT, text="ONLINE", color=TEXT_MUTED, scale=1, x=196, y=14
        )
        g.append(self._dt_room_lbl)
        g.append(self._dt_status_lbl)

        g.append(Rect(264, 5, 48, 18, fill=BADGE_BG))
        self._dt_page_lbl = label.Label(
            terminalio.FONT, text="2/2", color=TEXT_PRIMARY, scale=1, x=276, y=14
        )
        g.append(self._dt_page_lbl)

        # Room overall IAQ banner
        self._dt_banner_rect = Rect(6, 32, 308, 36, fill=LEVEL_STYLES[LEVEL_UNKNOWN][0])
        g.append(self._dt_banner_rect)
        self._dt_banner_title = label.Label(
            terminalio.FONT, text="IAQ: NO DATA", color=0xCBD5E1, scale=1, x=14, y=43
        )
        self._dt_banner_advice = label.Label(
            terminalio.FONT, text="Waiting for sensor readings...", color=0xCBD5E1, scale=1, x=14, y=58
        )
        g.append(self._dt_banner_title)
        g.append(self._dt_banner_advice)

        # 3x2 grid of color-coded metric cards (98x69 px each)
        card_specs = (
            ("tvoc", "TVOC (ppb)", 6, 73),
            ("eco2", "eCO2 (ppm)", 111, 73),
            ("pm2_5", "PM2.5 ug/m3", 216, 73),
            ("pm10_0", "PM10 ug/m3", 6, 148),
            ("temp_f", "TEMP (F)", 111, 148),
            ("humidity", "HUMID (%RH)", 216, 148),
        )
        self._dt_cards = {}
        for key, title, cx, cy in card_specs:
            self._dt_cards[key] = self._make_metric_card(g, cx, cy, title)

        # Bottom footer bar
        g.append(Rect(0, 222, self.WIDTH, 18, fill=CARD_BG))
        self._dt_footer_left = label.Label(
            terminalio.FONT, text="PM1: --  |  ID: --", color=TEXT_MUTED, scale=1, x=8, y=231
        )
        self._dt_footer_right = label.Label(
            terminalio.FONT, text="Press: Poll", color=TEXT_MUTED, scale=1, x=246, y=231
        )
        g.append(self._dt_footer_left)
        g.append(self._dt_footer_right)
        return g

    def _make_metric_card(self, group, x, y, title):
        """Create a 98x69 metric card with a color-coded bar behind the value."""
        group.append(Rect(x, y, 98, 69, fill=CARD_BG))
        group.append(label.Label(terminalio.FONT, text=title, color=TEXT_MUTED, scale=1, x=x + 6, y=y + 10))
        bar = Rect(x + 5, y + 20, 88, 30, fill=LEVEL_STYLES[LEVEL_UNKNOWN][0])
        group.append(bar)
        val_lbl = label.Label(
            terminalio.FONT, text="--", color=LEVEL_STYLES[LEVEL_UNKNOWN][1], scale=2, x=x + 10, y=y + 35
        )
        group.append(val_lbl)
        lvl_lbl = label.Label(
            terminalio.FONT, text="NO DATA", color=TEXT_MUTED, scale=1, x=x + 6, y=y + 59
        )
        group.append(lvl_lbl)
        return {"bar": bar, "val": val_lbl, "lvl": lvl_lbl}

    # ------------------------------------------------------------------
    # Startup Progress API
    # ------------------------------------------------------------------

    def show_startup(self):
        """Switch the display to the boot/startup progress screen."""
        self._mode = "startup"
        self.display.root_group = self._startup_group

    def _update_step_card(self, step_widgets, state: str, detail: str):
        fill, txt_color, badge_text = STEP_STYLES.get(state, STEP_STYLES["pending"])
        step_widgets["accent"].fill = fill
        step_widgets["badge_rect"].fill = fill
        step_widgets["badge_lbl"].color = txt_color
        step_widgets["badge_lbl"].text = badge_text
        step_widgets["detail_lbl"].text = _truncate(str(detail), 44)

    def set_wifi_status(self, state: str, detail: str = ""):
        """Update the Wi-Fi boot step (``state``: pending/active/ok/warn/error)."""
        self._update_step_card(self._wifi_step, state, detail)

    def set_cloud_status(self, state: str, detail: str = ""):
        """Update the NTP & ThingSpeak boot step."""
        self._update_step_card(self._cloud_step, state, detail)

    def set_espnow_status(
        self,
        paired_count: int,
        expected_count: int,
        state: str = "active",
        detail: str = "",
    ):
        """Update the ESP-NOW pairing step text and 10-segment progress bar."""
        if not detail:
            if expected_count > 0:
                detail = f"Paired {paired_count} / {expected_count} sensors"
            else:
                detail = "No configured sensors found"
        self._update_step_card(self._espnow_step, state, detail)

        # Update segmented progress bar
        if expected_count > 0:
            ratio = min(max(paired_count / expected_count, 0.0), 1.0)
            filled = int(round(ratio * self.PROGRESS_SEGMENTS))
        else:
            filled = self.PROGRESS_SEGMENTS if state == "ok" else 0

        seg_color = STEP_STYLES.get(state, STEP_STYLES["active"])[0]
        for i, seg in enumerate(self._progress_segs):
            seg.fill = seg_color if i < filled else BADGE_BG

    def set_startup_footer(self, text: str):
        """Set the footer status message on the startup screen."""
        self._startup_footer.text = _truncate(str(text), 50)

    def finish_startup(self):
        """Transition from the startup screen to the Main Overview (Page 0)."""
        self._page = 0
        self._mode = "overview"
        self.display.root_group = self._overview_group
        self._render_overview()

    # ------------------------------------------------------------------
    # Sensor Registry & Data Updates
    # ------------------------------------------------------------------

    def register_sensors(self, macs, room_names=None):
        """
        Pre-register expected sensor MAC addresses so room pages exist in a
        consistent order even before the first reading arrives.
        """
        if room_names:
            for mac, name in room_names.items():
                self._room_name_map[normalize_mac(mac)] = str(name)

        for mac in macs:
            self._ensure_sensor(mac)

        if self._mode != "startup":
            self.refresh()

    def _ensure_sensor(self, mac, room_name=None) -> dict:
        mac_key = normalize_mac(mac)
        if mac_key not in self._sensors:
            default_name = f"Room {len(self._sensor_order) + 1}"
            resolved_name = room_name or self._room_name_map.get(mac_key) or default_name
            self._sensor_order.append(mac_key)
            self._sensors[mac_key] = {
                "mac": mac_key,
                "name": str(resolved_name),
                "online": False,
                "data": {},
                "level": LEVEL_UNKNOWN,
                "score": None,
                "driver": None,
                "last_updated": None,
            }
        elif room_name:
            self._sensors[mac_key]["name"] = str(room_name)
        return self._sensors[mac_key]

    def set_sensor_online(self, mac, online: bool):
        """Mark a sensor as online or offline and refresh the active page."""
        entry = self._ensure_sensor(mac)
        changed = entry["online"] != bool(online)
        entry["online"] = bool(online)
        if changed and self._mode != "startup":
            self.refresh()

    def get_room_name(self, mac) -> str:
        """Return the display room name for ``mac`` (registering a default if unseen)."""
        return self._ensure_sensor(mac)["name"]

    def update_sensor(self, mac, raw_data: dict, room_name=None):
        """
        Store a new reading from a sensor node, recompute IAQ classifications,
        and update the active display view if needed.
        """
        norm = normalize_sensor_data(raw_data)
        detected_room = room_name or norm.get("room")
        entry = self._ensure_sensor(mac, room_name=detected_room)

        level, score, driver = evaluate_sensor_iaq(norm)
        entry["data"] = norm
        entry["level"] = level
        entry["score"] = score
        entry["driver"] = driver
        entry["online"] = True
        entry["last_updated"] = time.monotonic()

        if self._mode == "overview":
            self._render_overview()
        elif self._mode == "detail":
            if self.current_sensor_mac == entry["mac"]:
                self._render_detail()

    def set_polling_status(self, is_polling: bool, detail: str | None = None):
        """Show or clear an active polling/refresh indicator in the header."""
        self._is_polling = bool(is_polling)
        self._poll_status_text = detail
        if self._mode == "overview":
            self._render_overview_status()
        elif self._mode == "detail":
            self._render_detail_status()

    # ------------------------------------------------------------------
    # Page Navigation (Rotary Encoder)
    # ------------------------------------------------------------------

    @property
    def page_count(self) -> int:
        """Total number of dashboard pages: 1 (Overview) + number of rooms."""
        return 1 + len(self._sensor_order)

    @property
    def current_page(self) -> int:
        """Active page index (0 = Main Overview, 1..N = Room detail pages)."""
        return self._page

    @property
    def current_sensor_mac(self) -> str | None:
        """Normalized MAC of the sensor shown on the current detail page, or None."""
        if self._mode != "detail" or self._page < 1:
            return None
        idx = self._page - 1
        if 0 <= idx < len(self._sensor_order):
            return self._sensor_order[idx]
        return None

    def set_page(self, page_index: int):
        """Switch directly to ``page_index`` (wrapping around available pages)."""
        if self._mode == "startup":
            return
        total = self.page_count
        self._page = page_index % total if total > 0 else 0
        if self._page == 0:
            self._mode = "overview"
            self.display.root_group = self._overview_group
            self._render_overview()
        else:
            self._mode = "detail"
            self.display.root_group = self._detail_group
            self._render_detail()

    def change_page(self, delta: int):
        """Advance or rewind the current page by ``delta`` encoder detents."""
        if delta == 0 or self._mode == "startup":
            return
        self.set_page(self._page + delta)

    def next_page(self):
        """Advance to the next UI page."""
        self.change_page(1)

    def prev_page(self):
        """Return to the previous UI page."""
        self.change_page(-1)

    def refresh(self):
        """Re-render whichever dashboard page is currently active."""
        if self._mode == "overview":
            self._render_overview()
        elif self._mode == "detail":
            if self._page >= self.page_count:
                self.set_page(0)
            else:
                self._render_detail()

    # ------------------------------------------------------------------
    # Rendering Helpers
    # ------------------------------------------------------------------

    def _compute_overall_iaq(self):
        """
        Aggregate IAQ across all sensors with readings.

        Uses worst-room dominance (matching EPA AQI / Atmotube principles) so
        a polluted room is immediately flagged on the home screen.
        """
        worst_level = LEVEL_UNKNOWN
        worst_score = None
        worst_room = None
        worst_driver = None

        # Prefer online sensors; fall back to any sensor with cached data
        candidates = [self._sensors[m] for m in self._sensor_order if self._sensors[m]["online"] and self._sensors[m]["level"] > 0]
        if not candidates:
            candidates = [self._sensors[m] for m in self._sensor_order if self._sensors[m]["level"] > 0]

        for entry in candidates:
            lvl = entry["level"]
            score = entry["score"]
            if lvl > worst_level or (lvl == worst_level and score is not None and (worst_score is None or score > worst_score)):
                worst_level = lvl
                worst_score = score
                worst_room = entry["name"]
                worst_driver = entry["driver"]

        return worst_level, worst_score, worst_room, worst_driver

    def _render_overview_status(self):
        total = len(self._sensor_order)
        online = sum(1 for m in self._sensor_order if self._sensors[m]["online"])
        if self._is_polling:
            self._ov_status_lbl.text = _truncate(self._poll_status_text or "REFRESHING...", 18)
            self._ov_status_lbl.color = 0x38BDF8
        else:
            self._ov_status_lbl.text = f"{online}/{total} ONLINE"
            self._ov_status_lbl.color = TEXT_MUTED
        self._ov_page_lbl.text = f"1/{self.page_count}"

    def _render_overview(self):
        """Update all widgets on Page 0 (Main Overview)."""
        self._render_overview_status()

        overall_lvl, overall_score, worst_room, worst_driver = self._compute_overall_iaq()
        fill, txt_col, rating_text, _, advice = LEVEL_STYLES[overall_lvl]

        self._ov_banner_rect.fill = fill
        self._ov_banner_kicker.color = txt_col
        self._ov_banner_rating.color = txt_col
        self._ov_banner_advice.color = txt_col

        self._ov_banner_rating.text = rating_text
        if overall_lvl >= LEVEL_POOR and worst_room and worst_driver:
            self._ov_banner_kicker.text = _truncate(f"WORST: {worst_room.upper()} ({worst_driver})", 35)
        else:
            self._ov_banner_kicker.text = "OVERALL AIR QUALITY"
        self._ov_banner_advice.text = _truncate(advice, 36)

        self._ov_score_val.text = "--" if overall_score is None else f"{overall_score:d}"
        self._ov_score_val.color = fill if overall_lvl != LEVEL_UNKNOWN else TEXT_PRIMARY

        # Render per-room summary rows
        sensor_count = len(self._sensor_order)
        self._ov_empty_lbl.hidden = sensor_count > 0

        for idx, row in enumerate(self._ov_rows):
            if idx >= sensor_count:
                row["group"].hidden = True
                continue

            entry = self._sensors[self._sensor_order[idx]]
            data = entry["data"]
            lvl = entry["level"] if entry["online"] else LEVEL_UNKNOWN
            r_fill, r_txt, _, r_short, _ = LEVEL_STYLES[lvl]

            row["group"].hidden = False
            row["strip"].fill = r_fill
            row["name"].text = _truncate(entry["name"].upper(), 16)

            voc_s = _fmt_num(data.get("tvoc"), decimals=0)
            co2_s = _fmt_num(data.get("eco2"), decimals=0)
            pm25_s = _fmt_num(data.get("pm2_5"), decimals=0)
            row["metrics"].text = _truncate(f"VOC:{voc_s} CO2:{co2_s} PM2.5:{pm25_s}", 36)

            row["pill_rect"].fill = r_fill
            row["pill_lbl"].color = r_txt
            if not entry["online"]:
                row["pill_lbl"].text = "OFFLINE"
            elif entry["score"] is not None:
                row["pill_lbl"].text = f"{r_short} {entry['score']}"
            else:
                row["pill_lbl"].text = r_short

        if sensor_count > self.MAX_OVERVIEW_ROWS:
            extra = sensor_count - self.MAX_OVERVIEW_ROWS
            self._ov_footer_lbl.text = f"+{extra} more | Turn: Rooms | Press: Poll"
        else:
            self._ov_footer_lbl.text = "Turn: Rooms  |  Press: Refresh"

    def _render_detail_status(self):
        mac = self.current_sensor_mac
        if self._is_polling:
            self._dt_status_lbl.text = "POLLING"
            self._dt_status_lbl.color = 0x38BDF8
        elif mac and self._sensors[mac]["online"]:
            self._dt_status_lbl.text = "ONLINE"
            self._dt_status_lbl.color = 0x4ADE80
        else:
            self._dt_status_lbl.text = "OFFLINE"
            self._dt_status_lbl.color = 0xF87171
        self._dt_page_lbl.text = f"{self._page + 1}/{self.page_count}"

    def _set_card(self, key: str, value_text: str, level: int):
        card = self._dt_cards[key]
        fill, txt_col, full_lbl, _, _ = LEVEL_STYLES[level]
        card["bar"].fill = fill
        card["val"].color = txt_col
        card["val"].text = _truncate(value_text, 7)
        card["lvl"].text = full_lbl

    def _render_detail(self):
        """Update all widgets on the currently selected room detail page."""
        mac = self.current_sensor_mac
        if mac is None:
            self.set_page(0)
            return

        entry = self._sensors[mac]
        data = entry["data"]
        self._dt_room_lbl.text = _truncate(entry["name"].upper(), 14)
        self._render_detail_status()

        # Room overall status banner
        lvl = entry["level"]
        fill, txt_col, rating_text, _, advice = LEVEL_STYLES[lvl]
        self._dt_banner_rect.fill = fill
        self._dt_banner_title.color = txt_col
        self._dt_banner_advice.color = txt_col

        score_str = f" ({entry['score']}/100)" if entry["score"] is not None else ""
        if lvl >= LEVEL_MODERATE and entry["driver"]:
            banner_line1 = f"IAQ: {rating_text}{score_str} - {entry['driver']}"
        else:
            aqi = data.get("aqi")
            aqi_suffix = f" | UBA:{int(aqi)}" if isinstance(aqi, (int, float)) and aqi > 0 else ""
            banner_line1 = f"IAQ: {rating_text}{score_str}{aqi_suffix}"
        self._dt_banner_title.text = _truncate(banner_line1, 48)
        self._dt_banner_advice.text = _truncate(advice, 48)

        # Populate all 6 color-coded sensor cards
        tvoc = data.get("tvoc")
        eco2 = data.get("eco2")
        pm25 = data.get("pm2_5")
        pm10 = data.get("pm10_0")
        temp_f = data.get("temp_f")
        humidity = data.get("humidity")

        self._set_card("tvoc", _fmt_num(tvoc, decimals=0), classify_tvoc(tvoc))
        self._set_card("eco2", _fmt_num(eco2, decimals=0), classify_eco2(eco2))
        self._set_card("pm2_5", _fmt_num(pm25, decimals=1), classify_pm25(pm25))
        self._set_card("pm10_0", _fmt_num(pm10, decimals=1), classify_pm10(pm10))
        self._set_card("temp_f", _fmt_num(temp_f, decimals=1), classify_temp_f(temp_f))
        self._set_card("humidity", _fmt_num(humidity, decimals=1), classify_humidity(humidity))

        # Footer with PM1.0 and trailing MAC bytes to identify physical sensor node
        pm1_str = _fmt_num(data.get("pm1_0"), decimals=1)
        short_mac = mac[-8:] if len(mac) >= 8 else mac
        self._dt_footer_left.text = _truncate(f"PM1:{pm1_str} ug/m3 | ID:{short_mac}", 38)


# Backwards-compatible alias for existing imports (``from UI_Hub import UIHub``)
UIHub = UI_Hub


if __name__ == "__main__":
    # Standalone hardware bring-up preview (only runs if UI_Hub.py is executed directly)
    ui = UI_Hub()
    ui.set_wifi_status("active", "Connecting to Wi-Fi...")
    time.sleep(0.8)
    ui.set_wifi_status("ok", "Connected: 192.168.1.42")
    ui.set_cloud_status("ok", "RTC synced | 2 sensors loaded")
    ui.set_espnow_status(1, 2, state="active", detail="Pairing sensors: 1/2 (ch 6)")
    time.sleep(0.8)
    ui.set_espnow_status(2, 2, state="ok", detail="All 2 sensors paired!")
    time.sleep(0.8)

    ui.register_sensors(
        ["28:37:2f:8c:b7:e8", "aa:bb:cc:dd:ee:02"],
        room_names={"28:37:2f:8c:b7:e8": "Living Room", "aa:bb:cc:dd:ee:02": "Kitchen"},
    )
    ui.finish_startup()
    ui.update_sensor(
        "28:37:2f:8c:b7:e8",
        {"temp_f": 71.2, "humidity": 43.5, "tvoc": 48, "eco2": 520, "aqi": 1, "pm1_0": 3.1, "pm2_5": 6.4, "pm10_0": 11.2},
    )
    ui.update_sensor(
        "aa:bb:cc:dd:ee:02",
        {"temp_f": 76.8, "humidity": 56.0, "tvoc": 780, "eco2": 1150, "aqi": 4, "pm1_0": 22.0, "pm2_5": 58.5, "pm10_0": 84.0},
    )

    while True:
        time.sleep(4)
        ui.next_page()

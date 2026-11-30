"""
IFTTT Webhooks notification client for the CircuitPython ESP32-S3 UI hub.

Reads ``IFTTT_WEBHOOK_URL`` from ``settings.toml`` via ``os.getenv`` and POSTs
JSON payloads formatted for ``iftttFiltercode.js``.
"""

import os
import ssl
import wifi
import socketpool
import adafruit_requests


class IFTTT:
    """Wrapper for sending JSON-payload alert notifications to IFTTT Webhooks."""

    VALID_ALERT_TYPES = ("tvoc", "eco2", "particles")
    DEFAULT_TIMEOUT = 10

    def __init__(self, webhook_url=None, session=None, timeout=DEFAULT_TIMEOUT):
        """
        Initialize the IFTTT webhook client.

        Args:
            webhook_url: Optional webhook URL override. Defaults to
                ``IFTTT_WEBHOOK_URL`` from ``settings.toml``.
            session: Optional ``adafruit_requests.Session`` (e.g.
                ``wifi_manager.requests``). Creates a new session if omitted.
            timeout: HTTP POST timeout in seconds (default: 10).
        """
        self.webhook_url = webhook_url or os.getenv("IFTTT_WEBHOOK_URL")
        if not self.webhook_url:
            raise ValueError("IFTTT_WEBHOOK_URL must be set in settings.toml")

        self.timeout = timeout
        self._session = (
            session
            if session is not None
            else adafruit_requests.Session(
                socketpool.SocketPool(wifi.radio),
                ssl.create_default_context(),
            )
        )

    def build_payload(self, alert_type, alert_value):
        """
        Build the JSON payload expected by ``iftttFiltercode.js``.

        Args:
            alert_type: One of ``'tvoc'``, ``'eco2'``, or ``'particles'``.
            alert_value: Reading value or message string for the notification.

        Returns:
            dict: ``{'alertType': ..., 'alertValue': ...}``.
        """
        if not isinstance(alert_type, str):
            raise TypeError("alert_type must be a string")

        alert_type = alert_type.strip().lower()
        if alert_type not in self.VALID_ALERT_TYPES:
            raise ValueError(
                f"Invalid alert_type '{alert_type}'. "
                f"Expected one of: {', '.join(self.VALID_ALERT_TYPES)}"
            )

        if alert_value is None:
            raise ValueError("alert_value cannot be None")

        return {
            "alertType": alert_type,
            "alertValue": alert_value,
        }

    def trigger_push(self, alert_type, alert_value):
        """
        POST an alert payload to the IFTTT JSON webhook endpoint.

        Args:
            alert_type: One of ``'tvoc'``, ``'eco2'``, or ``'particles'``.
            alert_value: Reading value or message string for the notification.

        Returns:
            bool: True if IFTTT returned an HTTP 2xx status.
        """
        payload = self.build_payload(alert_type, alert_value)

        with self._session.post(
            self.webhook_url, json=payload, timeout=self.timeout
        ) as response:
            if response.status_code >= 400:
                raise RuntimeError(
                    f"IFTTT webhook failed ({response.status_code}): {response.text}"
                )
            return 200 <= response.status_code < 300

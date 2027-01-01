import httpx
import itertools
import logging
import os
import queue
import re
import socket
import threading
import time

logger = logging.getLogger(__name__)

_HOSTNAME = socket.gethostname()

SMOKE_MESSAGE = f"Smoke alarm detected on {_HOSTNAME}!"

# Retry delays (s) for an undelivered smoke alert; the last one repeats until
# the alert is `cooldown_minutes` old, then it's dropped with an error.
SMOKE_BACKOFF = (5, 10, 20, 40, 60)
# Every other kind (power, mic, heartbeat) gets one retry after this delay.
OTHER_RETRY_SECONDS = 5


# Every notification has a kind; [notification.style.<kind>] can change its
# priority, tags and topic.
KINDS = {
    "smoke": "the urgent smoke alert",
    "clip": "audio clip following a smoke alert",
    "possible": "alarm-like sound without the three-beep pattern",
    "stopped": "alarm sound no longer heard",
    "near_miss": "burst that did not reach an alarm",
    "self_test": "self-test reminder and passed result",
    "self_test_failed": "self-test: alarm not heard",
    "power": "AC power lost",
    "power_restored": "AC power back",
    "battery": "low battery (all levels)",
    "heartbeat": "daily OK message",
    "degraded": "heartbeat reporting a problem",
    "device": "microphone lost, back or switched",
}
STYLE_KEYS = {"priority", "tags", "topic", "topic_env", "token_env"}
PRIORITIES = {"min", "low", "default", "high", "max", "urgent"}


def parse_styles(notification: dict) -> dict[str, dict]:
    """Validate [notification.style] → {kind: {priority?, tags?, topic?, token?}}.

    Raises ValueError on typos: a misspelt kind or priority would otherwise
    surface only when that alert is needed. An env var that isn't set falls
    back to the main topic/token with a warning instead, because a missing
    .env line must not stop the monitor or lose its alerts.
    """
    styles = {}
    for kind, raw in (notification.get("style") or {}).items():
        where = f"[notification.style.{kind}]"
        if kind not in KINDS:
            raise ValueError(f"{where}: unknown kind, use one of {', '.join(KINDS)}")
        if not isinstance(raw, dict) or set(raw) - STYLE_KEYS:
            raise ValueError(f"{where}: only these keys are allowed: {', '.join(sorted(STYLE_KEYS))}")
        style = {}
        if "priority" in raw:
            if raw["priority"] not in PRIORITIES:
                raise ValueError(f"{where}: priority must be one of {', '.join(sorted(PRIORITIES))}")
            style["priority"] = raw["priority"]
            if kind == "smoke" and raw["priority"] not in ("high", "max", "urgent"):
                logger.warning("%s: priority %r may not wake you up for a real fire",
                               where, raw["priority"])
        if "tags" in raw:
            tags = raw["tags"]
            style["tags"] = ",".join(tags) if isinstance(tags, list) else str(tags)
        topic = raw.get("topic", "")
        for key, field in (("topic_env", "topic"), ("token_env", "token")):
            if key in raw:
                value = os.environ.get(raw[key], "")
                if value:
                    style[field] = value
                else:
                    logger.warning("%s: %s is not set, using the main %s", where, raw[key], field)
        if topic and "topic" not in style:
            style["topic"] = topic
        # Never echo the value: the topic is a secret.
        if "topic" in style and not re.fullmatch(r"[-_A-Za-z0-9]{1,64}", style["topic"]):
            raise ValueError(f"{where}: topic may only contain letters, digits, - and _ (max 64)")
        styles[kind] = style
    return styles


class Notifier:
    def __init__(self, config, transport: httpx.BaseTransport | None = None):
        ntfy = config["notification"]
        topic = os.environ.get("NTFY_TOPIC") or ntfy.get("ntfy_topic", "")
        if not topic:
            raise ValueError("NTFY_TOPIC env var is not set")
        self._server = ntfy["ntfy_url"].rstrip("/") + "/"
        self.url = self._server + topic
        self._styles = parse_styles(ntfy)
        # Longest first, so a topic that contains another is fully redacted.
        self._topics = sorted({topic} | {s["topic"] for s in self._styles.values() if "topic" in s},
                              key=len, reverse=True)
        self.cooldown_minutes = ntfy["cooldown_minutes"]
        # Optional access token for a protected topic (ntfy account or a
        # self-hosted server with ACLs). Sent on every request.
        headers = {}
        token = os.environ.get("NTFY_TOKEN", "")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        # `transport` lets tests swap in httpx.MockTransport; None = real network.
        self._client = httpx.Client(transport=transport, timeout=10, headers=headers)
        # Separate, header-free client for dead-man's-switch pings: the ntfy
        # token must never be sent to a third-party health-check service.
        self._ping_client = httpx.Client(transport=transport, timeout=10)

    def ping(self, url: str) -> bool:
        """GET a health-check URL. The URL embeds that check's secret id, so
        it's never logged."""
        try:
            self._ping_client.get(url).raise_for_status()
            logger.debug("Health check ping sent")
            return True
        except Exception as e:
            msg = str(e).replace(url, "<healthcheck-url>")
            logger.warning("Health check ping failed: %s", msg)
            return False

    def _send_attachment(self, url, auth, message, title, tags, priority, data: bytes, filename: str) -> bool:
        """PUT `data` as a file attachment. The text fields go in query
        parameters, not headers: with a file body ntfy takes the message from
        headers/params, and httpx only allows ASCII in headers while some of
        our messages contain "…" or "—". Query params are UTF-8 safe."""
        try:
            resp = self._client.put(
                url, content=data, headers=auth,
                params={"message": message, "title": title, "tags": tags,
                        "priority": priority, "filename": filename},
            )
            resp.raise_for_status()
            logger.info("Notification sent with %s (%d KB): %s", filename, len(data) // 1024, message)
            return True
        except Exception as e:
            logger.error("Failed to upload attachment: %s", self._redact(str(e)))
            return False

    def _redact(self, text: str) -> str:
        """The topic is the secret on ntfy.sh — keep it out of log lines
        (httpx error messages embed the full request URL)."""
        for topic in self._topics:
            text = text.replace(topic, "<topic>")
        return text

    def send(self, message: str = "", title: str = "SMOKE ALARM", tags: str = "rotating_light,fire",
             priority: str = "urgent", attachment: bytes | None = None,
             filename: str = "clip.wav", kind: str = "smoke") -> bool:
        """Send one notification. Returns True on a 2xx, False on any failure.

        `priority` and `tags` are the built-in defaults for this message;
        [notification.style.<kind>] overrides them and may pick another topic.

        With `attachment`, the bytes are uploaded as a file (ntfy `PUT`); if
        that fails (e.g. 413 too large, 5xx) the plain text is sent instead,
        so a failed upload never loses the message itself.
        """
        if not message:
            message = SMOKE_MESSAGE
        style = self._styles.get(kind, {})
        priority = style.get("priority", priority)
        tags = style.get("tags", tags)
        url = self._server + style["topic"] if "topic" in style else self.url
        auth = {"Authorization": f"Bearer {style['token']}"} if "token" in style else {}
        if attachment is not None:
            if self._send_attachment(url, auth, message, title, tags, priority, attachment, filename):
                return True
            logger.warning("Attachment upload failed — sending the text without it")
        try:
            resp = self._client.post(
                url,
                content=message,
                headers={
                    "Title": title,
                    "Priority": priority,
                    "Tags": tags,
                    **auth,
                },
            )
            resp.raise_for_status()
            logger.info("Notification sent: %s", message)
            return True
        except Exception as e:
            logger.error("Failed to send notification: %s", self._redact(str(e)))
            return False


class AlertSender:
    """Delivers notifications from a daemon thread so callers never block.

    The audio-processing thread only enqueues: a send can take up to the 10 s
    HTTP timeout, about as long as the ~8 s audio queue lasts, so sending
    inline dropped audio mid-alarm. Smoke alerts own the alarm cooldown here,
    because the cooldown must start at *successful delivery* — starting it at
    detection meant one network blip lost the alert and suppressed retries.
    """

    def __init__(self, notifier: Notifier, stop_event: threading.Event,
                 cooldown_seconds: float, smoke_backoff=SMOKE_BACKOFF,
                 other_retry_seconds=OTHER_RETRY_SECONDS):
        self._notifier = notifier
        self._stop = stop_event
        self._cooldown = cooldown_seconds
        self._backoff = smoke_backoff
        self._other_retry = other_retry_seconds
        # (rank, seq, kwargs): smoke (rank 0) overtakes queued routine messages;
        # seq keeps FIFO order within a rank and avoids comparing dicts.
        self._queue: queue.PriorityQueue = queue.PriorityQueue()
        self._seq = itertools.count()
        self._lock = threading.Lock()
        self._smoke_pending = False
        self._smoke_delivered_at: float | None = None
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def smoke(self, now: float | None = None, message: str = "") -> str:
        """Queue the urgent smoke alert. Returns "queued", "pending" (one is
        already being delivered) or "cooldown" (one was delivered recently).
        Empty `message` = Notifier's default text."""
        now = time.monotonic() if now is None else now
        with self._lock:
            if self._smoke_pending:
                return "pending"
            last = self._smoke_delivered_at
            if last is not None and now - last < self._cooldown:
                return "cooldown"
            self._smoke_pending = True
        self._queue.put((0, next(self._seq), {"_smoke": now, "message": message}))
        return "queued"

    def cooldown_remaining(self, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        last = self._smoke_delivered_at
        return 0 if last is None else max(0, int(self._cooldown - (now - last)))

    def send(self, **kwargs) -> None:
        """Queue a non-smoke notification (Notifier.send kwargs); one retry."""
        self._queue.put((1, next(self._seq), kwargs))

    def ping(self, url: str) -> None:
        """Queue a health-check ping. No retry: the next one is minutes away,
        and a missed ping is exactly what the external check should notice."""
        self._queue.put((1, next(self._seq), {"_ping": url}))

    def join(self, timeout: float | None = None):
        """Wake the worker and wait for it; call after setting stop_event."""
        self._queue.put((2, next(self._seq), None))
        if self._thread.is_alive():
            self._thread.join(timeout)

    def _loop(self):
        while not self._stop.is_set():
            _, _, item = self._queue.get()
            if item is None:
                break
            if "_smoke" in item:
                self._deliver_smoke(item["_smoke"], item["message"])
            elif "_ping" in item:
                self._notifier.ping(item["_ping"])
            elif not self._notifier.send(**item):
                if self._stop.wait(self._other_retry):
                    break
                self._notifier.send(**item)

    def _deliver_smoke(self, queued_at: float, message: str = ""):
        kwargs = {"message": message} if message else {}
        attempt = 0
        try:
            while True:
                if self._notifier.send(**kwargs):
                    with self._lock:
                        self._smoke_delivered_at = time.monotonic()
                    return
                delay = self._backoff[min(attempt, len(self._backoff) - 1)]
                attempt += 1
                if time.monotonic() + delay - queued_at > self._cooldown:
                    logger.error("Smoke alert undelivered after %d attempts — giving up", attempt)
                    return
                logger.warning("Smoke alert not delivered — retry %d in %ss", attempt, delay)
                if self._stop.wait(delay):
                    return
        finally:
            with self._lock:
                self._smoke_pending = False

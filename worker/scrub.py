"""Scrub credential patterns before they reach the hub or bare repo.

Limits:
- Checks literal registered secrets (>= 16 chars) and the OAuth token shape
  regex ``sk-ant-oat[0-9]{2}-[A-Za-z0-9_-]{20,}`` (not a bare prefix). It
  does NOT catch base64, hex, split, reversed, or compressed encodings; those
  rely on the egress firewall and fresh prompt.
- On the host box, the run log folder ``/var/lib/taskhub/logs`` is mode ``0700`` owned by
  ``taskworker:taskworker``; the local step log is kept private and is not sent
  to the hub when a leak is detected.
"""
import json
import re
import threading

PREFIX = "sk-ant-" + "oat"
_PREFIX_BYTES = PREFIX.encode("utf-8")
_FIXED_PREFIX_RE = re.compile(PREFIX + r"[0-9]{2}-")  # the shared start of every OAuth token: not secret
TOKEN_RE = re.compile(PREFIX + r"[0-9]{2}-[A-Za-z0-9_-]{20,}")
_TOKEN_BYTES_RE = re.compile(_PREFIX_BYTES + rb"[0-9]{2}-[A-Za-z0-9_-]{20,}")


class Leak(Exception):
    """Raised when hub payload or bundle content contains a credential pattern."""

    def __init__(self, msg="credential pattern found"):
        super().__init__("credential pattern found")


class Scrubber:
    """Thread-safe detector for credential prefixes and registered run secrets."""

    def __init__(self, secrets=()):
        self._lock = threading.Lock()
        self._secrets = []
        self._seen = set()
        for secret in secrets:
            self.add(secret)

    def add(self, secret):
        """Register a secret string (>= 16 chars). Shorter strings are ignored."""
        if not isinstance(secret, str):
            return
        cleaned = secret.strip()
        if len(cleaned) < 16:
            return
        forms = [cleaned]
        if not cleaned.isascii():
            escaped = json.dumps(cleaned, ensure_ascii=True)[1:-1]
            if len(escaped) >= 16 and escaped not in forms:
                forms.append(escaped)
        with self._lock:
            for form in forms:
                if form not in self._seen:
                    self._seen.add(form)
                    self._secrets.append((form, form.encode("utf-8")))

    def secrets(self):
        """Return the registered secret strings (for the push gate). Never log the result."""
        with self._lock:
            return [form for form, _ in self._secrets]

    def hit(self, data):
        """Return True if data (str or bytes) matches TOKEN_RE or any registered secret."""
        if data is None:
            return False
        with self._lock:
            snapshot = tuple(self._secrets)
        if isinstance(data, (bytes, bytearray)):
            raw = bytes(data)
            if _TOKEN_BYTES_RE.search(raw):
                return True
            return any(secret_bytes in raw for _, secret_bytes in snapshot)
        if isinstance(data, str):
            if TOKEN_RE.search(data):
                return True
            return any(secret_str in data for secret_str, _ in snapshot)
        return False

    def hit_fragment(self, data, n=12):
        """Return True if data matches hit() or any n-char window of a registered secret."""
        if data is None or not isinstance(data, (str, bytes, bytearray)):
            return False
        if self.hit(data):
            return True
        if n <= 0:
            return False
        with self._lock:
            snapshot = tuple(self._secrets)
        raw = bytes(data) if isinstance(data, (bytearray, bytes)) else None
        for secret_str, _ in snapshot:
            # A window that lies fully inside the fixed prefix is public text, so it is not a leak.
            fixed = _FIXED_PREFIX_RE.match(secret_str)
            skip_to = fixed.end() - n if fixed else -1  # windows with i <= skip_to end inside the prefix
            for i in range(max(0, skip_to + 1), len(secret_str) - n + 1):
                window = secret_str[i:i + n]
                if (window.encode("utf-8") in raw) if raw is not None else (window in data):
                    return True
        return False


import stepmode  # noqa: E402  (after PREFIX/Leak/Scrubber to break import cycle)


def _iter_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for key, value in obj.items():
            yield from _iter_strings(key)
            yield from _iter_strings(value)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _iter_strings(item)


class ScrubHub(stepmode.StepHub):
    """StepHub wrapper that blocks any POST body matching the scrubber."""

    def __init__(self, base_url, token, scrubber, **kw):
        super().__init__(base_url, token, **kw)
        self.scrubber = scrubber

    def _post(self, path, body):
        if isinstance(body, (str, bytes, bytearray)):
            payloads = (body,)
        else:
            payloads = (
                json.dumps(body, ensure_ascii=False),
                json.dumps(body, ensure_ascii=True),
                *_iter_strings(body),
            )
        check_frag = getattr(self.scrubber, "hit_fragment", None)
        for payload in payloads:
            if self.scrubber.hit(payload) or (check_frag is not None and check_frag(payload)):
                raise Leak("credential pattern found")
        return super()._post(path, body)

"""Hub HTTP client for the worker and the ops ntfy sender. Stdlib only.

Tokens go only into the Authorization header. Nothing here logs or returns a token.
"""
import ipaddress
import json
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT_S = 15
CLIENT = "taskworker/1"


class HubError(Exception):
    """HTTP error from the hub, or no answer. status 0 = network failure."""

    def __init__(self, status, text=""):
        super().__init__(f"hub error {status}")
        self.status = status
        self.text = text[:300]

    @property
    def stale_epoch(self):
        return self.status == 409 and "stale_epoch" in self.text


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A hub never redirects an API call. Refuse, so the bearer token never goes to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError(f"hub sent a redirect (HTTP {code}); refused")


_OPENER = urllib.request.build_opener(_NoRedirect)


def _urlopen(req, timeout):
    return _OPENER.open(req, timeout=timeout)


def _is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_base_url(base_url, allow_http=False):
    """Refuse a base URL that would send the bearer token in clear text.

    https is always fine. http is fine for a loopback host or when allow_http is set (dev, tests).
    """
    parts = urllib.parse.urlsplit(base_url)
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and parts.hostname and (allow_http or _is_loopback(parts.hostname)):
        return
    raise ValueError("hub base URL must be https (http only for loopback or dev)")


class HubApi:
    def __init__(self, base_url, token, opener=_urlopen, allow_http=False):
        check_base_url(base_url, allow_http)
        self._base = base_url.rstrip("/")
        self._token = token
        self._open = opener

    def _post(self, path, body):
        return self._send("POST", path, body)

    def _get(self, path):
        reply, _ = self._send("GET", path, None)
        return reply

    def _send(self, method, path, body):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self._base + path, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self._token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        req.add_header("X-Client", CLIENT)
        req.add_header("User-Agent", CLIENT)
        try:
            with self._open(req, TIMEOUT_S) as resp:
                raw = resp.read()
                poll = resp.headers.get("X-Poll-Seconds") if resp.headers else None
        except urllib.error.HTTPError as exc:
            try:
                text = exc.read().decode("utf-8", "replace")
            except Exception:
                text = ""
            raise HubError(exc.code, text) from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise HubError(0, type(exc).__name__) from None
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}, poll
        except ValueError:
            raise HubError(502, "bad json") from None

    def claim(self, body):
        """Return (reply, poll_seconds or None)."""
        reply, poll = self._post("/v1/claim", body)
        try:
            poll = int(poll) if poll is not None else None
        except ValueError:
            poll = None
        return reply, poll

    def beat(self, run_id, epoch, worker):
        """Return the run state from the hub. Raises HubError (409 stale_epoch when fenced)."""
        reply, _ = self._post(f"/v1/runs/{run_id}/beat", {"epoch": epoch, "worker": worker})
        return reply.get("state")

    def bundle(self, run_id, epoch, worker):
        """GET /runs/:id/bundle: the plan bundle files of the rev the run pinned."""
        query = urllib.parse.urlencode({"epoch": epoch, "worker": worker})
        return self._get(f"/v1/runs/{run_id}/bundle?{query}")

    def release(self, run_id, epoch, reason, worker):
        reply, _ = self._post(
            f"/v1/runs/{run_id}/release", {"epoch": epoch, "reason": reason[:2000], "worker": worker}
        )
        return reply.get("state")

    def merged(self, run_id, epoch, worker, merge_sha):
        """POST /v1/runs/:id/merged: record completed merge and return parsed JSON."""
        reply, _ = self._post(
            f"/v1/runs/{run_id}/merged", {"epoch": epoch, "worker": worker, "merge_sha": merge_sha}
        )
        return reply

    def apply_split(self, run_id, epoch, worker, files=None, plan_text=None):
        """POST /v1/runs/:id/apply-split: submit rebuilt bundle/plan and return parsed JSON."""
        body = {"epoch": epoch, "worker": worker}
        if files is not None:
            body["files"] = files
        if plan_text is not None:
            body["plan_text"] = plan_text
        reply, _ = self._post(f"/v1/runs/{run_id}/apply-split", body)
        return reply


class OpsNtfy:
    """One low-priority message on topic taskhub-ops. No-op without a URL."""

    def __init__(self, base_url, token, opener=_urlopen, allow_http=False):
        if base_url:
            check_base_url(base_url, allow_http)
        self._url = (base_url.rstrip("/") + "/taskhub-ops") if base_url else None
        self._token = token
        self._open = opener

    def send(self, title, body):
        """Return True when ntfy accepted the message. Never raises."""
        if not self._url:
            return False
        req = urllib.request.Request(self._url, data=body.encode("utf-8"), method="POST")
        req.add_header("User-Agent", CLIENT)
        req.add_header("Title", title.encode("ascii", "replace").decode("ascii")[:120])
        req.add_header("Priority", "low")
        if self._token:
            req.add_header("Authorization", "Bearer " + self._token)
        try:
            with self._open(req, TIMEOUT_S):
                return True
        except Exception:
            return False

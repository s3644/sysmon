"""Minimal Tuya Cloud (OpenAPI) client for reading a smart plug's power. Stdlib only.

Signing follows Tuya's "new signature algorithm": HMAC-SHA256 over
client_id [+ access_token] + t + nonce + METHOD\\nSHA256(body)\\n\\nURL, upper-case hex.
"""
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

# Data centres; the project's overview page on iot.tuya.com shows which one it uses.
ENDPOINTS = {
    "cn": "https://openapi.tuyacn.com",
    "us": "https://openapi.tuyaus.com",
    "us-e": "https://openapi-ueaz.tuyaus.com",
    "eu": "https://openapi.tuyaeu.com",
    "eu-w": "https://openapi-weaz.tuyaeu.com",
    "in": "https://openapi.tuyain.com",
    "sg": "https://openapi-sg.iotbing.com",
}
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class TuyaError(Exception):
    pass


class TuyaCloud:
    def __init__(self, access_id, access_secret, endpoint="us", timeout=10):
        self.id, self.secret = access_id, access_secret.encode()
        self.base = ENDPOINTS.get(endpoint, endpoint).rstrip("/")
        self.timeout = timeout
        self.token, self.token_expiry = None, 0.0

    def _sign(self, method, url, t, nonce, token=""):
        string_to_sign = f"{method}\n{EMPTY_SHA256}\n\n{url}"
        msg = f"{self.id}{token}{t}{nonce}{string_to_sign}".encode()
        return hmac.new(self.secret, msg, hashlib.sha256).hexdigest().upper()

    def _request(self, path, query=None, token=""):
        url = path
        if query:
            url += "?" + "&".join(f"{k}={v}" for k, v in sorted(query.items()))
        t, nonce = str(int(time.time() * 1000)), uuid.uuid4().hex
        headers = {"client_id": self.id, "t": t, "nonce": nonce, "sign_method": "HMAC-SHA256",
                   "sign": self._sign("GET", url, t, nonce, token)}
        if token:
            headers["access_token"] = token
        req = urllib.request.Request(self.base + url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = json.loads(r.read())
        except urllib.error.URLError as e:
            raise TuyaError(f"network: {e.reason if hasattr(e, 'reason') else e}") from None
        if not body.get("success"):
            raise TuyaError(f"{body.get('code')}: {body.get('msg')}")
        return body["result"]

    def get(self, path, query=None, retry=True):
        if not self.token or time.time() > self.token_expiry - 60:
            r = self._request("/v1.0/token", {"grant_type": "1"})
            self.token, self.token_expiry = r["access_token"], time.time() + r["expire_time"]
        try:
            return self._request(path, query, self.token)
        except TuyaError as e:
            if retry and str(e).startswith("1010"):  # token invalid/expired: fetch a new one once
                self.token = None
                return self.get(path, query, retry=False)
            raise


class TuyaPlug:
    """Reads power, voltage, current from a Tuya energy-monitoring plug, scaled by its spec."""

    CODES = {"cur_power": "power", "cur_voltage": "voltage", "cur_current": "current"}

    def __init__(self, cloud, device_id):
        self.cloud, self.device_id = cloud, urllib.parse.quote(device_id, safe="")
        self.scale = None
        self.online, self.info_checked = None, 0.0

    def _load_spec(self):
        spec = self.cloud.get(f"/v1.0/devices/{self.device_id}/specifications")
        self.scale = {}
        for s in spec.get("status", []):
            try:
                v = json.loads(s.get("values") or "{}")
            except ValueError:
                v = {}
            self.scale[s["code"]] = (int(v.get("scale", 0)), v.get("unit", ""))

    def read(self):
        if self.scale is None:
            self._load_spec()
        if time.time() - self.info_checked > 300:  # online flag changes rarely; save API quota
            self.online = bool(self.cloud.get(f"/v1.0/devices/{self.device_id}").get("online"))
            self.info_checked = time.time()
        out = {"online": self.online}
        for item in self.cloud.get(f"/v1.0/devices/{self.device_id}/status"):
            key = self.CODES.get(item.get("code"))
            if key is None or not isinstance(item.get("value"), (int, float)):
                continue
            scale, unit = self.scale.get(item["code"], (0, ""))
            v = item["value"] / 10 ** scale
            if key == "current" and unit.lower() == "ma":
                v /= 1000
            out[key] = v
        return out

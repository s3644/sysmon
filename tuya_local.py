"""Read-only Tuya smart plug client over the LAN (protocol 3.3, 3.4 or 3.5), no cloud.

Only status queries are ever sent (DP_QUERY / DP_QUERY_NEW, UPDATEDPS asking the plug to
re-measure, and the 3.4/3.5 session-key handshake); there is no code path that sends a control
command. Needs the `cryptography`
package for AES, like snmp.py.
"""
import binascii
import hashlib
import hmac
import json
import os
import socket
import struct
import time

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

DP_QUERY, DP_QUERY_NEW, STATUS, UPDATEDPS = 0x0A, 0x10, 0x08, 0x12
NEG_START, NEG_RESP, NEG_FINISH = 0x03, 0x04, 0x05
# energy-monitoring plugs (category cz): current mA, power W x10, voltage V x10
DEFAULT_DPS = {"current": ("18", 0.001), "power": ("19", 0.1), "voltage": ("20", 0.1)}


class TuyaLocalError(Exception):
    pass


def _ecb(key, data, decrypt=False, pad=True):
    c = Cipher(algorithms.AES(key), modes.ECB())
    if decrypt:
        d = c.decryptor()
        out = d.update(data) + d.finalize()
        return out[:-out[-1]] if pad and out and 1 <= out[-1] <= 16 else out
    if pad:
        n = 16 - len(data) % 16
        data += bytes([n]) * n
    e = c.encryptor()
    return e.update(data) + e.finalize()


def _gcm_encrypt(key, iv, data, aad=b""):
    e = Cipher(algorithms.AES(key), modes.GCM(iv)).encryptor()
    e.authenticate_additional_data(aad)
    ct = e.update(data) + e.finalize()
    return ct, e.tag


def _gcm_decrypt(key, iv, data, tag, aad=b""):
    d = Cipher(algorithms.AES(key), modes.GCM(iv, tag)).decryptor()
    d.authenticate_additional_data(aad)
    return d.update(data) + d.finalize()


class _Conn:
    def __init__(self, host, port, version, key, timeout):
        self.version, self.key, self.real_key, self.seq = version, key, key, 1
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)

    def close(self):
        self.sock.close()

    def _recv(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise TuyaLocalError("plug closed the connection")
            buf += chunk
        return buf

    # ----- framing -----
    def send(self, cmd, payload):
        seq, self.seq = self.seq, self.seq + 1
        if self.version >= 3.5:
            iv = os.urandom(12)
            header = struct.pack(">IHIII", 0x6699, 0, seq, cmd, 12 + len(payload) + 16)
            ct, tag = _gcm_encrypt(self.key, iv, payload, header[4:])
            pkt = header + iv + ct + tag + struct.pack(">I", 0x9966)
        else:
            body = _ecb(self.key, payload) if self.version >= 3.4 or cmd in (DP_QUERY, UPDATEDPS) else payload
            if self.version >= 3.4:
                header = struct.pack(">IIII", 0x55AA, seq, cmd, len(body) + 32 + 4)
                mac = hmac.new(self.key, header + body, hashlib.sha256).digest()
                pkt = header + body + mac + struct.pack(">I", 0xAA55)
            else:
                header = struct.pack(">IIII", 0x55AA, seq, cmd, len(body) + 8)
                crc = binascii.crc32(header + body) & 0xFFFFFFFF
                pkt = header + body + struct.pack(">II", crc, 0xAA55)
        self.sock.sendall(pkt)

    def recv(self):
        """Return (cmd, decrypted payload) of the next message."""
        if self.version >= 3.5:
            h = self._recv(18)
            prefix, _, _, cmd, n = struct.unpack(">IHIII", h)
            if prefix != 0x6699:
                raise TuyaLocalError("not a 3.5 reply")
            rest = self._recv(n + 4)
            iv, ct, tag = rest[:12], rest[12:n - 16], rest[n - 16:n]
            try:
                p = _gcm_decrypt(self.key, iv, ct, tag, h[4:])
            except Exception:
                raise TuyaLocalError("cannot decrypt reply (wrong local key?)")
            return cmd, p[4:] if len(p) >= 4 and p[:4] == b"\0\0\0\0" else p
        h = self._recv(16)
        prefix, _, cmd, n = struct.unpack(">IIII", h)
        if prefix != 0x55AA:
            raise TuyaLocalError("not a 55AA reply")
        rest = self._recv(n)
        foot = 36 if self.version >= 3.4 else 8
        body = rest[:-foot]
        if self.version >= 3.4:
            if not hmac.compare_digest(hmac.new(self.key, h + body, hashlib.sha256).digest(), rest[-36:-4]):
                raise TuyaLocalError("reply failed authentication (wrong local key?)")
        if len(body) >= 4 and body[:3] == b"\0\0\0":  # return code
            body = body[4:]
        if not body:
            return cmd, b""
        if body[:3] in (b"3.3", b"3.4"):
            body = body[15:]
        try:
            p = _ecb(self.key, body, decrypt=True)
        except Exception:
            raise TuyaLocalError("cannot decrypt reply (wrong local key?)")
        return cmd, p[15:] if p[:3] in (b"3.3", b"3.4") else p

    # ----- 3.4 / 3.5 session key -----
    def negotiate(self):
        local = os.urandom(16)
        self.send(NEG_START, local)
        cmd, p = self.recv()
        if cmd != NEG_RESP or len(p) < 48:
            raise TuyaLocalError("session key negotiation failed")
        remote, check = p[:16], p[16:48]
        if not hmac.compare_digest(check, hmac.new(self.real_key, local, hashlib.sha256).digest()):
            raise TuyaLocalError("plug failed the handshake check (wrong local key?)")
        self.send(NEG_FINISH, hmac.new(self.real_key, remote, hashlib.sha256).digest())
        mixed = bytes(a ^ b for a, b in zip(local, remote))
        if self.version >= 3.5:
            self.key = _gcm_encrypt(self.real_key, local[:12], mixed)[0]
        else:
            self.key = _ecb(self.real_key, mixed, pad=False)


class TuyaLocalPlug:
    def __init__(self, host, device_id, local_key, version="auto", port=6668, timeout=5, dps=None):
        if len(local_key) != 16:
            raise ValueError("local_key must be 16 characters")
        self.host, self.port, self.timeout = host, port, timeout
        self.device_id, self.key = device_id, local_key.encode()
        self.versions = [3.5, 3.4, 3.3] if version == "auto" else [float(version)]
        self.dps = dps or DEFAULT_DPS

    def query(self):
        """Return the plug's raw data points {dp: value}; on 'auto', remembers the version that answered.

        The plug answers a plain query from its last stored reading, so first ask it to re-measure the
        meter data points (UPDATEDPS) and take the fresh values it pushes back.
        """
        last = None
        for v in self.versions:
            conn = None
            try:
                conn = _Conn(self.host, self.port, v, self.key, self.timeout)
                if v >= 3.4:
                    conn.negotiate()
                dps = self._ask(conn, v)  # also proves the version and key before UPDATEDPS
                self.versions = [v]
                meter = sorted(int(dp) for dp, _ in self.dps.values())
                conn.send(UPDATEDPS, json.dumps({"dpId": meter}).encode())
                conn.sock.settimeout(1.5)
                try:
                    for _ in range(6):  # ack, then STATUS pushes with the re-measured values
                        cmd, p = conn.recv()
                        dps.update(self._dps(p) or {})
                except (OSError, TuyaLocalError, ValueError):
                    pass
                return dps
            except (OSError, ValueError, TuyaLocalError) as e:
                last = e
            finally:
                if conn:
                    conn.close()
        raise TuyaLocalError(f"no answer from the plug ({last})")

    @staticmethod
    def _dps(p):
        if not p.strip():
            return None
        d = json.loads(p.decode(errors="replace"))
        return d.get("dps") or d.get("data", {}).get("dps")

    def _ask(self, conn, v):
        if v >= 3.4:
            conn.send(DP_QUERY_NEW, b"{}")
        else:
            t = str(int(time.time()))
            conn.send(DP_QUERY, json.dumps({"gwId": self.device_id, "devId": self.device_id,
                                            "uid": self.device_id, "t": t}).encode())
        for _ in range(4):  # skip empty acks
            cmd, p = conn.recv()
            dps = self._dps(p)
            if dps is not None:
                return dps
        raise TuyaLocalError("no status in the plug's reply")

    def read(self):
        dps = self.query()
        out = {"online": True, "version": self.versions[0]}
        for name, (dp, scale) in self.dps.items():
            v = dps.get(dp)
            out[name] = round(v * scale, 3) if isinstance(v, (int, float)) else None
        return out

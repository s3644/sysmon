"""Minimal SNMPv3 client (authPriv: HMAC-SHA-96 + AES-128-CFB) for GET and walk.

Only the `cryptography` package is needed beyond the standard library (for AES).
Implements RFC 3412/3414 (USM) and RFC 3826 (AES); no SNMPv1/v2c.
"""
import hashlib
import hmac
import os
import socket

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# BER tags
INT, OCTETS, NULL, OID, SEQ = 0x02, 0x04, 0x05, 0x06, 0x30
GET, GETNEXT, RESPONSE, GETBULK, REPORT = 0xA0, 0xA1, 0xA2, 0xA5, 0xA8
APP = {0x40: "ip", 0x41: "counter32", 0x42: "gauge32", 0x43: "timeticks", 0x44: "opaque", 0x46: "counter64"}
NO_VALUE = {0x80, 0x81, 0x82}  # noSuchObject, noSuchInstance, endOfMibView


class SNMPError(Exception):
    pass


# ---------- BER ----------
def _len(n):
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def tlv(tag, body):
    return bytes([tag]) + _len(len(body)) + body


def enc_int(v, tag=INT):
    n = (v.bit_length() + 8) // 8 or 1
    return tlv(tag, v.to_bytes(n, "big", signed=True))


def enc_oid(oid):
    arcs = [int(x) for x in oid.strip(".").split(".")]
    out = bytearray([40 * arcs[0] + arcs[1]])
    for a in arcs[2:]:
        chunk = [a & 0x7F]
        a >>= 7
        while a:
            chunk.append(0x80 | (a & 0x7F))
            a >>= 7
        out += bytes(reversed(chunk))
    return tlv(OID, bytes(out))


def dec(buf, i=0):
    """Return (tag, value_bytes, next_index)."""
    tag = buf[i]
    n = buf[i + 1]
    i += 2
    if n & 0x80:
        k = n & 0x7F
        n = int.from_bytes(buf[i:i + k], "big")
        i += k
    return tag, buf[i:i + n], i + n


def dec_seq(body):
    items, i = [], 0
    while i < len(body):
        tag, val, i = dec(body, i)
        items.append((tag, val))
    return items


def dec_oid(b):
    arcs = [b[0] // 40, b[0] % 40]
    v = 0
    for x in b[1:]:
        v = (v << 7) | (x & 0x7F)
        if not x & 0x80:
            arcs.append(v)
            v = 0
    return ".".join(map(str, arcs))


def dec_value(tag, val):
    if tag == INT:
        return int.from_bytes(val, "big", signed=True)
    if tag in (0x41, 0x42, 0x43, 0x46):
        return int.from_bytes(val, "big")
    if tag == OCTETS:
        return val
    if tag == OID:
        return dec_oid(val)
    if tag == 0x40:
        return ".".join(map(str, val))
    return None  # NULL, noSuchObject, ...


# ---------- USM ----------
def password_to_key(password, engine_id):
    """RFC 3414 A.2.2 password-to-key for SHA, then localize to the engine."""
    pw = password.encode()
    h = hashlib.sha1()
    reps, rem = divmod(1048576, len(pw))
    h.update(pw * reps + pw[:rem])
    ku = h.digest()
    return hashlib.sha1(ku + engine_id + ku).digest()


class SNMPv3:
    def __init__(self, host, user, auth_password, priv_password, port=161, timeout=3.0, retries=1):
        self.addr, self.user = (host, port), user.encode()
        self.auth_pw, self.priv_pw = auth_password, priv_password
        self.timeout, self.retries = timeout, retries
        self.engine_id = None
        self.boots = self.time = 0
        self.msg_id = int.from_bytes(os.urandom(3), "big")
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(timeout)

    def close(self):
        self.sock.close()

    # message assembly
    def _usm(self, auth=b"", priv=b""):
        return tlv(SEQ, tlv(OCTETS, self.engine_id or b"") + enc_int(self.boots) + enc_int(self.time)
                   + tlv(OCTETS, self.user if self.engine_id else b"") + tlv(OCTETS, auth) + tlv(OCTETS, priv))

    def _message(self, pdu, secure):
        self.msg_id = (self.msg_id + 1) & 0x7FFFFFFF
        flags = b"\x07" if secure else b"\x04"
        header = tlv(SEQ, enc_int(self.msg_id) + enc_int(65507) + tlv(OCTETS, flags) + enc_int(3))
        scoped = tlv(SEQ, tlv(OCTETS, self.engine_id or b"") + tlv(OCTETS, b"") + pdu)
        if not secure:
            return tlv(SEQ, enc_int(3) + header + tlv(OCTETS, self._usm()) + scoped)
        salt = os.urandom(8)
        iv = self.boots.to_bytes(4, "big") + self.time.to_bytes(4, "big") + salt
        enc = Cipher(algorithms.AES(self.priv_key), modes.CFB(iv)).encryptor()
        data = tlv(OCTETS, enc.update(scoped) + enc.finalize())
        placeholder = b"\x00" * 12
        msg = tlv(SEQ, enc_int(3) + header + tlv(OCTETS, self._usm(placeholder, salt)) + data)
        mac = hmac.new(self.auth_key, msg, hashlib.sha1).digest()[:12]
        k = msg.index(tlv(OCTETS, placeholder)) + 2
        return msg[:k] + mac + msg[k + 12:]

    def _parse(self, raw):
        _, body, _ = dec(raw)
        parts = dec_seq(body)
        usm = dec_seq(dec(parts[2][1])[1])
        engine_id, boots, etime = usm[0][1], dec_value(INT, usm[1][1]), dec_value(INT, usm[2][1])
        auth, salt = usm[4][1], usm[5][1]
        flags = dec_seq(parts[1][1])[2][1][0]
        if flags & 0x01 and self.engine_id:
            k = raw.index(auth)
            check = raw[:k] + b"\x00" * 12 + raw[k + 12:]
            if not hmac.compare_digest(hmac.new(self.auth_key, check, hashlib.sha1).digest()[:12], auth):
                raise SNMPError("response failed authentication")
        if parts[3][0] == OCTETS:  # encrypted scopedPDU
            iv = boots.to_bytes(4, "big") + etime.to_bytes(4, "big") + salt
            d = Cipher(algorithms.AES(self.priv_key), modes.CFB(iv)).decryptor()
            scoped = d.update(parts[3][1]) + d.finalize()
            _, sbody, _ = dec(scoped)
        else:
            sbody = parts[3][1]
        pdu_tag, pdu_body = dec_seq(sbody)[2]
        rid, err, eidx, vbs = dec_seq(pdu_body)
        binds = []
        for _, vb in dec_seq(vbs[1]):
            (otag, oval), (vtag, vval) = dec_seq(vb)
            binds.append((dec_oid(oval), vtag, dec_value(vtag, vval)))
        return engine_id, boots, etime, pdu_tag, dec_value(INT, err[1]), binds

    def _exchange(self, msg):
        last = None
        for _ in range(self.retries + 1):
            try:
                self.sock.sendto(msg, self.addr)
                while True:
                    raw, _ = self.sock.recvfrom(65535)
                    return raw
            except socket.timeout as e:
                last = e
        raise SNMPError(f"no reply from {self.addr[0]}:{self.addr[1]} ({last})")

    def _discover(self):
        pdu = tlv(GET, enc_int(1) + enc_int(0) + enc_int(0) + tlv(SEQ, b""))
        self.engine_id = None
        engine_id, boots, etime, tag, _, _ = self._parse(self._exchange(self._message(pdu, False)))
        if not engine_id:
            raise SNMPError("engine discovery failed")
        self.engine_id, self.boots, self.time = engine_id, boots, etime
        self.auth_key = password_to_key(self.auth_pw, engine_id)
        self.priv_key = password_to_key(self.priv_pw, engine_id)[:16]

    def request(self, tag, oids, non_repeaters=0, max_reps=0):
        if self.engine_id is None:
            self._discover()
        a, b = (non_repeaters, max_reps) if tag == GETBULK else (0, 0)
        for attempt in range(2):
            vbl = b"".join(tlv(SEQ, enc_oid(o) + tlv(NULL, b"")) for o in oids)
            pdu = tlv(tag, enc_int(self.msg_id & 0xFFFF) + enc_int(a) + enc_int(b) + tlv(SEQ, vbl))
            engine_id, boots, etime, rtag, err, binds = self._parse(self._exchange(self._message(pdu, True)))
            self.boots, self.time = boots, etime
            if rtag == REPORT:
                oid = binds[0][0] if binds else ""
                if attempt == 0 and oid.startswith("1.3.6.1.6.3.15.1.1.2"):  # notInTimeWindow: resync
                    continue
                names = {"1": "unsupported security level", "3": "unknown user name", "5": "wrong digest (auth password?)",
                         "6": "decryption error (privacy password?)", "2": "not in time window", "4": "unknown engine ID"}
                raise SNMPError("agent report: " + names.get(oid.split(".")[-2] if oid else "", oid))
            if err:
                raise SNMPError(f"error-status {err}")
            return binds
        raise SNMPError("could not synchronise with agent")

    def get(self, *oids):
        return {o: v for o, t, v in self.request(GET, list(oids)) if t not in NO_VALUE}

    def walk(self, base, max_reps=25):
        out, cur, prefix = {}, base, base + "."
        while True:
            binds = self.request(GETBULK, [cur], 0, max_reps)
            for o, t, v in binds:
                if t in NO_VALUE or not o.startswith(prefix):
                    return out
                out[o] = v
                cur = o
            if not binds:
                return out

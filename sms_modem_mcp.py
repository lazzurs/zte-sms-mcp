#!/usr/bin/env python3
"""MCP server that sends/reads SMS via ZTE CPEs on the LAN (goform web API;
verified on the MC7010 5G CPE). Set SMS_MODEM_TYPE to select a modem client
(currently only "zte"); other modem families can be added by implementing
the same login/send/inbox interface.

Verified against the MC7010 web UI (js/service.js + js/util.js):
  salt:   GET  /goform/goform_get_cmd_process?isTest=false&cmd=LD   (needs Referer header)
  login:  POST /goform/goform_set_cmd_process
             isTest=false&goformId=LOGIN&notCallback=true&cmd=login&rememberMe=0
             &username=<user>&password=SHA256_UPPER(SHA256_UPPER(<pw>) + <LD>)
           -> {"result":"0"} on success. NOTE: the username field is required;
           omitting it makes the modem drop the request (proxy sees HTTP 502).
  send:   POST /goform/goform_set_cmd_process
             isTest=false&goformId=SEND_SMS&notCallback=true&Number=<phone>
             &sms_time=<yy;MM;dd;HH;mm;ss;tz>&MessageBody=<UTF-16BE hex upper>
             &ID=-1&encode_type=<GSM7_default|UNICODE>   -> {"result":"success"}
  status: GET  /goform/goform_get_cmd_process?isTest=false&cmd=sms_cmd_status_info&sms_cmd=4
             -> {"sms_cmd_status_result":"3"} = sent, "2" = failed
  list:   GET  /goform/goform_get_cmd_process?isTest=false&cmd=sms_data_total&page=0&data_per_page=500&mem_store=1&tags=10&order_by=order%20by%20id%20desc
           (fields: number/content are UTF-16BE hex; date is yy,mm,dd,HH,MM,SS,tz; tag 0/1=received)
The login sets a session cookie, kept in a requests.Session.

Run:  python sms_modem_mcp.py
Env:
  SMS_MODEM_TYPE   zte                 (modem family; only "zte" supported so far)
  SMS_MODEM_BASE   http://192.168.8.1   (modem LAN address or hostname, e.g. http://mc7010.lan)
  SMS_MODEM_USER   user
  SMS_MODEM_PASS   <web UI password>
  SMS_MCP_HOST     0.0.0.0
  SMS_MCP_PORT     8000

Ringmaster entry (private compose network):
  [[mcp_servers]]
  name = "sms"
  url  = "http://zte-sms-mcp:8000/mcp"
"""
import hashlib
import logging
import os
import re
import socket
import threading
import time
from datetime import datetime

from mcp.server.fastmcp import FastMCP

BASE = os.getenv("SMS_MODEM_BASE", "http://192.168.8.1").rstrip("/")
USER = os.getenv("SMS_MODEM_USER", "user")
PASSWORD = os.getenv("SMS_MODEM_PASS", "")
HOST = os.getenv("SMS_MCP_HOST", "0.0.0.0")
PORT = int(os.getenv("SMS_MCP_PORT", "8000"))

mcp = FastMCP("zte-sms", host=HOST, port=PORT)

log = logging.getLogger("zte-sms-mcp")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

PHONE_RE = re.compile(r"^\+?[0-9]{5,20}$")
# GSM 03.38 default alphabet (+ extension table chars are still fine in a single SMS)
GSM7 = set(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà "
    "^{}\\[~]|€"
)
_lock = threading.Lock()


def _check_phone(phone: str) -> str:
    phone = phone.strip()
    if not PHONE_RE.match(phone):
        raise ValueError(f"invalid phone number: {phone!r} (digits, optional +, 5-20 chars)")
    return phone


def _split_message(message: str, single: int = 70, part: int = 67) -> list:
    """UCS-2 halves the per-SMS budget; split on words so parts concatenate."""
    if len(message) <= single:
        return [message]
    words, parts, cur = message.split(" "), [], ""
    for w in words:
        if len(cur) + len(w) + 1 > part:
            parts.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        parts.append(cur)
    return parts


def _encode_type(message: str) -> str:
    return "GSM7_default" if all(c in GSM7 for c in message) else "UNICODE"


def _utf16be_hex(text: str) -> str:
    # mirrors the web UI's encodeMessage(): 4-digit uppercase hex per UTF-16 code unit
    return "".join(f"{ord(c):04X}" for c in text)


def _sha256_upper(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest().upper()


def _decode_hex(s: str) -> str:
    """Modem returns number/content as UTF-16BE hex (UCS-2)."""
    s = s or ""
    if re.fullmatch(r"[0-9A-Fa-f]+", s) and len(s) % 4 == 0:
        try:
            return bytes.fromhex(s).decode("utf-16-be").replace("\x00", "")
        except Exception:
            return s
    return s


def _parse_date(s: str) -> str:
    """Modem date format 'yy,mm,dd,HH,MM,SS,±tz' -> '20yy-mm-dd HH:MM:SS±tz'."""
    parts = (s or "").split(",")
    if len(parts) >= 6:
        tz = ",".join(parts[6:])
        return f"20{parts[0]}-{parts[1]}-{parts[2]} {parts[3]}:{parts[4]}:{parts[5]}" + (f" {tz}" if tz else "")
    return s


def _sms_time(now: datetime) -> str:
    """Web UI getCurrentTimeString(): yy;MM;dd;HH;mm;ss;<tz> where tz uses JS
    getTimezoneOffset() semantics: positive offsets get '+', zero is plain '0'."""
    off = now.utcoffset()
    gto = -(off.total_seconds() / 60.0) if off else 0.0  # minutes west of GMT
    tz = f"+{int(-gto)}" if gto < 0 else f"{int(-gto)}"
    return f"{now:%y};{now:%m};{now:%d};{now:%H};{now:%M};{now:%S};{tz}"


class ZteGoformClient:
    def __init__(self):
        self._reset_session()
        self._login()

    def _reset_session(self):
        """Fresh session (new connection -> fresh DNS resolution, so a hostname
        in SMS_MODEM_BASE picks up IP changes automatically)."""
        import requests
        self.s = requests.Session()
        self.s.headers.update({"Referer": f"{BASE}/index.html", "Origin": BASE})

    @staticmethod
    def _host() -> str:
        return re.sub(r"^https?://", "", BASE).split(":")[0].split("/")[0]

    def _get_salt(self) -> str:
        r = self.s.get(f"{BASE}/goform/goform_get_cmd_process",
                       params={"isTest": "false", "cmd": "LD"}, timeout=10)
        r.raise_for_status()
        salt = (r.json() or {}).get("LD", "")
        if not salt:
            raise RuntimeError("modem returned empty LD salt (Referer/session problem)")
        return salt

    def _ad(self) -> str:
        """ACCESSIBLE_ID_SUPPORT token required on every POST goform except LOGIN:
        AD = md5_hex(md5_hex(wa_inner_version + cr_version) + RD)."""
        lang = self.s.get(f"{BASE}/goform/goform_get_cmd_process",
                          params={"isTest": "false", "cmd": "Language,cr_version,wa_inner_version",
                                  "multi_data": "1"}, timeout=10).json()
        rd = self.s.get(f"{BASE}/goform/goform_get_cmd_process",
                        params={"isTest": "false", "cmd": "RD"}, timeout=10).json()
        rd0 = lang.get("wa_inner_version", "")
        rd1 = lang.get("cr_version", "")
        RD = rd.get("RD", "")
        inner = hashlib.md5((rd0 + rd1).encode()).hexdigest()
        return hashlib.md5((inner + RD).encode()).hexdigest()

    def _login(self, retries: int = 3, backoff: float = 20.0):
        try:
            log.info("modem %s resolves to %s", BASE, socket.gethostbyname(self._host()))
        except Exception as e:
            log.warning("cannot resolve modem host %s: %s", self._host(), e)
        last = ""
        for _ in range(retries):
            salt = self._get_salt()
            pw_hash = _sha256_upper(_sha256_upper(PASSWORD) + salt)
            try:
                r = self.s.post(
                    f"{BASE}/goform/goform_set_cmd_process",
                    data={
                        "isTest": "false",
                        "goformId": "LOGIN",
                        "notCallback": "true",
                        "cmd": "login",
                        "username": USER,          # required; without it the modem drops the request
                        "password": pw_hash,       # mode 2: SHA256_UPPER(SHA256_UPPER(pw)+LD)
                        "rememberMe": "0",
                    },
                    timeout=20,
                )
            except Exception as e:
                last = f"{type(e).__name__}: {e}"
                time.sleep(backoff)
                continue
            if r.status_code == 502 or not r.text:
                last = f"HTTP {r.status_code} (login locked or transient; wait and retry)"
                time.sleep(backoff)
                continue
            if r.text.strip() in ('{"result":"0"}', '{"result":"4"}'):
                return
            last = r.text[-120:]
            if '"result"' in r.text:
                raise RuntimeError(f"modem login rejected (check SMS_MODEM_USER/PASS): {last}")
            time.sleep(backoff)
        raise RuntimeError(f"modem login failed after {retries} attempts: {last}")

    def _ensure_login(self):
        # NB: cmd=logined does not exist on this firmware; loginfo is the session check
        r = self.s.get(f"{BASE}/goform/goform_get_cmd_process",
                       params={"isTest": "false", "cmd": "loginfo", "multi_data": "1"}, timeout=10)
        if '"loginfo":"ok"' not in r.text:
            self._login()

    def _with_reconnect(self, fn, *args, **kwargs):
        """On a connection error (modem rebooted / IP changed), drop the session,
        re-login (fresh DNS resolution) and retry once."""
        import requests
        try:
            return fn(*args, **kwargs)
        except requests.exceptions.ConnectionError as e:
            log.warning("connection to modem failed (%s); reconnecting", e)
            self._reset_session()
            self._login()
            return fn(*args, **kwargs)

    def send(self, phone: str, message: str) -> int:
        return self._with_reconnect(self._send, phone, message)

    def _send(self, phone: str, message: str) -> int:
        """Send SMS. SEND_SMS requires the ACCESSIBLE_ID (AD) token; without it the
        modem answers {"result":"failure"} and does not send. We require
        {"result":"success"} and then confirm via the sms_cmd_status_info poll."""
        self._ensure_login()
        parts = _split_message(message)
        for part in parts:
            r = self.s.post(
                f"{BASE}/goform/goform_set_cmd_process",
                data={
                    "isTest": "false",
                    "goformId": "SEND_SMS",
                    "notCallback": "true",
                    "AD": self._ad(),
                    "Number": phone,
                    "sms_time": _sms_time(datetime.now().astimezone()),
                    "MessageBody": _utf16be_hex(part),
                    "ID": "-1",
                    "encode_type": _encode_type(part),
                },
                timeout=20,
            )
            r.raise_for_status()
            if '"success"' not in r.text:
                raise RuntimeError(f"modem rejected SMS to {phone}: {r.text[-120:]}")
            status = self._wait_status()
            if status != "sent":
                raise RuntimeError(f"SMS to {phone} not sent (modem status: {status})")
            time.sleep(1)
        return len(parts)

    def _wait_status(self, tries: int = 8, delay: float = 4.0) -> str:
        for _ in range(tries):
            time.sleep(delay)
            st = self.send_status()
            if st in ("sent", "failed"):
                return st
        return "unknown (still sending)"

    def send_status(self) -> str:
        return self._with_reconnect(self._send_status)

    def _send_status(self) -> str:
        self._ensure_login()
        r = self.s.get(f"{BASE}/goform/goform_get_cmd_process",
                       params={"isTest": "false", "cmd": "sms_cmd_status_info", "sms_cmd": "4"},
                       timeout=10)
        m = re.search(r'"sms_cmd_status_result":"(\d+)"', r.text)
        return {"1": "sending", "2": "failed", "3": "sent"}.get(m.group(1) if m else "", r.text[:120])

    def inbox(self, limit: int) -> list:
        return self._with_reconnect(self._inbox, limit)

    def _inbox(self, limit: int) -> list:
        # Exact query the modem's own web UI uses (js/service.js getSMSMessages).
        # mem_store=1 (device), tags=10 (all), order_by must be the literal
        # "order by id desc"; never add multi_data=1 to this cmd.
        self._ensure_login()
        r = self.s.get(f"{BASE}/goform/goform_get_cmd_process",
                       params={"isTest": "false", "cmd": "sms_data_total", "page": "0",
                               "data_per_page": "500", "mem_store": "1", "tags": "10",
                               "order_by": "order by id desc"},
                       timeout=15)
        r.raise_for_status()
        try:
            msgs = (r.json() or {}).get("messages") or []
        except Exception:
            return [{"raw": r.text[:500]}]
        out = []
        for m in msgs:
            if str(m.get("tag")) not in ("0", "1"):  # 0=received/read, 1=received/unread
                continue
            out.append({
                "id": m.get("id", ""),
                "from": _decode_hex(m.get("number", "")),
                "body": _decode_hex(m.get("content", "")),
                "date": _parse_date(m.get("date", "")),
                "unread": str(m.get("tag")) == "1",
            })
            if len(out) >= limit:
                break
        return out


_api = None


MODEM_TYPE = os.getenv("SMS_MODEM_TYPE", "zte").lower()


def get_api():
    """Return a modem client for SMS_MODEM_TYPE. Only "zte" (goform API, e.g.
    MC7010) is implemented; add further clients here for other modems."""
    global _api
    if _api is None:
        if MODEM_TYPE != "zte":
            raise RuntimeError(f"unsupported SMS_MODEM_TYPE={MODEM_TYPE!r} (supported: zte)")
        _api = ZteGoformClient()
    return _api


@mcp.tool()
def sms_send(phone: str, message: str) -> str:
    """Send an SMS via the ZTE MC7010 on the LAN. Long messages are split into concatenated parts."""
    phone = _check_phone(phone)
    if not message.strip():
        raise ValueError("message is empty")
    with _lock:
        n = get_api().send(phone, message)
        status = get_api().send_status()
    return f"sent {n} message(s) to {phone}; modem status: {status}"


@mcp.tool()
def sms_inbox(limit: int = 20) -> list:
    """List recent SMS messages on the modem (from + body + time). Read-only."""
    with _lock:
        return get_api().inbox(max(1, min(limit, 100)))


if __name__ == "__main__":
    mcp.run(transport="streamable-http")

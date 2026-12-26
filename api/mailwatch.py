"""
Mail watcher: reacts to incoming e-mail within seconds (IMAP IDLE = the server pushes a notice when mail arrives).

Built for the iCloud mailbox that Verisure sends its notifications to, but works with any IMAP account.
No extra packages: a small asyncio IMAP client is included (login, select, IDLE, uid search / fetch).

What it does
  - keeps one connection open to the INBOX and waits in IDLE (re-issued every idle_seconds, reconnects with back-off
    when the connection drops)
  - for every NEW message: parses it (subject, sender, text), records it (shown on the dashboard, /api/mail) and calls
    api/mail_reactions.py -> react(mail, ctx)   <- this is where reactions go
  - remembers the last handled UID in mail_state.json, so mail that arrives while HomeControl is down is handled when it
    starts again (only if it is not older than max_age_minutes; older mail is recorded but gets no reaction)
  - the first ever start only notes where the mailbox is: existing mail is NOT reacted to
  - never changes the mailbox: messages are fetched with BODY.PEEK (they stay unread) and nothing is deleted

config.json:

  "mail": {
    "enabled": true,
    "host": "imap.mail.me.com",
    "port": 993,
    "ssl": true,
    "username": "yourname@icloud.com",     // iCloud accepts the full address or just "yourname": both are tried
    "password": "abcd-efgh-ijkl-mnop",     // iCloud APP-SPECIFIC password (appleid.apple.com -> Sign-In and Security)
    "folder": "INBOX",
    "allowed_senders": [],                 // e.g. ["verisure"]: a mail is "trusted" if the sender address contains one
    "max_age_minutes": 30,
    "idle_seconds": 300
  }

Security: anybody who knows the address can send mail to it. Mail from a sender that is not in allowed_senders gets
mail["trusted"] = False (None while allowed_senders is empty) and reactions that do something physical (sirens...) must
check it. mail["auth"] holds the dkim / spf results from the Authentication-Results header when the provider added one.

mail dict passed to react():
  uid, received (ISO, arrival time), subject, from, from_addr, to, date, body (text, max 4000 chars), message_id,
  trusted, auth {dkim, spf}, stale (True = older than max_age_minutes, reactions are skipped), reaction (filled in
  afterwards with whatever react() returns)
"""

import asyncio
import email
import html as _html
import json
import logging
import re
import ssl
import time
from datetime import datetime, timezone
from email import policy
from email.utils import parseaddr
from pathlib import Path
from typing import Awaitable, Callable, Optional

log = logging.getLogger("mail")

KEEP = 30                      # mails kept for the dashboard
MAX_BODY = 4000                # characters of text kept per mail
_LIT = re.compile(rb"\{(\d+)\}$")


class ImapError(Exception):
    pass


def _quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


class _Imap:
    """Minimal asyncio IMAP client (just what the watcher needs)."""

    def __init__(self, reader, writer):
        self.r, self.w, self.n = reader, writer, 0

    @classmethod
    async def open(cls, host: str, port: int, use_ssl: bool, timeout: float = 20):
        ctx = ssl.create_default_context() if use_ssl else None
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port, ssl=ctx), timeout)
        except asyncio.TimeoutError:
            raise ImapError(f"timeout connecting to {host}:{port}")
        except OSError as e:
            raise ImapError(f"cannot connect to {host}:{port}: {e}")
        c = cls(reader, writer)
        greeting, _ = await c._read_logical(timeout)
        if not (greeting.startswith(b"* OK") or greeting.startswith(b"* PREAUTH")):
            await c.close()
            raise ImapError("unexpected greeting: " + greeting[:60].decode(errors="replace"))
        return c

    async def _readline(self, timeout: float) -> bytes:
        line = await asyncio.wait_for(self.r.readline(), timeout)
        if not line:
            raise ImapError("connection closed by the server")
        return line.rstrip(b"\r\n")

    async def _read_logical(self, first_timeout: float, timeout: float = 30):
        """One server response incl. any {n} literals -> (text, [literal bytes]); a literal is marked \\x00 in text."""
        parts, lits = [], []
        line = await self._readline(first_timeout)
        while True:
            m = _LIT.search(line)
            if not m:
                parts.append(line)
                break
            parts.append(line[:m.start()] + b"\x00")
            lits.append(await asyncio.wait_for(self.r.readexactly(int(m.group(1))), timeout))
            line = await self._readline(timeout)
        return b"".join(parts), lits

    async def cmd(self, text: str, timeout: float = 30):
        """Run a command; returns the untagged responses [(text, [literals])]. Raises ImapError unless the server says OK."""
        self.n += 1
        tag = b"A%03d" % self.n
        self.w.write(tag + b" " + text.encode() + b"\r\n")
        await self.w.drain()
        untagged = []
        while True:
            t, lits = await self._read_logical(timeout)
            if t.startswith(tag + b" "):
                status = t[len(tag) + 1:].split(b" ", 1)[0]
                if status != b"OK":
                    raise ImapError(f"{text.split(' ', 1)[0]} failed: {t[len(tag) + 1:][:100].decode(errors='replace')}")
                return untagged
            untagged.append((t, lits))

    async def idle(self, seconds: float) -> bool:
        """Wait for the server to announce new mail (True) or until `seconds` have passed (False)."""
        self.n += 1
        tag = b"A%03d" % self.n
        self.w.write(tag + b" IDLE\r\n")
        await self.w.drain()
        t, _ = await self._read_logical(30)
        if not t.startswith(b"+"):
            raise ImapError("IDLE refused: " + t[:80].decode(errors="replace"))
        changed = False
        loop = asyncio.get_event_loop()
        deadline = loop.time() + seconds
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    t, _ = await self._read_logical(remaining)
                except asyncio.TimeoutError:
                    break
                if t.startswith(b"* BYE"):
                    raise ImapError("server closed the connection")
                if re.match(rb"\* \d+ EXISTS", t):
                    changed = True
                    break
        finally:
            try:
                self.w.write(b"DONE\r\n")
                await self.w.drain()
            except Exception:
                pass
        while True:                                  # wait for the tagged OK that ends IDLE
            t, _ = await self._read_logical(30)
            if t.startswith(tag + b" "):
                if not t[len(tag) + 1:].startswith(b"OK"):
                    raise ImapError("IDLE ended with: " + t[:80].decode(errors="replace"))
                return changed
            if re.match(rb"\* \d+ EXISTS", t):
                changed = True

    async def close(self):
        try:
            self.w.close()
            await asyncio.wait_for(self.w.wait_closed(), 3)
        except Exception:
            pass


# ── parsing ──────────────────────────────────────────────────────────────────

def _html_to_text(h: str) -> str:
    h = re.sub(r"(?is)<(script|style).*?</\1>", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d)>", "\n", h)
    h = _html.unescape(re.sub(r"<[^>]+>", " ", h))
    return re.sub(r"[ \t\r\f\v\u00a0]+", " ", re.sub(r"\n\s*\n+", "\n", h)).strip()


def parse_mail(raw: bytes) -> dict:
    msg = email.message_from_bytes(raw, policy=policy.default)
    plain = html = ""
    try:
        p = msg.get_body(preferencelist=("plain",))
        plain = p.get_content() if p is not None else ""
        h = msg.get_body(preferencelist=("html",))
        html = _html_to_text(h.get_content()) if h is not None else ""
    except Exception:
        try:
            plain = (msg.get_payload(decode=True) or b"").decode(errors="replace")
        except Exception:
            plain = ""
    # prefer the plain text part, unless it is just a stub ("view this mail in your browser") and the HTML has the content
    body = plain if (plain.strip() and (len(plain.strip()) >= 40 or not html)) else (html or plain)
    auth = " ".join(str(v) for v in msg.get_all("Authentication-Results", []))
    pick = lambda k: (re.search(k + r"=(\w+)", auth, re.I) or [None, None])[1]
    name, addr = parseaddr(str(msg.get("from", "")))
    return {
        "subject": str(msg.get("subject", "") or "").strip(),
        "from": str(msg.get("from", "") or ""),
        "from_addr": (addr or "").lower(),
        "to": str(msg.get("to", "") or ""),
        "date": str(msg.get("date", "") or ""),
        "message_id": str(msg.get("message-id", "") or ""),
        "body": (body or "").strip()[:MAX_BODY],
        "auth": {"dkim": pick("dkim"), "spf": pick("spf")},
    }


def _parse_internaldate(s: str) -> Optional[float]:
    try:
        return datetime.strptime(s, "%d-%b-%Y %H:%M:%S %z").timestamp()
    except ValueError:
        return None


# ── watcher ──────────────────────────────────────────────────────────────────

class MailWatcher:
    def __init__(self, cfg: dict, react: Optional[Callable[[dict, object], Awaitable]] = None, ctx=None,
                 state_path: Optional[Path] = None):
        c = cfg or {}
        self.enabled = bool(c.get("enabled", bool(c.get("username"))))
        self.host = c.get("host", "imap.mail.me.com")
        self.port = int(c.get("port", 993))
        self.use_ssl = bool(c.get("ssl", True))
        self.username = c.get("username", "")
        self.password = c.get("password", "")
        self.folder = c.get("folder", "INBOX")
        self.allowed = [str(x).lower() for x in c.get("allowed_senders", [])]
        self.max_age_s = float(c.get("max_age_minutes", 30)) * 60
        self.idle_s = float(c.get("idle_seconds", 300))
        self.poll_s = float(c.get("poll_seconds", 20))        # only used if the server has no IDLE
        self.react, self.ctx = react, ctx
        self._path = state_path or Path(__file__).parent.parent / "mail_state.json"
        self._task: Optional[asyncio.Task] = None
        self.uidvalidity: Optional[int] = None
        self.last_uid: Optional[int] = None
        self.recent: list = []
        self.received = 0
        self._reached = False
        self._status = {"state": "disabled" if not self.enabled else "starting", "error": None,
                        "last_connect": None, "last_mail": None, "idle": None,
                        "mailbox": self._masked(), "folder": self.folder}
        self._load()

    # ── state ────────────────────────────────────────────────────────────────

    def _masked(self) -> str:
        u = self.username or ""
        return (u[:2] + "***" + u[u.find("@"):]) if "@" in u else (u[:2] + "***" if u else "")

    def _load(self):
        try:
            d = json.loads(self._path.read_text())
            self.uidvalidity, self.last_uid = d.get("uidvalidity"), d.get("last_uid")
            self.recent = d.get("recent", [])[:KEEP]
            if self.recent:
                self._status["last_mail"] = self.recent[0].get("received")
        except Exception:
            pass

    def _save(self):
        try:
            self._path.write_text(json.dumps({"uidvalidity": self.uidvalidity, "last_uid": self.last_uid,
                                              "recent": self.recent[:KEEP]}, indent=1))
        except Exception as e:
            log.warning("could not save mail state: %s", e)

    def status(self) -> dict:
        return {**self._status, "received_since_start": self.received}

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def start(self):
        if not self.enabled:
            log.info("Mail watcher disabled (no 'mail' section / username in config.json)")
            return
        if not self.password:
            self._status.update(state="error", error="no password configured")
            log.warning("Mail watcher: no password configured")
            return
        self._task = asyncio.create_task(self._run())
        log.info("Mail watcher started for %s (%s, folder %s)", self._masked(), self.host, self.folder)

    async def stop(self):
        if self._task:
            self._task.cancel()

    async def _run(self):
        delay = 5
        while True:
            self._reached = False
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                msg = str(e) or type(e).__name__
                log.warning("Mail connection lost: %s — retrying in %ds", msg, delay)
                self._status.update(state="error", error=msg, idle=None)
                await asyncio.sleep(delay)
                delay = 5 if self._reached else min(delay * 2, 120)     # a connection that worked retries quickly

    async def _login(self, imap: _Imap):
        names = [self.username]
        if "@" in self.username:
            names.append(self.username.split("@", 1)[0])       # iCloud sometimes wants just the name part
        err = None
        for n in names:
            try:
                await imap.cmd(f"LOGIN {_quote(n)} {_quote(self.password)}")
                return
            except ImapError as e:
                err = e
        raise ImapError("login rejected — for iCloud use an APP-SPECIFIC password (" + str(err) + ")")

    async def _session(self):
        self._status.update(state="connecting")
        imap = await _Imap.open(self.host, self.port, self.use_ssl)
        try:
            caps = b" ".join(t for t, _ in await imap.cmd("CAPABILITY")).upper()
            await self._login(imap)
            idle_ok = b"IDLE" in caps
            sel = b" ".join(t for t, _ in await imap.cmd(f"SELECT {_quote(self.folder)}"))
            m1, m2 = re.search(rb"UIDVALIDITY (\d+)", sel), re.search(rb"UIDNEXT (\d+)", sel)
            validity = int(m1.group(1)) if m1 else 0
            if self.last_uid is None or self.uidvalidity != validity:
                # first start (or the mailbox was rebuilt): only note where it is, don't react to old mail
                self.uidvalidity = validity
                self.last_uid = (int(m2.group(1)) - 1) if m2 else await self._max_uid(imap)
                self._save()
                log.info("Mail: baseline set (last uid %s): existing mail is ignored", self.last_uid)
            self._reached = True
            self._status.update(state="listening", error=None, idle=idle_ok,
                                last_connect=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            if not idle_ok:
                log.warning("Mail server has no IDLE: polling every %.0f s instead", self.poll_s)
            while True:
                await self._process_new(imap)
                if idle_ok:
                    await imap.idle(self.idle_s)
                else:
                    await asyncio.sleep(self.poll_s)
                    await imap.cmd("NOOP")
        finally:
            await imap.close()

    async def _max_uid(self, imap: _Imap) -> int:
        uids = [int(x) for t, _ in await imap.cmd("UID SEARCH ALL") if t.startswith(b"* SEARCH") for x in t.split()[2:]]
        return max(uids) if uids else 0

    # ── handling ─────────────────────────────────────────────────────────────

    async def _process_new(self, imap: _Imap):
        found = await imap.cmd(f"UID SEARCH UID {self.last_uid + 1}:*")
        uids = sorted({int(x) for t, _ in found if t.startswith(b"* SEARCH") for x in t.split()[2:]
                       if int(x) > self.last_uid})
        for uid in uids:
            await self._handle(imap, uid)

    async def _handle(self, imap: _Imap, uid: int):
        raw, internal = None, None
        for t, lits in await imap.cmd(f"UID FETCH {uid} (INTERNALDATE BODY.PEEK[])", timeout=60):
            m = re.search(rb'INTERNALDATE "([^"]+)"', t)
            if m:
                internal = _parse_internaldate(m.group(1).decode())
            if lits:
                raw = lits[0]
        self.last_uid = uid
        if raw is None:
            log.warning("Mail uid %s could not be fetched", uid)
            self._save()
            return
        mail = parse_mail(raw)
        arrived = internal or time.time()
        sender = mail["from_addr"]
        mail.update(
            uid=uid,
            received=datetime.fromtimestamp(arrived, timezone.utc).isoformat(timespec="seconds"),
            stale=(time.time() - arrived) > self.max_age_s,
            trusted=(any(a in sender for a in self.allowed) if self.allowed else None),
            reaction="")
        log.info("Mail received: %r from %s (uid %s%s)", mail["subject"], sender, uid, ", stale" if mail["stale"] else "")
        if not mail["stale"] and self.react:
            try:
                mail["reaction"] = str(await self.react(mail, self.ctx) or "")
            except Exception as e:
                log.exception("reaction failed")
                mail["reaction"] = f"ERROR: {e}"
        self.received += 1
        self.recent.insert(0, mail)
        del self.recent[KEEP:]
        self._status["last_mail"] = mail["received"]
        self._save()

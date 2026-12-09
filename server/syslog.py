"""Send RadPi's log (and, optionally, its audit log) to a remote syslog server.

Plain RFC 3164 syslog over UDP or TCP (newline-framed, as rsyslog, syslog-ng, Graylog and most
others accept). Sending happens on a background thread, so a slow or unreachable server never
holds up the radio: over TCP a lost connection is retried at most every 30 s, and lines logged
while it's down are dropped.
"""
import json
import logging
import logging.handlers
import os
import queue
import socket
import threading
import time

FACILITIES = {name: code for name, code in logging.handlers.SysLogHandler.facility_names.items()}
SEVERITY = {logging.DEBUG: 7, logging.INFO: 6, logging.WARNING: 4, logging.ERROR: 3, logging.CRITICAL: 2}
RETRY_S = 30
log = logging.getLogger(__name__)


class SyslogSender(logging.Handler):
    """Formats a record as one syslog line and sends it. Not thread-safe: run it from one thread
    (the QueueListener's), or call it directly from a short-lived program."""

    def __init__(self, host, port=514, protocol="udp", facility="local0", tag="radpi"):
        super().__init__()
        self.addr = (host, int(port))
        self.tcp = protocol == "tcp"
        self.fac = FACILITIES[facility]
        self.tag = f"{tag}[{os.getpid()}]"
        self.hostname = socket.gethostname().split(".")[0]
        self.sock = None
        self.dest = None
        self.next_try = 0.0
        self.warned = False

    def _connect(self):
        if time.monotonic() < self.next_try:
            return False
        try:
            if self.tcp:
                self.sock = socket.create_connection(self.addr, timeout=5)
            else:
                fam, _, _, _, self.dest = socket.getaddrinfo(*self.addr, type=socket.SOCK_DGRAM)[0]
                self.sock = socket.socket(fam, socket.SOCK_DGRAM)
            if self.warned:
                log.info("syslog: reaching %s:%s again", *self.addr)
            self.warned = False
            return True
        except OSError as e:
            self._down(e)
            return False

    def _down(self, e):
        if self.sock:
            self.sock.close()
        self.sock = None
        self.next_try = time.monotonic() + RETRY_S
        if not self.warned:   # once per outage (this line itself goes only to the journal)
            self.warned = True
            logging.getLogger().handle(logging.LogRecord(
                __name__, logging.WARNING, __file__, 0,
                "syslog: can't reach %s:%s (%s); retrying every %ds", (*self.addr, e, RETRY_S), None))

    def line(self, record):
        pri = self.fac * 8 + SEVERITY.get(record.levelno, 6)
        t = time.localtime(record.created)
        stamp = f"{time.strftime('%b', t)} {t.tm_mday:2d} {time.strftime('%H:%M:%S', t)}"
        msg = self.format(record).replace("\n", " ")
        return f"<{pri}>{stamp} {self.hostname} {self.tag}: {record.name}: {msg}"

    def emit(self, record):
        if record.name == __name__:   # our own complaints stay local
            return
        if self.sock is None and not self._connect():
            return
        data = self.line(record).encode("utf-8", "replace")
        try:
            if self.tcp:
                self.sock.sendall(data + b"\n")
            else:
                self.sock.sendto(data[:2048], self.dest)
        except OSError as e:
            self._down(e)

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None
        super().close()


def start(cfg):
    """syslog.host set: from now on every log line also goes there (from a background thread).
    Returns the listener (stop() it at exit), or None."""
    s = cfg["syslog"]
    if not s["host"]:
        return None
    sender = SyslogSender(s["host"], s["port"], s["protocol"], s["facility"])
    sender.setLevel(logging.DEBUG if s["level"] == "debug" else getattr(logging, s["level"].upper()))
    q = queue.SimpleQueue()
    listener = logging.handlers.QueueListener(q, sender, respect_handler_level=True)
    listener.start()
    logging.getLogger().addHandler(logging.handlers.QueueHandler(q))
    log.info("syslog: sending %s and up to %s:%s over %s (facility %s)%s", s["level"], s["host"], s["port"],
             s["protocol"].upper(), s["facility"], ", with the audit log" if s["audit"] else "")
    return listener


AUDIT = logging.getLogger("audit")


def audit_line(event, user, ip, detail):
    """One audit-log entry as a log line: login user=vk3abc ip=203.0.113.5 {"via":"password"}"""
    parts = [event, f"user={user or '-'}", f"ip={ip or '-'}"]
    if detail:
        parts.append(json.dumps(detail, separators=(",", ":")))
    level = logging.WARNING if event in ("login_failed", "login_blocked", "denied", "session_refused") \
        else logging.INFO
    AUDIT.log(level, " ".join(parts))


def send_once(cfg, event, user, ip, detail):
    """For the radpi-users command: send one audit entry straight to the server, if one is set."""
    s = cfg["syslog"]
    if not (s["host"] and s["audit"]):
        return
    h = SyslogSender(s["host"], s["port"], s["protocol"], s["facility"], tag="radpi-users")
    h.warned = True   # nothing to report to: just try once
    rec = logging.LogRecord("audit", logging.INFO, __file__, 0, "%s user=%s ip=%s%s",
                            (event, user or "-", ip or "-",
                             " " + json.dumps(detail, separators=(",", ":")) if detail else ""), None)
    h.emit(rec)
    h.close()

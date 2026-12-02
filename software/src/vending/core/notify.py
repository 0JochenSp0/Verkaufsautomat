"""Messages to the operator (Telegram) and to systemd. Neither ever raises into the sale."""

from __future__ import annotations

import json
import logging
import os
import queue
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)

RETRY_S = 30


def read_env(path: Path) -> dict[str, str]:
    """KEY=VALUE lines, as in data/secrets.env. A missing file is an empty one."""
    if not path.exists():
        return {}
    pairs = (ln.split("=", 1) for ln in path.read_text(encoding="utf-8").splitlines()
             if "=" in ln and not ln.lstrip().startswith("#"))
    return {k.strip(): v.strip().strip("\"'") for k, v in pairs}


class Telegram:
    """Sends in a background thread and repeats until Telegram has the message.

    shortcut: unsent messages are lost on a restart (the journal keeps them as ALERT events),
    send from the journal if that ever matters.
    """

    def __init__(self, token: str, chat_id: str, api: str = "https://api.telegram.org"):
        self._url, self._chat = f"{api}/bot{token}/sendMessage", chat_id
        self._q: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._run, name="telegram", daemon=True).start()

    def __call__(self, msg: str) -> None:
        self._q.put(msg)

    def _run(self) -> None:
        while True:
            msg = self._q.get()
            while not self._send(msg):
                time.sleep(RETRY_S)

    def _send(self, msg: str) -> bool:
        """True = done with this message. Never log the URL, it contains the token."""
        try:
            body = json.dumps({"chat_id": self._chat, "text": msg[:4000]}).encode()
            req = urllib.request.Request(self._url, body, {"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=15):
                return True
        except urllib.error.HTTPError as e:
            log.warning("telegram: HTTP %d", e.code)
            return e.code == 400            # Telegram will never accept this one, do not block the others
        except Exception as e:              # the thread must survive everything
            log.warning("telegram: %s", type(e).__name__)
            return False


def sd_notify(state: str) -> None:
    """READY=1 / WATCHDOG=1 to systemd. Does nothing when started by hand."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if addr:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(state.encode(), "\0" + addr[1:] if addr[0] == "@" else addr)

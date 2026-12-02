"""DS18B20 probes through the kernel 1-Wire driver (dtoverlay=w1-gpio)."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

BUS = Path("/sys/bus/w1/devices")
PERIOD_S = 10
STALE_S = 60


def parse(text: str) -> float | None:
    """Content of w1_slave -> °C. None for everything that is not a real measurement."""
    lines = text.splitlines()
    if len(lines) < 2 or not lines[0].endswith("YES") or "t=" not in lines[1]:
        return None
    if set(lines[0].split(":")[0].split()) == {"00"}:
        return None                         # data line shorted to GND: all zero, and the CRC of that is valid
    try:
        t = int(lines[1].split("t=")[1]) / 1000
    except ValueError:
        return None
    return t if -55 <= t < 85 else None     # 85 = power-on value, -127 = no probe


class W1Thermometers:
    """Reads in a thread, a conversion takes about 0.75 s per probe. Old values count as a failed probe."""

    def __init__(self, ids: dict[str, str], bus: Path = BUS):
        self._ids, self._bus = ids, bus
        self._values: dict[str, tuple[float, float]] = {}       # name -> (time, °C)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="w1", daemon=True)
        self._thread.start()

    def read(self) -> dict[str, float | None]:
        now = time.monotonic()
        return {n: v[1] if (v := self._values.get(n)) and now - v[0] < STALE_S else None for n in self._ids}

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            for name, probe_id in self._ids.items():
                t = self._measure(probe_id)
                if t is None:
                    self._values.pop(name, None)
                else:
                    self._values[name] = (time.monotonic(), t)
            self._stop.wait(PERIOD_S)

    def _measure(self, probe_id: str) -> float | None:
        if not probe_id:
            return None
        for _ in range(2):                  # one disturbed transfer must not stop the fridge
            try:
                t = parse((self._bus / probe_id / "w1_slave").read_text())
            except (OSError, UnicodeDecodeError):
                t = None
            if t is not None:
                return t
        return None

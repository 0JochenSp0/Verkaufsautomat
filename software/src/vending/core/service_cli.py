"""Service-mode CLI for the bench and for on-site service.

    python -m vending.core.service_cli --sim               # against the simulator
    python -m vending.core.service_cli --port /dev/esp32    # against the real ESP32

Commands: status | home | goto <sector> | next | present <position> | unlock <level> [s] |
          lock <level> | clear | disable | events | soak <n> | layout | help | quit
Stock (as single commands they need no ESP32 and work while the main program runs):
          stock | fill <positions> egg <laying date> | fill <positions> honey | empty <positions>
          positions: 3 or 0-3, date: 2026-12-01 or 01.12.2026
          temps [hours] (temperature log, default 24)
Bench calibration: jog <steps> (raw move, `pos` in status = steps from the home edge) |
          cfg <key> <value> (temporary until the next connect; keep good values in params.json)
"""

from __future__ import annotations

import argparse
import logging
import shlex
import sys
import time
from datetime import date, datetime

from vending import config as config_mod
from vending.config import MachineConfig
from vending.core.journal import Journal
from vending.core.motion_service import MotionService
from vending.core.purchase import EGG_MAX_AGE_DAYS
from vending.hal.esp32 import Esp32Carousel, SerialTransport
from vending.hal.interfaces import HalError

STOCK_COMMANDS = ("stock", "fill", "empty", "temps")


def build(args: argparse.Namespace) -> tuple[MotionService, object]:
    cfg = config_mod.load(args.params)
    if args.sim:
        from vending.hal.sim import FakeMechanics, SimTransport

        mech = FakeMechanics(cfg.steps_per_rev, cfg.sectors_per_level, cfg.levels, cfg.home_offset_steps)
        # real clock so unlock timeouts and the heartbeat behave like on the bench
        transport = SimTransport(mech, clock=time.monotonic)
    else:
        transport = SerialTransport(args.port, args.baud)
    rev_timeout = cfg.move_timeout_s(cfg.steps_per_rev, cfg.home_speed_sps)
    driver = Esp32Carousel(transport, move_timeout=rev_timeout)
    svc = MotionService(driver, cfg)
    svc.connect()
    svc.start_keepalive()
    return svc, transport


def _positions(cfg: MachineConfig, text: str) -> range:
    first, _, last = text.partition("-")
    r = range(int(first), int(last or first) + 1)
    if not r or r[-1] >= cfg.positions:
        raise ValueError(f"positions {text!r}: expected 0..{cfg.positions - 1}")
    return r


def _laying_date(text: str, today: date) -> date:
    d = datetime.strptime(text, "%d.%m.%Y" if "." in text else "%Y-%m-%d").date()
    if not 0 <= (today - d).days < EGG_MAX_AGE_DAYS:
        raise ValueError(f"laying date {d}: must be within the last {EGG_MAX_AGE_DAYS} days")
    return d


def _temps(journal: Journal, hours: float) -> str:
    rows = journal.climate_since(hours)
    if not rows:
        return "no temperature readings"
    lines = []
    for name, col in (("air", 1), ("egg", 2), ("box", 3)):
        values = [r[col] for r in rows if r[col] is not None]
        lines.append(f"{name:4} min {min(values):5.1f}  max {max(values):5.1f}  "
                     f"failed {len(rows) - len(values)} of {len(rows)}" if values else f"{name:4} no values")
    at, air, egg, box, fridge, heater, _ = rows[-1]
    lines.append(f"last {at} UTC: air {air}, egg {egg}, box {box}, fridge {fridge}, heater {heater}")
    lines += [f"{r[0]}  {r[6]}" for r in rows if r[6]][-20:]
    return "\n".join(lines)


def run_stock(journal: Journal, cfg: MachineConfig, argv: list[str], today: date | None = None) -> str:
    cmd, *a = argv
    if cmd == "temps":
        return _temps(journal, float(a[0]) if a else 24)
    if cmd == "fill":
        if len(a) != (3 if a[1:2] == ["egg"] else 2):
            raise ValueError("usage: fill <positions> egg <laying date> | fill <positions> honey")
        laid_on = _laying_date(a[2], today or date.today()) if a[1] == "egg" else None
        for pos in _positions(cfg, a[0]):
            journal.fill(pos, a[1], laid_on)
    elif cmd == "empty":
        if len(a) != 1:
            raise ValueError("usage: empty <positions>")
        for pos in _positions(cfg, a[0]):
            journal.empty(pos)
    items, lines = journal.occupancy(), ["position  level  sector  content"]
    for pos in range(cfg.positions):
        level, sector = cfg.position_to_level_sector(pos)
        product, laid_on, blocked = items.get(pos, ("-", None, None))
        content = f"{product} {laid_on or ''}".strip() + (f"  BLOCKED: {blocked}" if blocked else "")
        lines.append(f"{pos:8}  {level:5}  {sector:6}  {content}")
    return "\n".join(lines)


def run_command(svc: MotionService, argv: list[str]) -> str:
    d, cfg = svc.d, svc.cfg
    cmd, *a = argv
    if cmd == "status":
        return str(svc.status())
    if cmd == "home":
        return f"homed, at sector {d.home()}"
    if cmd == "goto":
        return f"at sector {d.goto(int(a[0]))}"
    if cmd == "jog":
        return f"pos {d.jog(int(a[0]))} steps from the home edge"
    if cmd == "cfg":
        d.configure({a[0]: a[1]})
        return f"{a[0]} = {a[1]} (temporary, put it into params.json to keep it)"
    if cmd == "next":
        return f"at sector {svc.next_sector()}"
    if cmd == "present":
        lvl = svc.present(int(a[0]))
        return f"position {a[0]} behind flap {lvl}"
    if cmd == "unlock":
        return f"flap {a[0]} unlocked for {d.unlock(int(a[0]), int(a[1]) if len(a) > 1 else 10)} s"
    if cmd == "lock":
        d.lock(int(a[0]))
        return "locked"
    if cmd == "clear":
        d.clear()
        return "cleared"
    if cmd == "disable":
        d.disable()
        return "motor disabled, all locks released"
    if cmd == "events":
        return "\n".join(f"{e.kind} {' '.join(e.args)}" for e in d.poll_events()) or "(none)"
    if cmd == "soak":
        r = svc.soak(int(a[0]) if a else 500)
        lines = [f"{r.moves} moves, {len(r.errors)} errors, {r.duration_s:.1f} s "
                 f"-> {'PASS' if r.ok else 'FAIL'}"]
        lines += [f"  #{i}: {msg}" for i, msg in r.errors[:20]]
        return "\n".join(lines)
    if cmd == "layout":
        return (f"{cfg.levels} levels x {cfg.sectors_per_level} sectors = {cfg.positions} positions, "
                f"{cfg.steps_per_rev} steps/rev")
    if cmd == "help":
        return __doc__ or ""
    raise ValueError(f"unknown command {cmd!r}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Vending machine service CLI")
    ap.add_argument("--sim", action="store_true", help="use the simulator instead of the ESP32")
    ap.add_argument("--port", default="/dev/esp32")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--params", default=str(config_mod.DEFAULT_PARAMS))
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("command", nargs="*", help="run a single command and exit")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO)

    cfg = config_mod.load(args.params)
    journal = Journal(":memory:" if args.sim else config_mod.JOURNAL)
    if args.command and args.command[0] in STOCK_COMMANDS:
        try:
            print(run_stock(journal, cfg, args.command))
            return 0
        except (ValueError, IndexError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        finally:
            journal.close()

    svc, transport = build(args)
    try:
        if args.command:
            print(run_command(svc, args.command))
            return 0
        print(run_command(svc, ["layout"]))
        while True:
            try:
                line = input("service> ").strip()
            except EOFError:
                break
            if not line:
                continue
            if line in ("quit", "exit"):
                break
            try:
                words = shlex.split(line)
                print(run_stock(journal, cfg, words) if words[0] in STOCK_COMMANDS
                      else run_command(svc, words))
            except HalError as e:
                print(f"HAL ERROR: {e.code} {e.msg}")
            except (ValueError, IndexError) as e:
                print(f"error: {e}")
    finally:
        svc.stop_keepalive()
        transport.close()
        journal.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

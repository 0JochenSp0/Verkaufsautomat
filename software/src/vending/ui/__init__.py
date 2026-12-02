"""Customer display: what it shows (View) and how it is drawn (display.Screen). Buttons only, ADR 0011."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class View:
    title: str
    lines: tuple[str, ...] = ()
    qr: str = ""                # content of the QR code
    note: str = ""              # short message, e.g. why a product cannot be bought
    banner: str = ""            # permanent warning, e.g. test mode


def euro(cents: int) -> str:
    return f"{cents // 100},{cents % 100:02d} €"

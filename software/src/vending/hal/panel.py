"""Buttons and LEDs on the Pi GPIOs (electronics/pinout.md), through libgpiod."""

from __future__ import annotations

from datetime import timedelta

import gpiod
from gpiod.line import Bias, Direction, Edge, Value

CHIP = "/dev/gpiochip0"
BUTTONS = {5: "egg", 6: "honey", 13: "cancel"}
LEDS = {"egg": (12, 16), "honey": (20, 21)}         # green, red


class GpioPanel:
    """Holds the lines exclusively, so a second instance of the program cannot start."""

    def __init__(self) -> None:
        self._in = gpiod.request_lines(CHIP, consumer="vending", config={tuple(BUTTONS): gpiod.LineSettings(
            direction=Direction.INPUT, bias=Bias.PULL_UP, active_low=True,
            edge_detection=Edge.RISING, debounce_period=timedelta(milliseconds=30))})
        self._out = gpiod.request_lines(CHIP, consumer="vending", config={
            tuple(pin for pins in LEDS.values() for pin in pins): gpiod.LineSettings(
                direction=Direction.OUTPUT, output_value=Value.INACTIVE)})

    def presses(self) -> list[str]:
        if not self._in.wait_edge_events(timedelta(0)):
            return []
        return [BUTTONS[e.line_offset] for e in self._in.read_edge_events()]

    def led(self, product: str, green: bool, red: bool) -> None:
        pins = LEDS[product]
        self._out.set_values({pins[0]: Value(int(green)), pins[1]: Value(int(red))})

    def close(self) -> None:
        for product in LEDS:
            self.led(product, False, False)
        self._in.release()
        self._out.release()

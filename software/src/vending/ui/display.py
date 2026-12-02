"""Draws a View with pygame, on the Pi directly on KMS (no X, no browser)."""

from __future__ import annotations

import pygame
import segno

from vending.ui import View

BG, FG, NOTE, WARN = (16, 24, 32), (255, 255, 255), (255, 210, 80), (200, 30, 30)
QUIET = 4       # white border of a QR code in modules


class Screen:
    """Sizes follow the screen height, so any small landscape display works."""

    def __init__(self, size: tuple[int, int] = (0, 0)):
        pygame.display.init()
        pygame.font.init()
        self.s = pygame.display.set_mode(size, 0 if any(size) else pygame.FULLSCREEN)
        pygame.mouse.set_visible(False)
        self._last: View | None = None

    def show(self, v: View) -> None:
        pygame.event.pump()
        if v == self._last:
            return
        self._last = v
        w, h = self.s.get_size()
        pad = h // 20
        self.s.fill(BG)
        bottom = h
        if v.banner:
            bottom -= h // 10
            self.s.fill(WARN, (0, bottom, w, h - bottom))
            self._text(v.banner, pad, bottom + h // 50, h // 16, w - 2 * pad)
        if v.note:
            bottom -= h // 8
            self._text(v.note, pad, bottom, h // 12, w - 2 * pad, NOTE)
        width = w - 2 * pad
        if v.qr:
            side = min(bottom - 2 * pad, w // 2)
            width = w - side - 3 * pad
            self._qr(v.qr, w - side - pad, pad, side)
        y = pad + self._text(v.title, pad, pad, h // 8, width) + pad
        for line in v.lines:
            y += self._text(line, pad, y, h // 12, width) + pad // 2
        pygame.display.flip()

    def _text(self, text: str, x: int, y: int, size: int, width: int, color=FG) -> int:
        """One line, made smaller until it fits. Returns its height."""
        img = pygame.font.Font(None, size).render(text, True, color)
        if img.get_width() > width:
            img = pygame.font.Font(None, size * width // img.get_width()).render(text, True, color)
        self.s.blit(img, (x, y))
        return img.get_height()

    def _qr(self, content: str, x: int, y: int, side: int) -> None:
        rows = segno.make(content, error="m", micro=False).matrix
        n = len(rows) + 2 * QUIET
        px = side // n                          # whole pixels per module, else phones struggle
        off = (side - px * n) // 2
        self.s.fill((255, 255, 255), (x + off, y + off, px * n, px * n))
        for r, row in enumerate(rows):
            for c, dark in enumerate(row):
                if dark:
                    self.s.fill((0, 0, 0), (x + off + (c + QUIET) * px, y + off + (r + QUIET) * px, px, px))

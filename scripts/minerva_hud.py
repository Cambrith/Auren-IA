#!/usr/bin/env python3
"""Minerva Voz — orbe no canto inferior direito da tela, sempre presente.

Fala direto com o pipeline de voz pelo socket Unix ($XDG_RUNTIME_DIR/minerva/voice.sock)
e o inicia pelo systemd se ainda não estiver no ar. Em espera, o orbe só respira; ao ouvir
"Minerva" (ou com o atalho Meta+Shift+M, ou um clique no orbe) abre um cartão com a conversa,
que some sozinho depois. Arraste o orbe para mudar de lugar: a posição fica guardada.

  minerva_hud.py              # mostra e já começa a ouvir
  minerva_hud.py --background # só o orbe, em espera (início da sessão)
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import subprocess
import sys
import time
from collections import deque

from pathlib import Path

import numpy as np

from PySide6.QtCore import QEasingCurve, QPoint, QPointF, QPropertyAnimation, QRectF, Qt, QTimer, Property
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
    QRegion,
    QTextDocument,
    QTextLayout,
)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

ROOT = Path(__file__).resolve().parents[1]
UNIT = os.environ.get('MINERVA_VOICE_UNIT', 'minerva-voz-pipeline.service')


def runtime_dir() -> Path:
    base = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    return Path(base) / 'minerva'


VOICE_SOCK = Path(os.environ.get('MINERVA_VOICE_SOCKET') or runtime_dir() / 'voice.sock')
HUD_SOCK = runtime_dir() / 'hud.sock'

FONT = 'Geist'
GREETING = 'Como posso ajudar, Mestre?'

# Só o que importa para quem usa: nada de motor, latência ou detalhes técnicos.
STATE_TEXT = {
    'starting': 'Ouvindo',
    'offline': 'Conectando…',
    'idle': 'Microfone desligado',
    'off': 'Desligada',
    'standby': 'Em espera',
    'listening': 'Ouvindo',
    'thinking': 'Pensando…',
    'tool_call': 'Agindo…',
    'speaking': 'Falando',
}

# Paleta da Minerva (azul-céu) com variações por estado: três tons que giram dentro do orbe.
PALETTES = {
    'listening': ('#38bdf8', '#7dd3fc', '#818cf8'),
    'thinking': ('#818cf8', '#38bdf8', '#c084fc'),
    'tool_call': ('#38bdf8', '#a78bfa', '#fbbf24'),
    'speaking': ('#22d3ee', '#38bdf8', '#5eead4'),
    'starting': ('#64748b', '#94a3b8', '#38bdf8'),
    'offline': ('#64748b', '#94a3b8', '#38bdf8'),
    'idle': ('#475569', '#64748b', '#334155'),
    'standby': ('#7dd3fc', '#818cf8', '#38bdf8'),
}
TEXT = '#f1f5f9'
MUTED = '#8b95a8'
ACCENT = '#38bdf8'


# Aparência por estado. Cores da Minerva: azul-céu, índigo e branco; âmbar só ao usar ferramentas.
LOOKS = {
    #               cor principal  acento       energia vel.  cometa raio
    'standby': dict(c1='#7dd3fc', c2='#818cf8', energy=0.55, speed=0.35, tail=0.9, radius=0.84),
    'listening': dict(c1='#38bdf8', c2='#818cf8', energy=1.0, speed=0.8, tail=1.25, radius=1.0),
    'thinking': dict(c1='#a5b4fc', c2='#c084fc', energy=1.0, speed=2.2, tail=1.6, radius=0.94),
    'tool_call': dict(c1='#7dd3fc', c2='#fbbf24', energy=1.0, speed=1.8, tail=1.5, radius=0.94),
    'speaking': dict(c1='#22d3ee', c2='#7dd3fc', energy=1.15, speed=1.0, tail=1.4, radius=1.0),
    'idle': dict(c1='#64748b', c2='#475569', energy=0.35, speed=0.12, tail=0.7, radius=0.82),
}
LOOKS['starting'] = LOOKS['offline'] = LOOKS['standby']
LOOKS['off'] = LOOKS['idle']

# Órbitas fixas (inclinação, giro do plano, fase, sentido): cinco anéis em ângulos harmônicos.
ORBITS = [(0.30, 0.0, 0.0, 1), (1.05, 1.2, 2.1, -1), (1.35, 2.5, 4.0, 1), (0.70, 3.9, 1.1, -1), (1.55, 5.1, 5.2, 1)]


def _unit_frame(tilt: float, yaw: float) -> tuple[np.ndarray, np.ndarray]:
    """Dois vetores que geram o plano de uma órbita (círculo máximo da esfera)."""
    u = np.array([math.cos(yaw), 0.0, math.sin(yaw)])
    v = np.array([-math.sin(yaw) * math.cos(tilt), math.sin(tilt), math.cos(yaw) * math.cos(tilt)])
    return u, v / np.linalg.norm(v)


class Orb(QWidget):
    """Orbe da Minerva: cometas de luz em órbita ao redor de um núcleo de poeira luminosa.

    Calmo em espera, desperta ao ouvir, acelera ao pensar e pulsa com a própria voz.
    """

    DUST = 240
    SEGS = 22

    def __init__(self, size: int = 84) -> None:
        super().__init__()
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        rng = np.random.default_rng(11)
        d = rng.normal(size=(3, self.DUST))
        d /= np.linalg.norm(d, axis=0)
        self.dust = (d * np.abs(rng.normal(0, 0.38, self.DUST)).clip(0, 0.95)).astype(np.float32)
        self.dust_seed = rng.random(self.DUST).astype(np.float32)
        self.frames = [_unit_frame(t, y) for t, y, _, _ in ORBITS]
        self.cur = {k: (QColor(v) if k in ('c1', 'c2') else v) for k, v in LOOKS['standby'].items()}
        self.state = 'standby'
        self.level = 0.0
        self.want = 0.0
        self.phase = 0.0
        self.spin = 0.0
        self._bloom = 1.0
        self.t0 = self.last = time.monotonic()
        self.tm = 0.0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(50)

    def get_bloom(self) -> float:
        return self._bloom

    def set_bloom(self, v: float) -> None:
        self._bloom = v

    bloom = Property(float, get_bloom, set_bloom)

    def set_state(self, state: str) -> None:
        self.state = state if state in LOOKS else 'standby'
        calm = self.state in ('standby', 'idle', 'starting', 'offline')
        self.timer.setInterval(50 if calm else 25)  # 20 quadros/s em espera, 40 em conversa

    def set_audio(self, level: float, _bins=None) -> None:
        self.want = max(self.want, max(0.0, min(1.0, level)))

    def _tick(self) -> None:
        now = time.monotonic()
        dt = min(0.08, now - self.last)
        self.last = now
        self.tm = now - self.t0
        target = LOOKS[self.state]
        k = 1 - math.exp(-dt * 3.0)
        for key, val in target.items():
            if key in ('c1', 'c2'):
                a, b = self.cur[key], QColor(val)
                self.cur[key] = QColor.fromRgbF(
                    a.redF() + (b.redF() - a.redF()) * k,
                    a.greenF() + (b.greenF() - a.greenF()) * k,
                    a.blueF() + (b.blueF() - a.blueF()) * k,
                )
            else:
                self.cur[key] += (val - self.cur[key]) * k
        want = self.want
        if self.state == 'thinking' or self.state == 'tool_call':
            want = 0.25 + 0.1 * math.sin(self.tm * 3.2)
        elif self.state in ('standby', 'idle', 'starting', 'offline'):
            want = 0.0
        rise = 1 - math.exp(-dt * (28 if want > self.level else 6))
        self.level += (want - self.level) * rise
        self.want *= 0.82
        self.phase += dt * self.cur['speed'] * (1 + self.level * 0.8)
        self.spin += dt * 0.12 * self.cur['speed']
        self.update()

    def _col(self, base: QColor, a: float, white: float = 0.0) -> QColor:
        c = QColor.fromRgbF(
            base.redF() + (1 - base.redF()) * white,
            base.greenF() + (1 - base.greenF()) * white,
            base.blueF() + (1 - base.blueF()) * white,
        )
        c.setAlphaF(max(0.0, min(1.0, a)))
        return c

    def _project(self, pts: np.ndarray, cx: float, cy: float, R: float):
        """Gira a esfera devagar (eixo levemente inclinado) e projeta com um toque de perspectiva."""
        ca, sa = math.cos(self.spin), math.sin(self.spin)
        x = pts[0] * ca + pts[2] * sa
        z = -pts[0] * sa + pts[2] * ca
        ct, st = math.cos(0.32), math.sin(0.32)
        y = pts[1] * ct - z * st
        z2 = pts[1] * st + z * ct
        persp = 3.4 / (3.4 + z2)
        return cx + x * R * persp, cy + y * R * persp, z2

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)
        w = self.width()
        cx = cy = w / 2
        c, lv, tm = self.cur, self.level, self.tm
        e = c['energy']
        R = w * 0.33 * c['radius'] * (1 + lv * 0.10) * self._bloom
        c1, c2 = c['c1'], c['c2']
        center = QPointF(cx, cy)

        # halo: luz suave que respira (cresce com a voz)
        halo = QRadialGradient(center, w / 2)
        halo.setColorAt(0.0, self._col(c1, 0.20 * e + lv * 0.18))
        halo.setColorAt(0.55, self._col(c2, 0.07 * e + lv * 0.06))
        halo.setColorAt(1.0, self._col(c2, 0.0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(halo)
        p.drawEllipse(center, w / 2, w / 2)
        p.setBrush(Qt.BrushStyle.NoBrush)

        # órbitas: anel quase invisível + um cometa de luz percorrendo cada uma
        theta = np.linspace(0, math.tau, 48)
        tail = c['tail'] * (1 + lv * 0.5)
        for i, ((u, v), (_, _, ph, sense)) in enumerate(zip(self.frames, ORBITS)):
            ring = np.outer(u, np.cos(theta)) + np.outer(v, np.sin(theta))
            xs, ys, zs = self._project(ring, cx, cy, R)
            path = QPainterPath(QPointF(float(xs[0]), float(ys[0])))
            for x, y in zip(xs[1:].tolist(), ys[1:].tolist()):
                path.lineTo(x, y)
            p.setPen(QPen(self._col(c1, 0.07 * e), 0.6))
            p.drawPath(path)

            head = ph + sense * self.phase * (1 + i * 0.17)
            a = head - sense * np.linspace(tail, 0, self.SEGS)
            arc = np.outer(u, np.cos(a)) + np.outer(v, np.sin(a))
            xs, ys, zs = self._project(arc, cx, cy, R)
            xs, ys, zs = xs.tolist(), ys.tolist(), zs.tolist()
            for j in range(1, self.SEGS):
                f = j / (self.SEGS - 1)  # 0 cauda … 1 cabeça
                depth = 0.45 + 0.55 * (1 - (zs[j] + 1) / 2)  # atrás fica mais apagado
                alpha = (f ** 1.6) * depth * e * (0.75 + 0.6 * lv)
                pen = QPen(self._col(c1 if i % 2 == 0 else c2, alpha, white=f * 0.55), 0.5 + f * (1.2 + lv * 0.8))
                pen.setCapStyle(Qt.PenCapStyle.FlatCap)
                p.setPen(pen)
                p.drawLine(QPointF(xs[j - 1], ys[j - 1]), QPointF(xs[j], ys[j]))
            # cabeça do cometa: um ponto de luz
            hx, hy, hz = xs[-1], ys[-1], zs[-1]
            spark = QRadialGradient(QPointF(hx, hy), 3.2 + lv * 2)
            spark.setColorAt(0, self._col(c1, (0.9 - 0.4 * (hz + 1) / 2) * e, white=0.7))
            spark.setColorAt(1, self._col(c1, 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(spark)
            p.drawEllipse(QPointF(hx, hy), 3.2 + lv * 2, 3.2 + lv * 2)
            p.setBrush(Qt.BrushStyle.NoBrush)

        # poeira do núcleo: pontos finos, mais densos no centro, cintilando devagar
        xs, ys, zs = self._project(self.dust * (1 + lv * 0.25), cx, cy, R)
        tw = 0.55 + 0.45 * np.sin(tm * 1.7 + self.dust_seed * 40)
        front = 0.4 + 0.6 * (1 - (zs + 1) / 2)
        alphas = (tw * front * (0.35 + 0.5 * e + 0.4 * lv)).clip(0, 1)
        buckets = np.minimum(3, (alphas * 4).astype(int))
        for b in range(4):
            sel = buckets == b
            if not sel.any():
                continue
            p.setPen(QPen(self._col(c1, (b + 0.5) / 4, white=0.45), 1.1))
            p.drawPoints(QPolygonF([QPointF(x, y) for x, y in zip(xs[sel].tolist(), ys[sel].tolist())]))

        # núcleo: luz branca-azulada que acende com a voz
        core_r = R * (0.42 + lv * 0.18)
        core = QRadialGradient(center, core_r)
        core.setColorAt(0.0, self._col(c1, 0.55 * e + lv * 0.35, white=0.85))
        core.setColorAt(0.35, self._col(c1, 0.22 * e + lv * 0.2, white=0.3))
        core.setColorAt(1.0, self._col(c2, 0.0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(core)
        p.drawEllipse(center, core_r, core_r)


class Wave(QWidget):
    """Barras finas que seguem o volume (sua voz ao ouvir, a dela ao falar)."""

    MAX_BARS = 64

    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(26)
        self.setMinimumWidth(140)
        self.history: deque[float] = deque([0.0] * self.MAX_BARS, maxlen=self.MAX_BARS)
        self.active = False
        self.color = QColor(ACCENT)
        self.pending = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(45)
        self._timer.timeout.connect(self._tick)

    def showEvent(self, ev) -> None:
        if not self._timer.isActive():
            self._timer.start()
        super().showEvent(ev)

    def hideEvent(self, ev) -> None:
        self._timer.stop()
        super().hideEvent(ev)

    def push(self, level: float) -> None:
        self.pending = max(self.pending, level)

    def set_state(self, state: str) -> None:
        self.active = state in ('listening', 'speaking')
        self.color = QColor(PALETTES.get(state, PALETTES['starting'])[0])

    def _tick(self) -> None:
        self.history.append(self.pending if self.active else 0.0)
        self.pending *= 0.4
        self.update()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        bw = 2.6
        n = max(12, min(self.MAX_BARS, int((w - 2) // 6)))
        step = (w - bw) / max(1, n - 1)
        bars = list(self.history)[-n:]
        for i, lv in enumerate(bars):
            fade = 0.35 + 0.65 * (i / max(1, n - 1))  # mais recente à direita, mais forte
            bh = max(3.0, min(h - 2, 3.0 + lv * (h - 4) * 1.4))
            col = QColor(self.color)
            col.setAlpha(int(255 * fade * (0.52 if not self.active else 1.0)))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(col)
            x = i * step
            p.drawRoundedRect(QRectF(x, (h - bh) / 2, bw, bh), 1.3, 1.3)


class IconButton(QWidget):
    """Botão redondo com ícone desenhado (sem texto técnico)."""

    def __init__(self, icon: str, tip: str, slot, *, size: int = 34) -> None:
        super().__init__()
        self.icon = icon
        self.slot = slot
        self.on = False
        self.hover = False
        self.setFixedSize(size, size)
        self.setToolTip(tip)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_icon(self, icon: str, on: bool | None = None) -> None:
        self.icon = icon
        if on is not None:
            self.on = on
        self.update()

    def enterEvent(self, _ev) -> None:
        self.hover = True
        self.update()

    def leaveEvent(self, _ev) -> None:
        self.hover = False
        self.update()

    def mousePressEvent(self, ev) -> None:
        ev.accept()  # sem isso o clique "solto" nunca chega a este botão

    def mouseReleaseEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton and self.rect().contains(ev.position().toPoint()):
            self.slot()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        if self.on:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(56, 189, 248, 50 if not self.hover else 75))
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255, 24 if self.hover else 11))
        p.drawEllipse(r)
        col = QColor(ACCENT) if self.on else QColor('#cbd5e1' if self.hover else '#94a3b8')
        pen = QPen(col, 1.65, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        cx, cy = self.width() / 2, self.height() / 2
        getattr(self, f'_draw_{self.icon}')(p, cx, cy, col)

    def _draw_mic(self, p, cx, cy, col, slash=False):
        p.drawRoundedRect(QRectF(cx - 3.5, cy - 8, 7, 11), 3.5, 3.5)
        path = QPainterPath()
        path.moveTo(cx - 6.5, cy - 1)
        path.cubicTo(cx - 6.5, cy + 6, cx + 6.5, cy + 6, cx + 6.5, cy - 1)
        p.drawPath(path)
        p.drawLine(QPointF(cx, cy + 4.5), QPointF(cx, cy + 8))
        if slash:
            p.drawLine(QPointF(cx - 8, cy - 8), QPointF(cx + 8, cy + 8))

    def _draw_mic_off(self, p, cx, cy, col):
        self._draw_mic(p, cx, cy, col, slash=True)

    def _draw_keyboard(self, p, cx, cy, col):
        p.drawRoundedRect(QRectF(cx - 8.5, cy - 5.5, 17, 11), 2.5, 2.5)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        for row, y in enumerate((cy - 2.2, cy + 0.6)):
            for k in range(4):
                p.drawEllipse(QPointF(cx - 4.5 + k * 3 + (row * 1.5 if row else 0) - (0.75 if row else 0), y), 0.85, 0.85)
        p.drawRoundedRect(QRectF(cx - 4, cy + 2.7, 8, 1.5), 0.75, 0.75)

    def _draw_more(self, p, cx, cy, col):
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        for dx in (-5, 0, 5):
            p.drawEllipse(QPointF(cx + dx, cy), 1.5, 1.5)

    def _draw_close(self, p, cx, cy, col):
        p.drawLine(QPointF(cx - 4.5, cy - 4.5), QPointF(cx + 4.5, cy + 4.5))
        p.drawLine(QPointF(cx + 4.5, cy - 4.5), QPointF(cx - 4.5, cy + 4.5))


class StatusDot(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setFixedSize(8, 8)
        self.color = QColor(ACCENT)
        self.phase = 0.0
        self.pulse = True
        self._timer = QTimer(self)
        self._timer.setInterval(45)
        self._timer.timeout.connect(self._tick)

    def showEvent(self, ev) -> None:
        if self.pulse and not self._timer.isActive():
            self._timer.start()
        super().showEvent(ev)

    def hideEvent(self, ev) -> None:
        self._timer.stop()
        super().hideEvent(ev)

    def set_state(self, state: str) -> None:
        self.color = QColor(PALETTES.get(state, PALETTES['starting'])[0])
        self.pulse = state not in ('idle',)
        if not self.pulse:
            self._timer.stop()
        elif self.isVisible() and not self._timer.isActive():
            self._timer.start()

    def _tick(self) -> None:
        self.phase += 0.12
        self.update()

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        col = QColor(self.color)
        col.setAlpha(int(150 + 105 * (0.5 + 0.5 * math.sin(self.phase))) if self.pulse else 140)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawEllipse(QRectF(1, 1, 6, 6))


class Panel(QFrame):
    """Cartão de vidro escuro com leve brilho no topo."""

    _cache: QPixmap | None = None

    def paintEvent(self, _ev) -> None:
        dpr = self.devicePixelRatioF()
        if self._cache is None or self._cache.size() != self.size() * dpr:
            self._cache = QPixmap(self.size() * dpr)
            self._cache.setDevicePixelRatio(dpr)
            self._cache.fill(Qt.GlobalColor.transparent)
            self._draw(QPainter(self._cache))
        QPainter(self).drawPixmap(0, 0, self._cache)

    def _draw(self, p: QPainter) -> None:
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(r, 24, 24)
        bg = QLinearGradient(r.topLeft(), r.bottomLeft())
        bg.setColorAt(0.0, QColor(22, 28, 44, 248))
        bg.setColorAt(1.0, QColor(11, 14, 24, 250))
        p.fillPath(path, bg)
        sheen = QRadialGradient(QPointF(r.width() * 0.22, 0), r.width() * 0.6)
        sheen.setColorAt(0.0, QColor(56, 189, 248, 26))
        sheen.setColorAt(1.0, QColor(56, 189, 248, 0))
        p.fillPath(path, sheen)
        border = QLinearGradient(r.topLeft(), r.bottomLeft())
        border.setColorAt(0.0, QColor(255, 255, 255, 40))
        border.setColorAt(1.0, QColor(255, 255, 255, 10))
        p.setPen(QPen(border, 1))
        p.drawPath(path)
        p.end()


CONFIG = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'minerva' / 'hud.json'
ACTIVE = ('listening', 'thinking', 'tool_call', 'speaking')
MAX_STEPS = 4  # passos da tarefa à vista no cartão
CAPTION = 260  # fala longa: enquanto ela fala, mostra só o final, como uma legenda
FULL_MAX_H = 280  # resposta inteira depois da fala: acima disso, rola dentro do cartão

_GLUED = re.compile(r'([.!?…])(?=[A-ZÁÉÍÓÚÂÊÔÃÕÀÇ])')  # "prompt.Agora" → "prompt. Agora"
_SENTENCE = re.compile(r'(?<=[.!?…])\s+')
_MD_BOLD = re.compile(r'\*\*(.+?)\*\*|__(.+?)__')
_MD_CODE = re.compile(r'`([^`\n]+)`')
_LONG_TOKEN = re.compile(r'\S{27,}')


def _font(px: int, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    f = QFont(FONT)
    f.setPixelSize(px)
    f.setWeight(weight)
    return f


def _break_long_tokens(escaped: str) -> str:
    """Insere <wbr> em URLs ou caminhos muito longos para nunca estourar a largura do cartão."""
    def split_tok(m: re.Match) -> str:
        tok = m.group(0)
        chunks = [tok[i:i + 20] for i in range(0, len(tok), 20)]
        return '<wbr>'.join(chunks)

    return _LONG_TOKEN.sub(split_tok, escaped)


def format_answer_html(text: str) -> str:
    """Formata a fala/resposta em HTML limpo, sem asteriscos crus e com quebra de linha estável."""
    clean = str(text or '').replace('\r\n', '\n').strip()
    if not clean:
        clean = '…'
    clean = _MD_BOLD.sub(lambda m: m.group(1) or m.group(2), clean)
    clean = _MD_CODE.sub(r'\1', clean)
    clean = re.sub(r'(?m)^#{1,6}\s+', '', clean)
    clean = re.sub(r'\n{3,}', '\n\n', clean)
    paras = [p.strip() for p in clean.split('\n\n') if p.strip()]
    if not paras:
        paras = ['…']
    blocks = []
    for idx, para in enumerate(paras):
        lines = [' '.join(ln.split()) for ln in para.split('\n')]
        lines = [ln for ln in lines if ln]
        joined = '<br>'.join(_break_long_tokens(html.escape(ln)) for ln in lines)
        margin = '0' if idx == len(paras) - 1 else '0 0 8px 0'
        blocks.append(f'<p style="margin:{margin}; line-height:148%;">{joined}</p>')
    return ''.join(blocks)


def _norm(s: str) -> str:
    return ' '.join(re.sub(r'[^\w\s]', ' ', s.lower()).split())


def elide_lines(text: str, font: QFont, width: int, lines: int = 2) -> str:
    """Texto em no máximo `lines` linhas, quebrando por palavras, com reticências no fim."""
    text = ' '.join(text.split())
    layout = QTextLayout(text, font)
    layout.beginLayout()
    starts: list[int] = []
    while len(starts) <= lines:
        line = layout.createLine()
        if not line.isValid():
            break
        line.setLineWidth(width)
        starts.append(line.textStart())
    layout.endLayout()
    if len(starts) <= lines:
        return text
    last = starts[lines - 1]
    return text[:last] + QFontMetrics(font).elidedText(text[last:], Qt.TextElideMode.ElideRight, width - 4)


def speech_parts(raw: str, breaks: list[int]) -> list[str]:
    """A fala dela em trechos (um por ida às ferramentas): sem frases coladas nem repetidas."""
    cuts = [0] + sorted({b for b in breaks if 0 < b < len(raw)}) + [len(raw)]
    seen: list[str] = []
    parts: list[str] = []
    for i, (a, b) in enumerate(zip(cuts, cuts[1:])):
        chunk = ' '.join(raw[a:b].split())
        if not chunk:
            continue
        sents = _SENTENCE.split(_GLUED.sub(r'\1 ', chunk))
        keep = []
        for j, sent in enumerate(sents):
            n = _norm(sent)
            if not n or n in seen:  # o Gemini às vezes repete depois da ferramenta o que já disse
                continue
            arriving = i == len(cuts) - 2 and j == len(sents) - 1 and not sent.rstrip()[-1:] in '.!?…'
            if arriving and any(o.startswith(n) for o in seen):
                continue  # frase ainda chegando que, até aqui, só repete uma já dita
            seen.append(n)
            keep.append(sent)
        if keep and parts and parts[-1][-1:] not in '.!?…:':
            parts[-1] += ' ' + ' '.join(keep)  # a transcrição chega atrasada: a frase continua
        elif keep:
            parts.append(' '.join(keep))
    return parts


def caption(parts: list[str], limit: int = CAPTION) -> str:
    """Os trechos mais recentes que cabem; um trecho longo demais mostra só o seu final."""
    if not parts:
        return ''
    shown: list[str] = []
    for part in reversed(parts):
        if shown and sum(map(len, shown)) + len(part) > limit:
            break
        shown.insert(0, part)
    if len(shown[0]) > limit:
        sents = _SENTENCE.split(shown[0])
        while len(sents) > 1 and len(' '.join(sents)) > limit:
            sents.pop(0)  # começa numa frase inteira, sempre que possível
        text = ' '.join(sents)
        if len(text) > limit:
            cut = text[-limit:]
            text = cut[cut.find(' ') + 1:] if ' ' in cut else cut
        shown[0] = '…' + text
    elif len(shown) < len(parts):
        shown[0] = '…' + shown[0]
    return '\n\n'.join(shown)


class Hud(QWidget):
    """Orbe no canto da tela; o cartão com a conversa aparece só enquanto ela atende."""

    ORB = 88
    GAP = 10
    BUBBLE_W = 396
    M = 20  # margem para sombra e brilho

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle('Minerva')
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

        self.state = 'offline'
        self.wake = False
        self.want_listen = False
        self.started_unit_at = 0.0
        self.reply = ''  # fala dela no turno, como chega do serviço
        self._seg_mode = False  # o serviço manda o número do trecho em cada pedaço da fala
        self._last_seg: int | None = None
        self.breaks: list[int] = []  # onde, dentro de self.reply, ela parou para usar uma ferramenta
        self.steps: list[str] = []  # passos da tarefa atual ("Olhando…", "Clicando em…")
        self.buf = b''
        self.press_at: QPoint | None = None
        self.offset = self._load_offset()  # distância do canto inferior direito da tela
        self.screen_ref = QGuiApplication.primaryScreen()

        self.bubble = Panel(self)
        self.orb = Orb(self.ORB)
        self.orb.setParent(self)
        self._shadow: QPixmap | None = None

        self.dot = StatusDot()
        self.status = QLabel(STATE_TEXT['offline'])
        self.status.setFont(_font(12, QFont.Weight.Medium))
        self.status.setStyleSheet(f"color:{MUTED};")
        self.name = QLabel('Minerva')
        self.name.setFont(_font(13, QFont.Weight.DemiBold))
        self.name.setStyleSheet(f"color:{TEXT};")
        self.user = QLabel('')  # o que o Mestre disse: citação discreta, no máximo duas linhas
        self.user.setFont(_font(13))
        self.user.setWordWrap(True)
        self.user.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.user.setStyleSheet(
            f"color:{MUTED};"
            "border:none; border-left:2px solid rgba(56,189,248,0.35); padding:1px 0 1px 10px;"
        )
        self.user.hide()
        self.steps_lbl = QLabel('')  # passos da tarefa, o mais recente embaixo
        self.steps_lbl.setFont(_font(12))
        self.steps_lbl.setWordWrap(True)
        self.steps_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.steps_lbl.setStyleSheet(f"color:{MUTED};")
        self.steps_lbl.hide()
        self.answer = QLabel(format_answer_html(GREETING))
        self.answer.setFont(_font(15))
        self.answer.setTextFormat(Qt.TextFormat.RichText)
        self.answer.setWordWrap(True)
        self.answer.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.answer.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.answer.setStyleSheet(f"color:{TEXT}; background:transparent;")
        # a resposta fica numa área com rolagem discreta: legenda enquanto ela fala, inteira depois
        self.answer_box = QScrollArea()
        self.answer_box.setWidget(self.answer)
        self.answer_box.setWidgetResizable(True)
        self.answer_box.setFrameShape(QFrame.Shape.NoFrame)
        self.answer_box.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.answer_box.setStyleSheet(
            "QScrollArea{background:transparent;} QScrollArea > QWidget > QWidget{background:transparent;}"
            "QScrollBar:vertical{background:transparent; width:6px; margin:0;}"
            "QScrollBar::handle:vertical{background:rgba(255,255,255,0.20); border-radius:3px; min-height:24px;}"
            "QScrollBar::add-line, QScrollBar::sub-line{height:0;} QScrollBar::add-page, QScrollBar::sub-page{background:none;}"
        )

        self.input = QLineEdit()
        self.input.setFont(_font(14))
        self.input.setPlaceholderText('Escreva para a Minerva…')
        self.input.returnPressed.connect(self._send_text)
        self.input.setStyleSheet(
            f"QLineEdit{{background:rgba(255,255,255,0.05); color:{TEXT}; border:1px solid rgba(255,255,255,0.08);"
            "border-radius:12px; padding:9px 12px;"
            "selection-background-color:rgba(56,189,248,0.35);}"
            "QLineEdit:focus{border:1px solid rgba(56,189,248,0.45);}"
        )
        self.input.hide()

        self.wave = Wave()
        self.kbd_btn = IconButton('keyboard', 'Escrever', self._toggle_input, size=34)
        self.mic_btn = IconButton('mic', 'Desligar o microfone', self._toggle_mic, size=34)
        self.more_btn = IconButton('more', 'Mais opções', self._menu, size=34)
        self.close_btn = IconButton('close', 'Fechar (Esc)', self.dismiss, size=28)

        self.options = QFrame()
        self.options.setStyleSheet('QFrame{background:transparent;}')
        self.opt_copy = self._pill('Copiar')
        self.opt_copy.clicked.connect(self._copy)
        self.opt_full = self._pill('Abrir Minerva')
        self.opt_full.clicked.connect(self._open_full)
        opt_l = QHBoxLayout(self.options)
        opt_l.setContentsMargins(0, 0, 0, 0)
        opt_l.setSpacing(6)
        opt_l.addStretch(1)
        opt_l.addWidget(self.opt_copy)
        opt_l.addWidget(self.opt_full)
        self.options.hide()

        self.sep = QFrame()
        self.sep.setFixedHeight(1)
        self.sep.setStyleSheet('background:rgba(255,255,255,0.06); border:none;')

        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(self.name)
        head.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.status)
        head.addStretch(1)
        head.addWidget(self.close_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        bottom.addWidget(self.wave, 1, Qt.AlignmentFlag.AlignVCenter)
        bottom.addWidget(self.kbd_btn)
        bottom.addWidget(self.mic_btn)
        bottom.addWidget(self.more_btn)
        inner = QVBoxLayout(self.bubble)
        inner.setContentsMargins(18, 14, 18, 14)
        inner.setSpacing(10)
        inner.addLayout(head)
        inner.addWidget(self.user)
        inner.addWidget(self.steps_lbl)
        inner.addWidget(self.answer_box)
        inner.addWidget(self.input)
        inner.addWidget(self.options)
        inner.addWidget(self.sep)
        inner.addLayout(bottom)
        self.bubble.setFixedWidth(self.BUBBLE_W)
        self.bubble.hide()

        self.sock = QLocalSocket(self)
        self.sock.readyRead.connect(self._read)
        self.sock.connected.connect(lambda: self.retry.stop())
        self.sock.disconnected.connect(self._on_disconnected)
        self.sock.errorOccurred.connect(lambda _e: None)
        self.retry = QTimer(self)
        self.retry.setInterval(1000)
        self.retry.timeout.connect(self._try_connect)

        self.fade = QTimer(self)  # depois de atender, o cartão some sozinho
        self.fade.setSingleShot(True)
        self.fade.timeout.connect(self._maybe_fold)
        self.save_pos = QTimer(self)
        self.save_pos.setSingleShot(True)
        self.save_pos.timeout.connect(self._save_anchor)

        self.bloom = QPropertyAnimation(self.orb, b'bloom', self)
        self.bloom.setDuration(220)
        self.bloom.setStartValue(0.85)
        self.bloom.setEndValue(1.0)
        self.bloom.setEasingCurve(QEasingCurve.Type.OutCubic)

        app = QGuiApplication.instance()
        app.screenAdded.connect(self._watch_screen)
        app.screenRemoved.connect(lambda _s: self._replace())
        app.primaryScreenChanged.connect(lambda _s: self._replace())
        for scr in app.screens():
            self._watch_screen(scr)

        self._relayout()
        self._try_connect()

    # -- posição: canto inferior direito (ou onde o Mestre arrastou) ------------------------
    # A posição é guardada como distância do canto da tela (não em pixels absolutos), e a tela
    # é a que o Mestre está usando: troca de monitor, resolução ou painel não a tira do lugar.
    def _load_offset(self) -> QPoint:
        try:
            d = json.loads(CONFIG.read_text())
            return QPoint(max(0, int(d['dx'])), max(0, int(d['dy'])))
        except (OSError, ValueError, KeyError, TypeError):
            return QPoint(6, 6)

    def _save_anchor(self) -> None:
        self.dragged = False
        orb = self.orb.geometry().translated(self.frameGeometry().topLeft())
        scr = QGuiApplication.screenAt(orb.center()) or self.screen_ref or QGuiApplication.primaryScreen()
        self.screen_ref = scr
        g, f = scr.availableGeometry(), self.frameGeometry()
        self.offset = QPoint(max(0, g.right() - f.right()), max(0, g.bottom() - f.bottom()))
        try:
            CONFIG.parent.mkdir(parents=True, exist_ok=True)
            CONFIG.write_text(json.dumps({'dx': self.offset.x(), 'dy': self.offset.y()}))
        except OSError:
            pass

    def _anchor(self) -> QPoint:
        screens = QGuiApplication.screens()
        if self.screen_ref not in screens:
            self.screen_ref = QGuiApplication.primaryScreen()
        g = self.screen_ref.availableGeometry()
        size = self.ORB + 2 * self.M  # o orbe sempre inteiro dentro da tela
        x = min(max(g.right() - self.offset.x(), g.left() + size - 1), g.right())
        y = min(max(g.bottom() - self.offset.y(), g.top() + size - 1), g.bottom())
        return QPoint(x, y)

    def _watch_screen(self, scr) -> None:
        scr.availableGeometryChanged.connect(lambda _g: self._replace())
        scr.geometryChanged.connect(lambda _g: self._replace())
        self._replace()

    def _replace(self) -> None:
        QTimer.singleShot(300, self._relayout)  # deixa o KWin terminar de reorganizar as telas

    def _follow_user(self) -> None:
        """Vai para a tela que o Mestre está usando (a ativa no KWin)."""
        if len(QGuiApplication.screens()) <= 1:
            return
        name = ''
        try:
            out = subprocess.run(
                ['qdbus6', 'org.kde.KWin', '/KWin', 'org.kde.KWin.activeOutputName'],
                capture_output=True, text=True, timeout=0.5,
            )
            name = out.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        for scr in QGuiApplication.screens():
            if scr.name() == name and scr is not self.screen_ref:
                self.screen_ref = scr
                break

    def moveEvent(self, ev) -> None:
        if self.isVisible() and getattr(self, 'dragged', False) and not getattr(self, '_placing', False):
            self.save_pos.start(500)
        super().moveEvent(ev)

    def _relayout(self) -> None:
        m, orb = self.M, self.ORB
        show = self.bubble.isVisible()
        bh = 0
        if show:
            self._fit_answer()  # a área da resposta acompanha o texto (até a altura máxima)
            self.bubble.layout().activate()
            bh = self.bubble.layout().totalHeightForWidth(self.BUBBLE_W) if self.bubble.layout().hasHeightForWidth() else self.bubble.sizeHint().height()
            bh = max(bh, self.bubble.minimumSizeHint().height())
        w = (self.BUBBLE_W if show else orb) + 2 * m
        h = m + (bh + self.GAP if show else 0) + orb + m
        if show:
            self.bubble.setGeometry(m, m, self.BUBBLE_W, bh)
        self.orb.move(w - m - orb, h - m - orb)
        self._placing = True
        self.setFixedSize(w, h)
        anchor = self._anchor()
        self.move(anchor.x() - w + 1, anchor.y() - h + 1)
        self._placing = False
        # só o orbe e o cartão recebem cliques; o resto deixa passar para as janelas de baixo
        if getattr(self, 'tucked', False) and not show:
            self.setMask(QRegion(0, 0, 1, 1))  # escondido: os cliques passam direto
            return
        region = QRegion(self.orb.geometry().adjusted(4, 4, -4, -4), QRegion.RegionType.Ellipse)
        if show:
            spath = QPainterPath()
            spath.addRoundedRect(QRectF(self.bubble.geometry()).adjusted(-12, -10, 12, 16), 34, 34)
            region += QRegion(spath.toFillPolygon().toPolygon())
        self.setMask(region)
        self._shadow = None
        self.update()

    def paintEvent(self, _ev) -> None:
        if not self.bubble.isVisible():
            return
        if self._shadow is None or self._shadow.size() != self.size():
            self._shadow = QPixmap(self.size())
            self._shadow.fill(Qt.GlobalColor.transparent)
            sp = QPainter(self._shadow)
            sp.setRenderHint(QPainter.RenderHint.Antialiasing)
            sp.setPen(Qt.PenStyle.NoPen)
            r = QRectF(self.bubble.geometry()).translated(0, 3)
            steps = 11
            for i in range(steps):
                grow = steps - i
                alpha = int(2 + 10 * (i / steps) ** 2.2)
                sp.setBrush(QColor(0, 0, 0, alpha))
                sp.drawRoundedRect(r.adjusted(-grow, -grow * 0.65, grow, grow * 1.05), 24 + grow, 24 + grow)
            sp.end()
        QPainter(self).drawPixmap(0, 0, self._shadow)

    # -- cartão ------------------------------------------------------------------------------
    def _unfold(self) -> None:
        if getattr(self, 'tucked', False):
            self.tucked = False
            self.orb.show()
            self.orb.timer.start()
        self.fade.stop()
        if not self.bubble.isVisible():
            self.bubble.show()
            self.bloom.start()
        self._relayout()
        self.raise_()
        self.repaint()

    def _fold(self) -> None:
        self.fade.stop()
        self.bubble.hide()
        self.input.hide()
        self.options.hide()
        self.kbd_btn.set_icon('keyboard', on=False)
        self.more_btn.set_icon('more', on=False)
        self._hide_orb()  # fim da conversa: some de novo e fica só ouvindo o nome

    def _maybe_fold(self) -> None:
        busy = self.state in ACTIVE
        typing = self.input.isVisible() and (self.input.hasFocus() or self.input.text())
        if busy or typing or self.options.isVisible() or self.bubble.underMouse():
            self.fade.start(4000)
            return
        self._fold()

    # -- mouse: clique no orbe atende; arrastar move ---------------------------------------
    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.RightButton and self.orb.geometry().contains(ev.position().toPoint()):
            self.tuck()  # botão direito: some do canto (volta pelo atalho ou dizendo "Minerva")
            ev.accept()
            return
        if ev.button() == Qt.MouseButton.LeftButton:
            self.press_at = ev.position().toPoint()
            ev.accept()
            return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev) -> None:
        if self.press_at is not None and (ev.position().toPoint() - self.press_at).manhattanLength() > 5:
            self.press_at = None
            if self.windowHandle() is not None:
                self.dragged = True  # só arrasto do Mestre muda a posição guardada
                self.windowHandle().startSystemMove()
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev) -> None:
        if self.press_at is not None and self.orb.geometry().contains(self.press_at):
            self.open_text()
        self.press_at = None
        super().mouseReleaseEvent(ev)

    def keyPressEvent(self, ev) -> None:
        if ev.key() == Qt.Key.Key_Escape:
            if self.options.isVisible():
                self._menu()
            elif self.input.isVisible() and self.input.text():
                self.input.clear()
            else:
                self.dismiss()
        else:
            super().keyPressEvent(ev)

    def _pill(self, label: str, checkable: bool = False, tip: str = '') -> QPushButton:
        b = QPushButton(label)
        b.setCheckable(checkable)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        if tip:
            b.setToolTip(tip)
        b.setStyleSheet(
            f"QPushButton{{background:transparent; color:#aab4c5; border:none; border-radius:9px;"
            f"padding:6px 10px; font-family:'{FONT}'; font-size:12px;}}"
            "QPushButton:hover{color:#f1f5f9; background:rgba(255,255,255,0.06);}"
            "QPushButton:checked{color:#e0f2fe; background:rgba(56,189,248,0.20);}"
            "QPushButton:disabled{color:#4b5566;}"
            if checkable
            else f"QPushButton{{background:rgba(255,255,255,0.05); color:#cbd5e1; border:1px solid rgba(255,255,255,0.07);"
            f"border-radius:11px; padding:7px 11px; font-family:'{FONT}'; font-size:12px;}}"
            "QPushButton:hover{background:rgba(255,255,255,0.10); color:#ffffff;}"
            "QPushButton:disabled{color:#4b5566;}"
        )
        return b

    # -- ciclo ----------------------------------------------------------------------------------
    def summon(self) -> None:
        """Atalho ou clique no orbe."""
        if self.state in ('thinking', 'tool_call', 'speaking'):
            self._cmd({'cmd': 'interrupt'})
            return
        if self.state == 'listening':
            self.dismiss()
            return
        self._untuck()
        self._follow_user()
        self._new_turn()
        self.answer.setText(format_answer_html(GREETING))
        self._hide_input()
        self._unfold()
        if self.sock.state() == QLocalSocket.LocalSocketState.ConnectedState:
            self._cmd({'cmd': 'listen'})
        else:
            self.want_listen = True
            self._try_connect()

    def above_fullscreen(self) -> None:
        """Põe a janela na camada de avisos críticos do KWin, acima de jogos e vídeos em tela cheia.

        O KWin só lê o tipo da janela quando ela aparece; por isso a janela é escondida e mostrada
        de novo depois de trocar o tipo.
        """
        wid = str(int(self.winId()))
        try:
            subprocess.run(['xdotool', 'windowunmap', '--sync', wid], timeout=2, check=False)
            subprocess.run(
                ['xprop', '-id', wid, '-f', '_NET_WM_WINDOW_TYPE', '32a', '-set',
                 '_NET_WM_WINDOW_TYPE', '_KDE_NET_WM_WINDOW_TYPE_CRITICAL_NOTIFICATION'],
                timeout=2, check=False,
            )
            subprocess.run(['xdotool', 'windowmap', '--sync', wid], timeout=2, check=False)
            # escondida e mostrada de novo, a janela perde o "fora da barra de tarefas": pede de volta
            # ao KWin (com a janela já visível, que é quando ele aceita o pedido)
            for state in ('SKIP_TASKBAR', 'SKIP_PAGER'):
                subprocess.run(['xdotool', 'windowstate', '--add', state, wid], timeout=2, check=False)
        except (OSError, subprocess.SubprocessError):
            pass  # sem xdotool/xprop: continua como janela "sempre no topo"
        self._relayout()

    def tuck(self) -> None:
        """Tira o orbe da tela; ela continua esperando pelo nome e pelo atalho."""
        if self.bubble.isVisible():
            self.dismiss()  # dismiss → _fold → _hide_orb
        else:
            self._hide_orb()

    def _hide_orb(self) -> None:
        self.tucked = True
        self.orb.hide()
        self.orb.timer.stop()
        self._relayout()

    def _untuck(self) -> None:
        if getattr(self, 'tucked', False):
            self.tucked = False
            self.orb.show()
            self.orb.timer.start()
            self._relayout()

    def open_text(self) -> None:
        """Clique no orbe: abre o cartão já com o campo de texto (sem depender do microfone)."""
        if self.state in ('thinking', 'tool_call', 'speaking'):
            self._cmd({'cmd': 'interrupt'})
            return
        if self.bubble.isVisible() and not self.input.text():
            self.dismiss()
            return
        if not self.bubble.isVisible():
            self._new_turn()
            self.answer.setText(format_answer_html('Escreva ou fale, Mestre.'))
        if self.sock.state() != QLocalSocket.LocalSocketState.ConnectedState:
            self._try_connect()
        if not self.input.isVisible():
            self._toggle_input()
        else:
            self._unfold()
            self.activateWindow()
            self.input.setFocus()

    def dismiss(self) -> None:
        """Fecha o cartão; ela volta a esperar pelo nome (ou só silencia, sem palavra de ativação).
        Desligada ("Minerva, desligue"), continua desligada."""
        if self.state != 'off':
            self._cmd({'cmd': 'standby' if self.wake else 'pause'})
        self._fold()

    def _try_connect(self) -> None:
        if self.sock.state() != QLocalSocket.LocalSocketState.UnconnectedState:
            return
        if not VOICE_SOCK.exists() and time.monotonic() - self.started_unit_at > 30:
            self.started_unit_at = time.monotonic()
            subprocess.Popen(
                ['systemctl', '--user', 'start', '--no-block', UNIT],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        self.sock.connectToServer(str(VOICE_SOCK))
        if not self.retry.isActive():
            self.retry.start()

    def _on_disconnected(self) -> None:
        self.buf = b''
        self._set_state('offline')
        self.retry.start()

    def _cmd(self, payload: dict) -> None:
        if self.sock.state() == QLocalSocket.LocalSocketState.ConnectedState:
            self.sock.write((json.dumps(payload) + '\n').encode('utf-8'))
            self.sock.flush()

    def _read(self) -> None:
        self.buf += bytes(self.sock.readAll())
        while b'\n' in self.buf:
            line, self.buf = self.buf.split(b'\n', 1)
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            self._event(ev)

    def _new_turn(self) -> None:
        """Pedido novo: some o que foi dito e feito no pedido anterior."""
        self.reply, self.breaks, self.steps = '', [], []
        self._last_seg = None
        self.user.hide()
        self.steps_lbl.hide()
        self._answer_visible(True)

    def _answer_visible(self, on: bool) -> None:
        self.answer.setVisible(on)
        self.answer_box.setVisible(on)

    def _fit_answer(self) -> None:
        """Mede exatamente a altura pelo QTextDocument (até FULL_MAX_H; além disso ativa rolagem)."""
        inner_w = self.BUBBLE_W - 36  # margens laterais 18 + 18
        doc = QTextDocument()
        doc.setDocumentMargin(0)
        doc.setDefaultFont(self.answer.font())
        doc.setHtml(self.answer.text())
        doc.setTextWidth(inner_w)
        h = math.ceil(doc.size().height())
        if h > FULL_MAX_H:
            doc.setTextWidth(inner_w - 10)  # reserva largura da barra de rolagem (6 px + folga)
            h = math.ceil(doc.size().height())
        self.answer_box.setFixedHeight(max(22, min(h, FULL_MAX_H) + 4))

    def _speech(self) -> list[str]:
        return speech_parts(self.reply, self.breaks)

    def _show_answer(self, text: str) -> None:
        """Recado dela (erro, aviso), fora da fala."""
        self.answer.setText(format_answer_html(text.strip() or '…'))
        self._answer_visible(True)
        if self.bubble.isVisible():
            self._relayout()

    def _render(self) -> None:
        """Redesenha passos e fala: o que ela fez numa lista curta, embaixo só o que ela falou."""
        if self.steps:
            font = self.steps_lbl.font()
            fm = QFontMetrics(font)
            width = self.BUBBLE_W - 36 - fm.horizontalAdvance('✓') - 14
            live = self.state == 'tool_call'
            rows = []
            shown = self.steps[-MAX_STEPS:]
            for i, step in enumerate(shown):
                text = html.escape(fm.elidedText(step, Qt.TextElideMode.ElideRight, width))
                if step.startswith('Erro:'):
                    rows.append(f"<span style='color:#ffad94'>{text}</span>")
                elif live and i == len(shown) - 1:
                    rows.append(f"<span style='color:{ACCENT}'>•</span>&nbsp;&nbsp;<span style='color:#cbd5e1'>{text}</span>")
                else:
                    rows.append(f"<span style='color:#5eead4'>·</span>&nbsp;&nbsp;{text}")
            self.steps_lbl.setText("<div style='line-height:150%'>" + '<br>'.join(rows) + '</div>')
            self.steps_lbl.show()
        else:
            self.steps_lbl.hide()
        parts = self._speech()
        done = True
        if parts:
            done = self.state not in ('speaking', 'thinking', 'tool_call')
            # falando: legenda curta do que ela diz agora; terminou: a resposta inteira, em parágrafos
            self.answer.setText(format_answer_html('\n\n'.join(parts) if done else caption(parts)))
            self._answer_visible(True)
        elif self.steps:
            self._answer_visible(False)  # ainda sem fala: os passos já dizem o que ela está fazendo
        else:
            self.answer.setText(format_answer_html('…'))
            self._answer_visible(True)
        if self.bubble.isVisible():
            self._relayout()
            sb = self.answer_box.verticalScrollBar()
            QTimer.singleShot(0, lambda: sb.setValue(0 if done else sb.maximum()))

    def _add_step(self, detail: str) -> None:
        detail = ' '.join(detail.split()).rstrip('….').strip()
        if not self._seg_mode and len(self.reply) and (not self.breaks or self.breaks[-1] != len(self.reply)):
            self.breaks.append(len(self.reply))  # a fala de depois da ferramenta é outro trecho
        if detail and (not self.steps or self.steps[-1] != detail):
            self.steps.append(detail)
        self._render()

    def _event(self, ev: dict) -> None:
        t = ev.get('t')
        if t == 'snapshot':
            self.wake = bool(ev.get('wake'))
            self._set_state(ev.get('state', 'idle'))
            if self.want_listen:
                self.want_listen = False
                self._cmd({'cmd': 'listen'})
        elif t == 'state':
            self._set_state(ev.get('state', ''))
            if ev.get('state') == 'tool_call':
                # o que ela está fazendo, em português ("Clicando em “Enviar”"), vira um passo da lista
                self._add_step(str(ev.get('detail') or ''))
        elif t == 'wake':
            self._new_turn()
            self._follow_user()
            self.status.setText(STATE_TEXT['listening'])
            self.orb.set_state('listening')
            self.wave.set_state('listening')
            self.dot.set_state('listening')
            self.answer.setText(format_answer_html('Pode falar, Mestre.'))
            self._hide_input()
            self._unfold()
        elif t == 'mic' and not ev.get('ok') and self.bubble.isVisible():
            # sem microfone: avisa e deixa o campo de texto pronto
            self.answer.setText(format_answer_html('Não estou ouvindo o microfone. Escreva, Mestre.'))
            if not self.input.isVisible():
                self._toggle_input()
            else:
                self._relayout()
        elif t == 'level':
            lv = float(ev.get('level') or 0)
            self.orb.set_audio(lv)
            if self.bubble.isVisible():
                self.wave.push(lv)
        elif t == 'transcript' and ev.get('role') == 'user':
            text = ' '.join(str(ev.get('text') or '').split())
            if not ev.get('update'):
                self._new_turn()
            if text:
                self.user.ensurePolished()
                self.user.setToolTip(text)
                self.user.setText(elide_lines(text, self.user.font(), self.BUBBLE_W - 36 - 14))
                self.user.show()
            self._render()
        elif t == 'reply_start':
            self.reply, self.breaks, self.steps = '', [], []
            self._last_seg = None
            self._render()
        elif t == 'reply':
            self.reply += ev.get('delta', '')
            if 'breaks' in ev:  # o serviço diz onde começa cada trecho (fim de frase depois da ferramenta)
                self._seg_mode = True
                self.breaks = [b for b in ev['breaks'] if 0 < b <= len(self.reply)]
            self._render()
        elif t == 'reply_done':
            text = ev.get('text') or ''
            if text.strip() != self.reply.strip():  # o serviço manda a fala inteira: vale a dele
                self.reply = text
                self.breaks = [b for b in self.breaks if b < len(text)]
            if 'breaks' in ev:
                self.reply, self.breaks = text, list(ev['breaks'])
            self._render()
        elif t == 'bye':  # "desligue": encerra na hora, sem deixar o cartão na tela
            self.reply, self.steps = '', []
            self._fold()
        elif t == 'action_error':
            self._add_step(str(ev.get('msg') or 'Ação não confirmada'))
        elif t == 'error':
            self._show_answer(ev.get('msg') or 'Desculpe, Mestre, não consegui agora. Pode repetir?')

    def _set_state(self, state: str) -> None:
        if not state:
            return
        prev, self.state = self.state, state
        if prev in ('speaking', 'thinking', 'tool_call') and state not in ('speaking', 'thinking', 'tool_call') and self.reply:
            QTimer.singleShot(0, self._render)  # terminou de falar: mostra a resposta inteira
        self.status.setText(STATE_TEXT.get(state, ''))
        self.orb.set_state(state)
        self.wave.set_state(state)
        self.dot.set_state(state)
        muted = state in ('idle', 'off')
        self.mic_btn.set_icon('mic_off' if muted else 'mic', on=not muted)
        self.mic_btn.setToolTip('Ligar o microfone' if muted else 'Desligar o microfone')
        self.orb.setToolTip(
            'Minerva · microfone desligado' if muted
            else 'Minerva · diga "Minerva" ou clique' if state in ('standby', 'offline', 'starting')
            else 'Minerva'
        )
        if self.steps and (prev == 'tool_call') != (state == 'tool_call'):
            self._render()  # o passo em andamento vira concluído (ou volta a andar)
        if state in ACTIVE:
            self._unfold()
        elif state == 'off' and prev != 'off':
            if self.bubble.isVisible():  # avisa e some sozinha
                self._new_turn()
                self._hide_input()
                self._show_answer('Desligada. Para me chamar de novo, use Meta+Shift+M.')
                self.fade.start(4000)
            else:
                self._fold()
        elif prev in ACTIVE and self.bubble.isVisible():
            # deixa a última resposta à vista: mais tempo para ler uma resposta longa (até 20 s)
            self.fade.start(int(min(20000, 6000 + 25 * len(self.reply))))

    # -- ações ----------------------------------------------------------------------------------
    def _toggle_mic(self) -> None:
        if self.state in ('idle', 'off'):
            self._cmd({'cmd': 'standby' if self.wake else 'listen'})
        elif self.wake and self.state != 'standby':
            # no meio da conversa: encerra e volta a esperar o nome (não deixa a Minerva surda)
            self._cmd({'cmd': 'standby'})
        else:
            self._cmd({'cmd': 'pause'})  # silenciar de vez é só a partir da espera, de propósito

    def _hide_input(self) -> None:
        if self.input.isVisible() and not self.input.text():
            self.input.hide()
            self.kbd_btn.set_icon('keyboard', on=False)

    def _toggle_input(self) -> None:
        show = not self.input.isVisible()
        self.input.setVisible(show)
        self.kbd_btn.set_icon('keyboard', on=show)
        self._unfold()
        if show:
            self.activateWindow()
            self.input.setFocus()

    def _send_text(self) -> None:
        text = self.input.text().strip()
        if text:
            self.input.clear()
            self._cmd({'cmd': 'text', 'text': text})

    def _menu(self) -> None:
        show = not self.options.isVisible()
        self.options.setVisible(show)
        self.more_btn.set_icon('more', on=show)
        if show:
            self._refresh_options()
        self._unfold()

    def _refresh_options(self) -> None:
        self.opt_copy.setEnabled(bool(self._speech()))

    def _copy(self) -> None:
        if parts := self._speech():
            QGuiApplication.clipboard().setText('\n\n'.join(parts))
            self.opt_copy.setText('Copiado ✓')
            QTimer.singleShot(1500, lambda: self.opt_copy.setText('Copiar'))

    def _open_full(self) -> None:
        subprocess.Popen(
            [sys.executable, str(ROOT / 'scripts/minerva_trigger.py'), 'chat'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.dismiss()


def main() -> int:
    # XWayland: no Wayland puro o KDE ignora a posição pedida e o recorte de cliques.
    os.environ.setdefault('QT_QPA_PLATFORM', 'xcb')
    # Instância já aberta: só entrega o toque do atalho.
    probe = QLocalSocket()
    probe.connectToServer(str(HUD_SOCK))
    if probe.waitForConnected(300):
        probe.write(b'summon\n' if '--background' not in sys.argv else b'noop\n')
        probe.flush()
        probe.waitForBytesWritten(300)
        return 0

    app = QApplication(sys.argv)
    app.setApplicationName('Minerva')
    app.setDesktopFileName('minerva-voz')
    app.setQuitOnLastWindowClosed(False)
    app.setFont(QFont(FONT, 10))
    hud = Hud()

    runtime_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    QLocalServer.removeServer(str(HUD_SOCK))
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    server.listen(str(HUD_SOCK))

    def on_conn() -> None:
        conn = server.nextPendingConnection()

        def got() -> None:
            if b'summon' in bytes(conn.readAll()):
                hud.summon()
            conn.disconnectFromServer()

        conn.readyRead.connect(got)

    server.newConnection.connect(on_conn)
    if '--background' in sys.argv:
        hud.tuck()  # no login: invisível, só ouvindo; aparece ao ouvir "Minerva" ou pelo atalho
    hud.show()
    QTimer.singleShot(300, hud.above_fullscreen)
    if '--background' not in sys.argv:
        hud.summon()
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())

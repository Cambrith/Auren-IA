"""Telemetria leve lida de /proc (só enquanto o Modo Voz está aberto)."""

from __future__ import annotations

import os
from pathlib import Path


def _cpu_times() -> tuple[int, int]:
    fields = Path('/proc/stat').read_text().split('\n', 1)[0].split()[1:]
    values = [int(v) for v in fields]
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return sum(values), idle


def _meminfo() -> dict[str, int]:
    info = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        key, _, rest = line.partition(':')
        info[key] = int(rest.split()[0]) if rest.split() else 0
    return info


def rss_mb(pid: int | str = 'self') -> float:
    try:
        for line in Path(f'/proc/{pid}/status').read_text().splitlines():
            if line.startswith('VmRSS:'):
                return round(int(line.split()[1]) / 1024, 1)
    except OSError:
        pass
    return 0.0


class Telemetry:
    def __init__(self) -> None:
        self._last = _cpu_times()

    def sample(self) -> dict:
        total, idle = _cpu_times()
        dt, di = total - self._last[0], idle - self._last[1]
        self._last = (total, idle)
        cpu = 0.0 if dt <= 0 else round(100.0 * (1 - di / dt), 1)
        mem = _meminfo()
        mem_total = mem.get('MemTotal', 1)
        mem_used = mem_total - mem.get('MemAvailable', 0)
        load1 = os.getloadavg()[0]
        return {
            'cpu': cpu,
            'mem': round(100.0 * mem_used / mem_total, 1),
            'mem_used_gb': round(mem_used / 1048576, 1),
            'mem_total_gb': round(mem_total / 1048576, 1),
            'load': round(load1, 2),
            'voice_rss_mb': rss_mb(),
        }

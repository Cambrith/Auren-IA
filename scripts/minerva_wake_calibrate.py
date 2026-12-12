#!/usr/bin/env python3
"""Grava a pronúncia do Mestre para a palavra de ativação "Minerva" (tudo fica neste PC).

Três partes, com um bip a cada fala reconhecida e instruções nas notificações do KDE:
  1. só o nome, do jeito que você chama (12 vezes)
  2. o nome seguido de um pedido (5 vezes)
  3. frases sem o nome, inclusive palavras parecidas (8 vezes) — para medir alarmes falsos

As falas vão para ~/.local/share/auren/wake/amostras/. Durante a gravação a escuta da
Minerva fica pausada (para ela não acordar a cada vez) e volta sozinha no fim.

    python scripts/minerva_wake_calibrate.py
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from minerva_voice.audio import MIC_RATE, MicStream, Player  # noqa: E402
from minerva_voice.vad import Segmenter, SileroVAD  # noqa: E402
from minerva_voice.wake import chime  # noqa: E402

OUT = Path.home() / '.local/share/auren/wake/amostras'
SOCK = Path(os.environ.get('XDG_RUNTIME_DIR', '/tmp')) / 'minerva' / 'voice.sock'
PARTS = [
    ('nome', 12, 'Diga só "Minerva", do jeito que você chama. Uma por vez, com uma pausa entre elas. '
                 'Varie: normal, mais baixo, mais rápido, um pouco longe do microfone.'),
    ('pedido', 5, 'Agora "Minerva" seguido de um pedido, numa frase só. Ex.: "Minerva, abre o navegador".'),
    ('outras', 8, 'Agora frases SEM o nome. Inclua palavras parecidas: "menina", "minuto", "mineral", '
                  '"minha", "Nirvana"… e frases normais do dia a dia.'),
]
TIMEOUT_S = 600  # por parte (tempo de sobra para o Mestre)


class Notice:
    """Uma notificação do KDE que vai sendo atualizada (e o mesmo texto no terminal)."""

    def __init__(self) -> None:
        self.id = ''

    def show(self, title: str, body: str) -> None:
        print(f'\n== {title}\n   {body}', flush=True)
        cmd = ['notify-send', '-a', 'Minerva', '-p', '-u', 'critical', '-t', '0']
        if self.id:
            cmd += ['-r', self.id]
        try:
            out = subprocess.run([*cmd, title, body], capture_output=True, text=True, timeout=3).stdout.strip()
            self.id = out or self.id
        except (OSError, subprocess.SubprocessError):
            pass

    def close(self) -> None:
        if self.id:
            subprocess.run(['gdbus', 'call', '--session', '--dest', 'org.freedesktop.Notifications',
                            '--object-path', '/org/freedesktop/Notifications',
                            '--method', 'org.freedesktop.Notifications.CloseNotification', self.id],
                           capture_output=True, timeout=3)


def daemon(cmd: str) -> None:
    """Pausa/retoma a escuta da Minerva (se o serviço estiver rodando)."""
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(2)
            s.connect(str(SOCK))
            s.sendall((json.dumps({'cmd': cmd}) + '\n').encode())
    except OSError:
        pass


def save(path: Path, audio: np.ndarray) -> None:
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(MIC_RATE)
        w.writeframes((np.clip(audio, -1, 1) * 32767).astype('<i2').tobytes())


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    note = Notice()
    vad = await asyncio.to_thread(SileroVAD)
    player = Player(lambda *a: None)
    mic = MicStream()
    daemon('pause')
    await asyncio.sleep(0.5)
    await mic.start()
    try:
        for name, count, how in PARTS:
            note.show(f'Minerva · gravação {name} (0/{count})', how)
            await player.play(chime(), 24000)
            seg = Segmenter(threshold=0.5, silence_ms=450, min_speech_ms=250, max_utterance_s=8)
            vad.reset()
            got = 0
            loop = asyncio.get_running_loop()
            end = loop.time() + TIMEOUT_S
            while got < count and loop.time() < end:
                frame = await mic.read()
                if frame is None:
                    raise SystemExit('O microfone fechou.')
                speech = seg.push(frame, vad(frame))
                if speech is None:
                    continue
                got += 1
                save(OUT / f'{name}-{got:02d}.wav', speech)
                print(f'   {name} {got}/{count} ({len(speech) / MIC_RATE:.1f} s)', flush=True)
                note.show(f'Minerva · gravação {name} ({got}/{count})', how)
                await mic.stop()  # o bip não entra na próxima gravação
                await player.play(chime(down=got == count), 24000)
                await mic.start()
                vad.reset()
                seg.reset()
            if got < count:
                print(f'   (parte {name}: {got}/{count}, o tempo acabou)', flush=True)
        note.show('Minerva · gravação concluída', 'Obrigada, Mestre! Pode voltar a me chamar normalmente.')
    finally:
        await mic.stop()
        await player.stop()
        daemon('standby')
    await asyncio.sleep(4)
    note.close()


if __name__ == '__main__':
    asyncio.run(main())

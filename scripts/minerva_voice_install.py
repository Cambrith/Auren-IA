#!/usr/bin/env python3
"""Instala o Modo Voz desta cópia da Minerva no usuário (nada de root).

  python3 scripts/minerva_voice_install.py            # unit + minerva-trigger + lançador
  python3 scripts/minerva_voice_install.py --kde      # + atalho Meta+Shift+M no KDE Plasma
  python3 scripts/minerva_voice_install.py --kde --sempre
      # Minerva sempre ligada: sobe no login, espera ouvir "Minerva" e mostra o orbe no canto
  python3 scripts/minerva_voice_install.py --uninstall
  ... --app-env AUREN_PORT=8091 --app-env AUREN_STATE_DIR=~/.local/share/minerva-voz-teste
      (cópia de teste: o gatilho vira um script que abre o app com essas variáveis)

O que faz:
  ~/.config/systemd/user/minerva-voz-pipeline.service   (sem [Install]: só sobe sob demanda)
  ~/.local/bin/minerva-trigger                          (link para scripts/minerva_trigger.py)
  ~/.local/share/applications/minerva-voz.desktop       (lançador "Minerva Voz")
  com --sempre: a unit ganha [Install] e é habilitada, e o orbe vira o serviço minerva-orbe
  (invisível no login; aparece ao ouvir "Minerva" ou pelo atalho)
O trecho do Hyprland fica em deploy/shortcuts/hyprland.lua (colar à mão).
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home()
UNIT = HOME / '.config/systemd/user/minerva-voz-pipeline.service'
TRIGGER = HOME / '.local/bin/minerva-trigger'
DESKTOP = HOME / '.local/share/applications/minerva-voz.desktop'
DEFAULT_PYTHON = HOME / 'Projetos/Minerva-Assistente/.venv/bin/python'
SHORTCUT = 'Meta+Shift+M'
AUTOSTART = HOME / '.config/autostart/minerva-orbe.desktop'  # versão antiga do orbe no login
ORB_UNIT = HOME / '.config/systemd/user/minerva-orbe.service'


def install(python: Path, kde: bool, app_env: list[str] | None = None, always: bool = False) -> None:
    UNIT.parent.mkdir(parents=True, exist_ok=True)
    unit = (ROOT / 'deploy/systemd/minerva-voz-pipeline.service').read_text()
    unit = unit.replace('@ROOT@', str(ROOT)).replace('@PYTHON@', str(python))
    if always:
        # sempre ligada: volta sozinha mesmo se sair "limpa", e espera o áudio do usuário existir
        unit = unit.replace('Restart=no', 'Restart=always\nRestartSec=3\nWatchdogSec=60s\nWatchdogSignal=SIGTERM')
        unit = unit.replace('After=pipewire-pulse.service', 'Wants=pipewire-pulse.service\nAfter=pipewire-pulse.service')
        unit += '\n[Install]\nWantedBy=graphical-session.target\n'
    UNIT.write_text(unit)
    subprocess.run(['systemctl', '--user', 'daemon-reload'], check=False)
    subprocess.run(['systemctl', '--user', 'enable' if always else 'disable', UNIT.name], check=False, capture_output=True)
    print(f'unit: {UNIT}' + (' (sempre ligada)' if always else ''))

    if AUTOSTART.exists():
        AUTOSTART.unlink()  # o orbe agora é um serviço, não um programa de inicialização
    if always:
        hud_python = ROOT / '.venv/bin/python'
        ORB_UNIT.write_text(
            (ROOT / 'deploy/systemd/minerva-orbe.service').read_text()
            .replace('@PYTHON@', str(hud_python if hud_python.exists() else python))
            .replace('@ROOT@', str(ROOT))
        )
        subprocess.run(['systemctl', '--user', 'daemon-reload'], check=False)
        subprocess.run(['systemctl', '--user', 'enable', ORB_UNIT.name], check=False, capture_output=True)
        print(f'orbe: {ORB_UNIT} (serviço, invisível até ouvir "Minerva")')
    elif ORB_UNIT.exists():
        subprocess.run(['systemctl', '--user', 'disable', '--now', ORB_UNIT.name], check=False, capture_output=True)
        ORB_UNIT.unlink()

    TRIGGER.parent.mkdir(parents=True, exist_ok=True)
    if TRIGGER.is_symlink() or TRIGGER.exists():
        TRIGGER.unlink()
    (ROOT / 'scripts/minerva_trigger.py').chmod(0o755)
    if app_env:
        import shlex

        exports = ''.join(f'export {shlex.quote(kv)}\n' for kv in app_env)
        TRIGGER.write_text(
            f'#!/bin/sh\n# Gerado por minerva_voice_install.py\n{exports}'
            f'exec {shlex.quote(str(ROOT / "scripts/minerva_trigger.py"))} "$@"\n'
        )
        TRIGGER.chmod(0o755)
    else:
        TRIGGER.symlink_to(ROOT / 'scripts/minerva_trigger.py')
    print(f'gatilho: {TRIGGER}')

    desktop = (ROOT / 'deploy/desktop/minerva-voz.desktop').read_text()
    desktop = desktop.replace('@TRIGGER@', str(TRIGGER)).replace('@ROOT@', str(ROOT))
    if kde:
        desktop += f'X-KDE-Shortcuts={SHORTCUT}\n'
    DESKTOP.parent.mkdir(parents=True, exist_ok=True)
    DESKTOP.write_text(desktop)
    print(f'lançador: {DESKTOP}')

    if kde:
        kwrite = shutil.which('kwriteconfig6')
        if kwrite:
            subprocess.run(
                [kwrite, '--file', 'kglobalshortcutsrc', '--group', 'services', '--group',
                 'minerva-voz.desktop', '--key', '_launch', SHORTCUT],
                check=False,
            )
        subprocess.run(['kbuildsycoca6'], check=False, capture_output=True)
        print(f'atalho KDE: {SHORTCUT} (se não responder: Configurações > Atalhos > Minerva Voz)')


def uninstall() -> None:
    subprocess.run(['systemctl', '--user', 'stop', UNIT.name], check=False, capture_output=True)
    subprocess.run(['systemctl', '--user', 'disable', UNIT.name], check=False, capture_output=True)
    subprocess.run(['systemctl', '--user', 'disable', '--now', ORB_UNIT.name], check=False, capture_output=True)
    for path in (UNIT, TRIGGER, DESKTOP, AUTOSTART, ORB_UNIT):
        if path.is_symlink() or path.exists():
            path.unlink()
            print(f'removido: {path}')
    kwrite = shutil.which('kwriteconfig6')
    if kwrite:
        subprocess.run(
            [kwrite, '--file', 'kglobalshortcutsrc', '--group', 'services', '--group',
             'minerva-voz.desktop', '--key', '_launch', '--delete'],
            check=False,
        )
    subprocess.run(['systemctl', '--user', 'daemon-reload'], check=False)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--kde', action='store_true', help=f'registra o atalho {SHORTCUT} no KDE Plasma')
    parser.add_argument('--python', default=os.environ.get('MINERVA_VOICE_PYTHON', str(DEFAULT_PYTHON)))
    parser.add_argument('--app-env', action='append', metavar='CHAVE=VALOR',
                        help='variável para o app aberto pelo gatilho (repetível)')
    parser.add_argument('--sempre', action='store_true',
                        help='sempre ligada: sobe no login com a palavra de ativação e o orbe no canto')
    parser.add_argument('--uninstall', action='store_true')
    args = parser.parse_args()
    if args.uninstall:
        uninstall()
    else:
        for kv in args.app_env or []:
            if '=' not in kv:
                parser.error(f'--app-env espera CHAVE=VALOR: {kv}')
        app_env = [k + '=' + os.path.expanduser(v) for k, v in (kv.split('=', 1) for kv in args.app_env or [])]
        install(Path(args.python), args.kde, app_env, always=args.sempre)


if __name__ == '__main__':
    main()

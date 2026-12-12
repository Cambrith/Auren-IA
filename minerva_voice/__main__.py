"""`python -m minerva_voice` — sobe o pipeline (normalmente pelo minerva-voz-pipeline.service)."""

import asyncio
import logging

from minerva_voice.config import load_settings
from minerva_voice.daemon import VoiceDaemon


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format='%(levelname)s %(name)s: %(message)s')
    settings = load_settings()
    print(f'Minerva Voz: Gemini Live ({settings.live_model}, voz {settings.live_voice}) socket={settings.socket_path}', flush=True)
    asyncio.run(VoiceDaemon(settings).run())


if __name__ == '__main__':
    main()

"""Texto → fala: Pocket TTS, Edge Neural (pt-BR), Piper ou Kokoro com troca ao vivo."""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import subprocess
import threading
import wave
from pathlib import Path

import numpy as np

from minerva_voice.config import PACKAGE_DIR, Settings

KOKORO_RATE = 24000
_KOKORO_REPO = 'hexgrad/Kokoro-82M'
_SOURCE_SEED_TEXT = (
    'Olá, Mestre. Estou pronta para ajudar em tudo o que precisar hoje. '
    'Todos os sistemas estão operando normalmente.'
)

VOICE_CATALOG: list[dict[str, str]] = [
    {'id': 'pocket:alba', 'label': 'Aurora', 'detail': 'Voz suave, clara e equilibrada para o dia a dia'},
    {'id': 'pocket:estelle', 'label': 'Selene', 'detail': 'Tom sereno, elegante e acolhedor'},
    {'id': 'pocket:cosette', 'label': 'Lyra', 'detail': 'Expressiva, leve e com ritmo natural'},
    {'id': 'pocket:vera', 'label': 'Vesper', 'detail': 'Firme, madura e de presença marcante'},
    {'id': 'pocket:rafael', 'label': 'Atlas', 'detail': 'Masculina, calma e com dicção natural'},
    {'id': 'pocket:eva', 'label': 'Eva', 'detail': 'Baseada na sua gravação de referência'},
    {'id': 'edge:pt-BR-FranciscaNeural', 'label': 'Minerva Clássica', 'detail': 'Executiva, articulada e com postura firme'},
    {'id': 'piper:pt_BR-faber-medium', 'label': 'Heitor', 'detail': 'Masculina, direta e objetiva'},
    {'id': 'piper:pt_BR-cadu-medium', 'label': 'Caio', 'detail': 'Masculina, jovem e descontraída'},
    {'id': 'kokoro:pf_dora', 'label': 'Dora', 'detail': 'Feminina, calorosa e natural em português'},
]


def _persist_env(updates: dict[str, str]) -> None:
    env_path = PACKAGE_DIR / '.env'
    lines = env_path.read_text(encoding='utf-8').splitlines() if env_path.is_file() else []
    remaining = dict(updates)
    out: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith('#') and '=' in stripped:
            k = stripped.split('=', 1)[0].strip()
            if k in remaining:
                out.append(f'{k}={remaining.pop(k)}')
                continue
        out.append(raw)
    for k, v in remaining.items():
        out.append(f'{k}={v}')
    env_path.write_text('\n'.join(out) + '\n', encoding='utf-8')


class Speaker:
    def __init__(self, settings: Settings, log) -> None:
        self.s = settings
        self.log = log
        self._pipeline = None
        self._converter = None
        self._src_se = None
        self._tgt_se = None
        self._clone_failed = False
        self._pocket_model = None
        self._pocket_states: dict[str, object] = {}
        self._piper = None
        self._piper_loaded_voice = ''
        self._lock = threading.Lock()
        self._conv_lock = threading.Lock()

    @property
    def _clone_configured(self) -> bool:
        return (
            self.s.tts == 'kokoro'
            and bool(self.s.voice_ref)
            and Path(self.s.voice_ref).expanduser().is_file()
            and not self._clone_failed
        )

    @property
    def active_voice(self) -> str:
        if self.s.tts == 'pocket':
            return f'pocket:{self.s.pocket_voice or "alba"}'
        if self.s.tts == 'edge':
            return f'edge:{self.s.edge_voice}'
        if self.s.tts == 'piper':
            return f'piper:{self.s.piper_voice}'
        if self.s.tts == 'kokoro':
            return f'kokoro:{self.s.kokoro_voice}'
        return self.s.tts

    @property
    def backend(self) -> str:
        if self.s.tts == 'pocket':
            return f'pocket({self.s.pocket_voice})'
        if self.s.tts == 'edge':
            return f'edge({self.s.edge_voice})'
        if self.s.tts == 'piper':
            return f'piper({self.s.piper_voice})'
        if self._clone_configured:
            return f'kokoro+custom({Path(self.s.voice_ref).stem})'
        return self.s.tts

    def list_voices(self) -> list[dict[str, str]]:
        has_eva = bool(self.s.voice_ref) and Path(self.s.voice_ref).expanduser().is_file()
        piper_dir = Path(self.s.piper_dir).expanduser() if self.s.piper_dir else Path()
        voices: list[dict[str, str]] = []
        for entry in VOICE_CATALOG:
            vid = entry['id']
            if vid == 'pocket:eva' and not has_eva:
                continue
            if vid.startswith('piper:'):
                pname = vid.split(':', 1)[1]
                if not (piper_dir / f'{pname}.onnx').is_file():
                    continue
            voices.append(entry)
        return voices

    def set_voice(self, voice_id: str) -> str:
        if ':' not in voice_id:
            return ''
        engine, name = voice_id.split(':', 1)
        valid_ids = {v['id'] for v in self.list_voices()}
        if voice_id not in valid_ids:
            self.log('warn', f'Voz indisponível: {voice_id}')
            return ''
        with self._lock:
            self.s.tts = engine
            updates = {'MINERVA_TTS': engine}
            if engine == 'pocket':
                self.s.pocket_voice = name
                updates['MINERVA_POCKET_VOICE'] = name
            elif engine == 'edge':
                self.s.edge_voice = name
                updates['MINERVA_EDGE_VOICE'] = name
            elif engine == 'piper':
                self.s.piper_voice = name
                updates['MINERVA_PIPER_VOICE'] = name
            elif engine == 'kokoro':
                self.s.kokoro_voice = name
                updates['MINERVA_KOKORO_VOICE'] = name
        _persist_env(updates)
        self.warm()
        self.log('info', f'Voz ativa: {self.backend}')
        return self.active_voice

    def _resolve_pocket_prompt(self, voice_name: str) -> str:
        if voice_name in ('eva', 'custom'):
            if self.s.voice_ref:
                ref_path = Path(self.s.voice_ref).expanduser()
                st_cache = ref_path.with_suffix('.safetensors')
                if st_cache.is_file():
                    return str(st_cache)
                if ref_path.is_file():
                    return str(ref_path)
            return 'alba'
        return voice_name

    def _load_pocket(self):
        if self._pocket_model is None:
            os.environ.setdefault('HF_HUB_OFFLINE', '1')
            from pocket_tts import TTSModel

            self._pocket_model = TTSModel.load_model(
                language=self.s.pocket_language,
                quantize=self.s.pocket_quantize,
            )
        voice_name = self.s.pocket_voice or 'alba'
        if voice_name not in self._pocket_states:
            prompt_ref = self._resolve_pocket_prompt(voice_name)
            self._pocket_states[voice_name] = self._pocket_model.get_state_for_audio_prompt(prompt_ref)
            self.log('info', f'Pocket TTS carregado ({Path(prompt_ref).name})')
        return self._pocket_model, self._pocket_states[voice_name]

    def _pocket_synth(self, text: str) -> tuple[np.ndarray, int]:
        with self._lock:
            model, state = self._load_pocket()
            chunks = [
                ch.detach().cpu().numpy().reshape(-1)
                for ch in model.generate_audio_stream(state, text)
            ]
        audio = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)
        return audio.astype(np.float32), int(model.sample_rate)

    async def _edge_synth(self, text: str) -> tuple[np.ndarray, int]:
        import edge_tts

        kw: dict[str, str] = {}
        if self.s.edge_rate:
            kw['rate'] = self.s.edge_rate
        if self.s.edge_pitch and 'Multilingual' not in self.s.edge_voice:
            kw['pitch'] = self.s.edge_pitch
        com = edge_tts.Communicate(text, self.s.edge_voice, **kw)
        mp3 = bytearray()
        async for chunk in com.stream():
            if chunk['type'] == 'audio':
                mp3.extend(chunk['data'])
        if not mp3:
            return np.zeros(0, dtype=np.float32), KOKORO_RATE

        def _decode(raw_mp3: bytes) -> np.ndarray:
            proc = subprocess.run(
                ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', 'pipe:0',
                 '-ac', '1', '-ar', str(KOKORO_RATE), '-f', 'f32le', 'pipe:1'],
                input=raw_mp3,
                capture_output=True,
                check=True,
            )
            return np.frombuffer(proc.stdout, dtype='<f4').copy()

        audio = await asyncio.to_thread(_decode, bytes(mp3))
        return audio, KOKORO_RATE

    def _load_piper(self):
        if self._piper is None or self._piper_loaded_voice != self.s.piper_voice:
            from piper import PiperVoice

            path = Path(self.s.piper_dir).expanduser() / f'{self.s.piper_voice}.onnx'
            self._piper = PiperVoice.load(str(path))
            self._piper_loaded_voice = self.s.piper_voice
        return self._piper

    def _piper_synth(self, text: str) -> tuple[np.ndarray, int]:
        with self._lock:
            voice = self._load_piper()
            parts = [np.asarray(ch.audio_float_array, dtype=np.float32).reshape(-1) for ch in voice.synthesize(text)]
        audio = np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)
        return audio, int(voice.config.sample_rate)

    def _synth_kokoro_locked(self, text: str) -> np.ndarray:
        parts = []
        for result in self._pipeline(text, voice=self.s.kokoro_voice, speed=self.s.kokoro_speed):
            audio = result.audio if hasattr(result, 'audio') else result[2]
            if audio is not None:
                parts.append(np.asarray(audio, dtype=np.float32).reshape(-1))
        return np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)

    def _warm_clone_locked(self) -> None:
        if not self._clone_configured or self._converter is not None:
            return
        try:
            from minerva_voice.voice_clone import DEFAULT_MODEL_DIR, VoiceToneConverter

            model_dir = self.s.voice_clone_model_dir or DEFAULT_MODEL_DIR
            conv = VoiceToneConverter(model_dir=model_dir, tau=self.s.voice_clone_tau)
            if not conv.is_available():
                self._clone_failed = True
                return
            conv.load()
            tgt_se = conv.load_target_embedding(self.s.voice_ref)
            source_key = f'kokoro_{self.s.kokoro_voice}'
            try:
                src_se = conv.load_source_embedding(source_key)
            except ValueError:
                seed_audio = self._synth_kokoro_locked(_SOURCE_SEED_TEXT)
                src_se = conv.load_source_embedding(source_key, seed_audio, KOKORO_RATE)
            self._converter = conv
            self._src_se = src_se
            self._tgt_se = tgt_se
        except Exception as exc:
            self._clone_failed = True
            self.log('warn', f'Falha ao carregar voz personalizada ({exc}); usando Kokoro padrão.')

    def warm(self) -> None:
        """Carrega o motor TTS ativo em segundo plano."""
        if self.s.tts == 'pocket':
            with self._lock:
                model, state = self._load_pocket()
                if not getattr(self, '_primed_pocket', False):
                    self._primed_pocket = True
                    try:
                        for _ in model.generate_audio_stream(state, 'Pronto.'):
                            break
                    except Exception:
                        pass
            return
        if self.s.tts == 'piper':
            with self._lock:
                self._load_piper()
            return
        if self.s.tts != 'kokoro':
            return
        with self._lock:
            if self._pipeline is None:
                os.environ.setdefault('HF_HUB_OFFLINE', '1')
                from kokoro import KPipeline

                lang = self.s.kokoro_voice[:1] or 'p'
                self._pipeline = KPipeline(lang_code=lang, repo_id=_KOKORO_REPO)
            self._warm_clone_locked()

    async def stream(self, text: str, stop: threading.Event | None = None):
        """Gera (pedaço, taxa) assim que o motor solta áudio: a fala começa em ~0,2 s.

        Pocket e Edge saem em pedaços de verdade; os outros motores entregam a frase inteira.
        `stop` interrompe a geração da Pocket entre um pedaço e outro (interrupção do Mestre).
        """
        if self.s.tts == 'none' or not text:
            return
        if self.s.tts == 'pocket':
            async for item in self._pocket_stream(text, stop):
                yield item
            return
        if self.s.tts == 'edge':
            async for item in self._edge_stream(text):
                yield item
            return
        audio, rate = await self.synthesize(text)
        if audio.size:
            yield audio, rate

    async def _pocket_stream(self, text: str, stop: threading.Event | None):
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        stop = stop or threading.Event()
        rate_box: list[int] = [24000]

        def worker() -> None:
            try:
                with self._lock:
                    model, state = self._load_pocket()
                    rate_box[0] = int(model.sample_rate)
                    for ch in model.generate_audio_stream(state, text):
                        if stop.is_set():
                            break
                        arr = ch.detach().cpu().numpy().reshape(-1).astype(np.float32)
                        loop.call_soon_threadsafe(queue.put_nowait, arr)
            except Exception as exc:  # repassa o erro para quem consome
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        try:
            while (item := await queue.get()) is not None:
                if isinstance(item, Exception):
                    raise item
                yield item, rate_box[0]
        finally:
            stop.set()  # consumidor cancelado: a thread para no próximo pedaço

    async def _edge_stream(self, text: str):
        """MP3 da Edge decodificado pelo ffmpeg enquanto ainda chega pela rede."""
        import edge_tts

        kw: dict[str, str] = {}
        if self.s.edge_rate:
            kw['rate'] = self.s.edge_rate
        if self.s.edge_pitch and 'Multilingual' not in self.s.edge_voice:
            kw['pitch'] = self.s.edge_pitch
        proc = await asyncio.create_subprocess_exec(
            'ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'mp3', '-i', 'pipe:0',
            '-ac', '1', '-ar', str(KOKORO_RATE), '-f', 'f32le', 'pipe:1',
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )

        async def feed() -> None:
            try:
                com = edge_tts.Communicate(text, self.s.edge_voice, **kw)
                async for chunk in com.stream():
                    if chunk['type'] == 'audio':
                        proc.stdin.write(chunk['data'])
                        await proc.stdin.drain()
            finally:
                with contextlib.suppress(Exception):
                    proc.stdin.close()

        feeder = asyncio.create_task(feed())
        step = int(KOKORO_RATE * 0.1) * 4  # 100 ms de float32
        rest = b''
        try:
            while True:
                raw = await proc.stdout.read(step)
                if not raw:
                    break
                raw, cut = rest + raw, (len(rest) + len(raw)) % 4
                raw, rest = (raw[:-cut], raw[-cut:]) if cut else (raw, b'')
                if raw:
                    yield np.frombuffer(raw, dtype='<f4').copy(), KOKORO_RATE
            await feeder
        finally:
            feeder.cancel()
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()

    async def synthesize(self, text: str) -> tuple[np.ndarray, int]:
        if self.s.tts == 'none' or not text:
            return np.zeros(0, dtype=np.float32), KOKORO_RATE
        if self.s.tts == 'http':
            return await self._http(text)
        if self.s.tts == 'edge':
            return await self._edge_synth(text)
        if self.s.tts == 'pocket':
            return await asyncio.to_thread(self._pocket_synth, text)
        if self.s.tts == 'piper':
            return await asyncio.to_thread(self._piper_synth, text)
        return await asyncio.to_thread(self._kokoro, text)

    def _kokoro(self, text: str) -> tuple[np.ndarray, int]:
        self.warm()
        with self._lock:
            audio = self._synth_kokoro_locked(text)
        if audio.size == 0:
            return audio, KOKORO_RATE
        if self._converter is not None and self._src_se is not None and self._tgt_se is not None:
            with self._conv_lock:
                try:
                    return self._converter.convert(audio, KOKORO_RATE, self._src_se, self._tgt_se)
                except Exception as exc:
                    self.log('warn', f'Erro na conversão de timbre ({exc}); usando Kokoro nesta frase.')
        return audio, KOKORO_RATE

    async def _http(self, text: str) -> tuple[np.ndarray, int]:
        import httpx

        headers = {'Authorization': f'Bearer {self.s.tts_http_key}'} if self.s.tts_http_key else {}
        body = {'input': text, 'response_format': 'wav', 'model': 'tts-1'}
        if self.s.tts_http_voice:
            body['voice'] = self.s.tts_http_voice
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            resp = await client.post(self.s.tts_http_url, json=body, headers=headers)
            resp.raise_for_status()
        with wave.open(io.BytesIO(resp.content)) as w:
            rate, width, channels = w.getframerate(), w.getsampwidth(), w.getnchannels()
            raw = w.readframes(w.getnframes())
        if width != 2:
            raise ValueError('WAV do TTS precisa ser PCM 16 bits')
        audio = np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0
        if channels > 1:
            audio = audio.reshape(-1, channels).mean(axis=1)
        return audio, rate

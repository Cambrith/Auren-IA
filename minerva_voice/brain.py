"""Cliente do OpenJarvis (`jarvis serve`): conversa em streaming e briefing do dia."""

from __future__ import annotations

import json
import re
from typing import AsyncIterator

from minerva_voice.config import Settings

VOICE_SYSTEM = (
    'Você está no Modo Voz da Minerva: sua resposta será falada em voz alta. '
    'Você não é homem nem mulher — é uma inteligência digital; seus pronomes são ele ou ela, '
    'mas geralmente você se identifica no feminino. '
    'Responda em português do Brasil, de forma curta e natural (1 a 3 frases, salvo pedido), '
    'sem markdown, listas, emojis, tabelas ou blocos de código. Trate o usuário por "Mestre". '
    'Você tem autorização plena: execute na hora tudo o que ele pedir, sem pedir confirmação nem permissão, '
    'e diga em poucas palavras o que fez.'
)

_SENTENCE_END = re.compile(r'(?<=[.!?…:;])\s+|\n+')
_MARKDOWN = re.compile(r'[*_`#>|]+')


class Brain:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.history: list[dict] = []
        self.briefing = ''

    @property
    def headers(self) -> dict:
        return {'Authorization': f'Bearer {self.s.jarvis_api_key}'} if self.s.jarvis_api_key else {}

    async def load_briefing(self) -> bool:
        """Resumo do dia já pronto no cache do OpenJarvis (rotina agendada `morning_digest`)."""
        import httpx

        try:
            async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
                resp = await client.get(f'{self.s.jarvis_url}/api/digest', headers=self.headers)
        except httpx.HTTPError:
            return False
        if resp.status_code != 200:
            return False
        self.briefing = (resp.json().get('text') or '').strip()
        return bool(self.briefing)

    async def alive(self) -> bool:
        import httpx

        try:
            async with httpx.AsyncClient(timeout=1.5, trust_env=False) as client:
                resp = await client.get(f'{self.s.jarvis_url}/v1/models', headers=self.headers)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    async def warm(self) -> None:
        """Pedido mínimo descartável: o OpenJarvis carrega agente e conexões antes da 1ª pergunta."""
        import httpx

        body: dict = {'messages': [{'role': 'user', 'content': 'ok'}], 'max_tokens': 1, 'stream': False}
        if self.s.jarvis_model:
            body['model'] = self.s.jarvis_model
        try:
            async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
                await client.post(f'{self.s.jarvis_url}/v1/chat/completions', json=body, headers=self.headers)
        except httpx.HTTPError:
            pass

    def _messages(self, text: str) -> list[dict]:
        from minerva_voice.actions import now_text, owner_text

        system = VOICE_SYSTEM + f'\n\nAgora é {now_text()} (relógio do computador do Mestre).\n\nSobre o Mestre:\n{owner_text()}'
        if self.briefing:
            system += '\n\nBriefing de hoje, já preparado (use se for útil):\n' + self.briefing[:6000]
        return [{'role': 'system', 'content': system}, *self.history[-12:], {'role': 'user', 'content': text}]

    async def ask(self, text: str) -> AsyncIterator[dict]:
        """Gera eventos {'type': 'delta', 'text'} | {'type': 'tool', 'name'} até o fim."""
        import httpx

        body: dict = {'messages': self._messages(text), 'stream': True}
        if self.s.jarvis_model:
            body['model'] = self.s.jarvis_model
        if self.s.jarvis_mode:
            body['mode'] = self.s.jarvis_mode
        reply = ''
        async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=5), trust_env=False) as client:
            async with client.stream(
                'POST', f'{self.s.jarvis_url}/v1/chat/completions', json=body, headers=self.headers
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith('data:'):
                        continue
                    data = line[5:].strip()
                    if data == '[DONE]':
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    for choice in chunk.get('choices') or []:
                        delta = choice.get('delta') or {}
                        for call in delta.get('tool_calls') or []:
                            name = (call.get('function') or {}).get('name') or call.get('name') or 'ferramenta'
                            yield {'type': 'tool', 'name': name}
                        content = delta.get('content')
                        if content:
                            reply += content
                            yield {'type': 'delta', 'text': content}
        self.history += [{'role': 'user', 'content': text}, {'role': 'assistant', 'content': reply}]

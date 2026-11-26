"""Cota restante dos motores de pesquisa (para a Minerva decidir quando poupar um motor).

Tavily e Serper informam o saldo real por API (consulta de leitura, não gasta crédito):

* Tavily: ``GET /usage`` -> uso e limite do plano no mês.
* Serper: ``GET /account`` -> saldo de consultas restantes.

O resultado fica em cache por alguns minutos; a cada busca feita o saldo em cache é
descontado na hora, então a decisão não fica atrasada. Se a API de saldo falhar, usa o
último valor conhecido (ou nada: o motor é tratado como sem limite conhecido).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

import aiohttp
from open_webui.env import TAVILY_API_BASE_URL
from open_webui.utils.session_pool import get_session

log = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 300
REQUEST_TIMEOUT_SECONDS = 4

# Limites de referência quando a API só informa o saldo restante (plano gratuito).
REFERENCE_LIMITS = {'serper': 2500}

# Abaixo disto (fração do limite) o motor passa a ser poupado.
LOW_FRACTION = 0.15
LOW_ABSOLUTE = 25


@dataclass
class Quota:
    engine: str
    remaining: int
    limit: int | None
    source: str  # 'api' ou 'local'
    fetched_at: float

    @property
    def fraction(self) -> float | None:
        if not self.limit:
            return None
        return max(0.0, min(1.0, self.remaining / self.limit))

    @property
    def low(self) -> bool:
        if self.remaining <= LOW_ABSOLUTE:
            return True
        frac = self.fraction
        return frac is not None and frac < LOW_FRACTION

    def public(self) -> dict:
        return {
            'remaining': self.remaining,
            'limit': self.limit,
            'low': self.low,
            'exhausted': self.remaining <= 0,
            'source': self.source,
        }


_cache: dict[str, Quota] = {}
_lock = asyncio.Lock()


def clear_cache() -> None:
    _cache.clear()


async def _get_json(url: str, headers: dict) -> dict:
    session = await get_session()
    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
    async with session.get(url, headers=headers, timeout=timeout) as response:
        response.raise_for_status()
        return await response.json()


async def _fetch_tavily(api_key: str) -> Quota | None:
    data = await _get_json(f'{TAVILY_API_BASE_URL}/usage', {'Authorization': f'Bearer {api_key}'})
    account = data.get('account') or {}
    limit = account.get('plan_limit')
    used = account.get('plan_usage')
    if limit is None or used is None:
        return None
    # Créditos pagos por uso (pay-as-you-go) não entram: a Minerva poupa o plano gratuito.
    return Quota('tavily', max(0, int(limit) - int(used)), int(limit), 'api', time.time())


async def _fetch_serper(api_key: str) -> Quota | None:
    data = await _get_json('https://google.serper.dev/account', {'X-API-KEY': api_key})
    balance = data.get('balance')
    if balance is None:
        return None
    limit = max(REFERENCE_LIMITS['serper'], int(balance))
    return Quota('serper', int(balance), limit, 'api', time.time())


_FETCHERS = {
    'tavily': ('web.search.tavily_api_key', _fetch_tavily),
    'serper': ('web.search.serper_api_key', _fetch_serper),
}


async def get_quota(engine: str, config: dict) -> Quota | None:
    """Cota restante do motor, ou None se ele não informa (tratado como sem limite conhecido)."""
    fetcher = _FETCHERS.get(engine)
    if fetcher is None:
        return None
    key_name, fetch = fetcher
    api_key = config.get(key_name)
    if not api_key:
        return None
    cached = _cache.get(engine)
    if cached and time.time() - cached.fetched_at < CACHE_TTL_SECONDS:
        return cached
    async with _lock:
        cached = _cache.get(engine)
        if cached and time.time() - cached.fetched_at < CACHE_TTL_SECONDS:
            return cached
        try:
            fresh = await fetch(api_key)
        except Exception as exc:
            log.warning('Não consegui ler a cota de %s: %s', engine, exc)
            return cached  # último valor conhecido (pode ser None)
        if fresh is not None:
            _cache[engine] = fresh
        return fresh or cached


def note_usage(engine: str, cost: int = 1) -> None:
    """Desconta do saldo em cache o que acabou de ser gasto (a API só atualiza depois)."""
    cached = _cache.get(engine)
    if cached:
        cached.remaining = max(0, cached.remaining - max(0, cost))


def cost_of(engine: str, params: dict | None) -> int:
    """Créditos gastos por uma busca. Tavily avançado custa 2; os demais, 1."""
    if engine == 'tavily' and (params or {}).get('search_depth') == 'advanced':
        return 2
    return 1


async def get_quotas(engines: list[str], config: dict) -> dict[str, Quota | None]:
    """Cota de vários motores ao mesmo tempo."""
    results = await asyncio.gather(*[get_quota(e, config) for e in engines], return_exceptions=True)
    return {e: (r if isinstance(r, Quota) else None) for e, r in zip(engines, results)}

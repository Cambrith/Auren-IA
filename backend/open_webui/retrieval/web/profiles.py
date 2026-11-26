"""Perfis de pesquisa na web da Minerva.

Um perfil é uma lista ordenada de motores de busca com ajustes por motor (idioma,
país, filtro de tempo...) e uma estratégia:

* ``fallback``: tenta os motores na ordem e usa o primeiro que devolver resultados.
  Motores sem chave configurada, ou que falham, são pulados.
* ``merge``: consulta todos os motores prontos ao mesmo tempo e junta os resultados
  (fusão por posição, sem links repetidos).
* ``auto``: escolhe sozinho entre os outros perfis conforme a pergunta.

Os perfis ficam na configuração ``web.search.profiles`` (JSON). Sem essa configuração
valem os perfis de ``DEFAULT_PROFILES``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import re
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from open_webui.retrieval.web.brave import search_brave
from open_webui.retrieval.web.duckduckgo import search_duckduckgo
from open_webui.retrieval.web.exa import search_exa
from open_webui.retrieval.web.main import SearchResult
from open_webui.retrieval.web.perplexity_search import search_perplexity_search
from open_webui.retrieval.web.searxng import search_searxng
from open_webui.retrieval.web.serper import search_serper
from open_webui.retrieval.web.tavily import search_tavily

log = logging.getLogger(__name__)

CONFIG_PROFILES = 'web.search.profiles'
CONFIG_DEFAULT_PROFILE = 'web.search.default_profile'
AUTO_ID = 'auto'

# Chaves de configuração que cada motor exige para estar "pronto".
ENGINE_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    'duckduckgo': (),
    'tavily': ('web.search.tavily_api_key',),
    'exa': ('web.search.exa_api_key',),
    'brave': ('web.search.brave_search_api_key',),
    'brave_llm_context': ('web.search.brave_search_api_key',),
    'serper': ('web.search.serper_api_key',),
    'perplexity_search': ('web.search.perplexity_api_key',),
    'perplexity': ('web.search.perplexity_api_key',),
    'jina': ('web.search.jina_api_key',),
    'youcom': ('web.search.youcom_api_key',),
    'linkup': ('web.search.linkup_api_key',),
    'kagi': ('web.search.kagi_search_api_key',),
    'mojeek': ('web.search.mojeek_search_api_key',),
    'serpapi': ('web.search.serpapi_api_key',),
    'searchapi': ('web.search.searchapi_api_key',),
    'serphouse': ('web.search.serphouse_api_key',),
    'serply': ('web.search.serply_api_key',),
    'serpstack': ('web.search.serpstack_api_key',),
    'searxng': ('web.search.searxng_query_url',),
    'yacy': ('web.search.yacy_query_url',),
    'ollama_cloud': ('web.search.ollama_cloud_api_key',),
    'firecrawl': ('web.loader.firecrawl_api_key',),
    'google_pse': ('web.search.google_pse_api_key', 'web.search.google_pse_engine_id'),
    'microsoft_web_iq': ('web.search.microsoft_web_iq_api_key',),
}

DEFAULT_PROFILES: list[dict[str, Any]] = [
    {
        'id': AUTO_ID,
        'name': 'Automática',
        'description': 'Escolhe o perfil certo conforme a pergunta (notícias, pesquisa longa ou geral).',
        'strategy': 'auto',
        'engines': [],
    },
    {
        'id': 'geral',
        'name': 'Geral (pt-BR)',
        'description': 'Bom equilíbrio entre qualidade e custo, priorizando resultados do Brasil.',
        'strategy': 'fallback',
        'count': 5,
        'engines': [
            {'engine': 'tavily', 'params': {'country': 'brazil'}},
            {'engine': 'serper', 'params': {'gl': 'br', 'hl': 'pt-br'}},
            {'engine': 'brave', 'params': {'country': 'BR', 'search_lang': 'pt-br'}},
            {'engine': 'exa', 'params': {'userLocation': 'BR'}},
            {'engine': 'duckduckgo', 'params': {'region': 'br-pt'}},
        ],
    },
    {
        'id': 'rapida',
        'name': 'Rápida e gratuita',
        'description': 'Começa pelo DuckDuckGo (sem chave) e só usa motores pagos se ele falhar.',
        'strategy': 'fallback',
        'count': 4,
        'engines': [
            {'engine': 'duckduckgo', 'params': {'region': 'br-pt'}},
            {'engine': 'serper', 'params': {'gl': 'br', 'hl': 'pt-br'}},
            {'engine': 'brave', 'params': {'country': 'BR', 'search_lang': 'pt-br'}},
            {'engine': 'tavily', 'params': {'country': 'brazil'}},
        ],
    },
    {
        'id': 'profunda',
        'name': 'Profunda',
        'description': 'Consulta vários motores ao mesmo tempo e junta os melhores resultados.',
        'strategy': 'merge',
        'count': 8,
        'engines': [
            {'engine': 'tavily', 'params': {'search_depth': 'advanced', 'country': 'brazil'}},
            {'engine': 'exa', 'params': {'userLocation': 'BR'}},
            {'engine': 'brave', 'params': {'country': 'BR', 'search_lang': 'pt-br'}},
            {'engine': 'perplexity_search', 'params': {'country': 'BR'}},
            {'engine': 'serper', 'params': {'gl': 'br', 'hl': 'pt-br'}},
        ],
    },
    {
        'id': 'noticias',
        'name': 'Notícias recentes',
        'description': 'Prioriza o que saiu nos últimos dias.',
        'strategy': 'fallback',
        'count': 6,
        'engines': [
            {'engine': 'tavily', 'params': {'topic': 'news', 'time_range': 'week'}},
            {'engine': 'brave', 'params': {'country': 'BR', 'search_lang': 'pt-br', 'freshness': 'pw'}},
            {'engine': 'serper', 'params': {'gl': 'br', 'hl': 'pt-br', 'tbs': 'qdr:w'}},
            {'engine': 'duckduckgo', 'params': {'region': 'br-pt', 'timelimit': 'w'}},
        ],
    },
    {
        'id': 'privada',
        'name': 'Privada',
        'description': 'Evita serviços que guardam consultas: SearXNG próprio e DuckDuckGo.',
        'strategy': 'fallback',
        'count': 5,
        'engines': [
            {'engine': 'searxng', 'params': {'language': 'pt-BR'}},
            {'engine': 'duckduckgo', 'params': {'region': 'br-pt'}},
        ],
    },
]

_NEWS_RE = re.compile(
    r'\b(hoje|ontem|agora|[uú]ltim[ao]s?|recentes?|not[ií]cias?|news|esta semana|nesta semana|'
    r'atualmente|cota[cç][aã]o|placar|resultado d[oa]s? (jogo|partida)|lan[cç]ou|lan[cç]amento|anunciou)\b',
    re.IGNORECASE,
)
_DEEP_RE = re.compile(
    r'\b(compar[ae]|compara[cç][aã]o|pr[oó]s e contras|aprofundad[oa]|estado da arte|relat[oó]rio|'
    r'an[aá]lise completa|revis[aã]o da literatura|vs\.?)\b',
    re.IGNORECASE,
)


class NoEngineReady(Exception):
    """Nenhum motor do perfil tem chave configurada."""


# ----------------------------------------------------------------------------------
# Leitura e escolha de perfis
# ----------------------------------------------------------------------------------


def normalize_profiles(value: Any) -> list[dict[str, Any]]:
    """Valida a lista salva na configuração; cai nos perfis padrão se estiver vazia ou inválida."""
    if not isinstance(value, list) or not value:
        return [dict(p) for p in DEFAULT_PROFILES]
    cleaned: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        pid = str(item.get('id') or '').strip().lower()
        if not pid or pid in seen:
            continue
        strategy = item.get('strategy') if item.get('strategy') in ('fallback', 'merge', 'auto') else 'fallback'
        engines = []
        for e in item.get('engines') or []:
            if isinstance(e, str):
                e = {'engine': e}
            if isinstance(e, dict) and str(e.get('engine') or '').strip():
                params = e.get('params') if isinstance(e.get('params'), dict) else {}
                engines.append({'engine': str(e['engine']).strip(), 'params': params})
        count = item.get('count')
        cleaned.append(
            {
                'id': pid,
                'name': str(item.get('name') or pid),
                'description': str(item.get('description') or ''),
                'strategy': strategy,
                'count': int(count) if isinstance(count, (int, float)) and 1 <= int(count) <= 20 else None,
                'engines': engines,
            }
        )
        seen.add(pid)
    return cleaned or [dict(p) for p in DEFAULT_PROFILES]


def engine_ready(engine: str, config: dict) -> bool:
    """O motor tem tudo o que precisa para rodar agora?"""
    if engine == 'duckduckgo':
        return importlib.util.find_spec('ddgs') is not None
    required = ENGINE_REQUIREMENTS.get(engine)
    if required is None:
        return False  # motor desconhecido para os perfis
    return all(bool(config.get(key)) for key in required)


def profile_ready(profile: dict, config: dict) -> bool:
    if profile.get('strategy') == 'auto':
        return True
    return any(engine_ready(e['engine'], config) for e in profile.get('engines', []))


def classify_query(query: str) -> str:
    """Escolhe um perfil para a pergunta: 'noticias', 'profunda' ou 'geral'."""
    text = query or ''
    if _NEWS_RE.search(text):
        return 'noticias'
    if len(text) > 180 or len(text.split()) > 28 or _DEEP_RE.search(text):
        return 'profunda'
    return 'geral'


def resolve_profile(
    profiles: list[dict], requested: str | None, default_id: str | None, query: str, config: dict
) -> dict:
    """Perfil final a usar. Se o escolhido não tiver motor pronto, procura o próximo que tenha."""
    by_id = {p['id']: p for p in profiles}
    wanted = (requested or default_id or AUTO_ID).strip().lower()
    if wanted == AUTO_ID or (wanted in by_id and by_id[wanted].get('strategy') == 'auto'):
        wanted = classify_query(query)
    chosen = by_id.get(wanted) or by_id.get('geral') or profiles[0]
    if chosen.get('strategy') == 'auto':
        chosen = by_id.get('geral') or profiles[0]
    if profile_ready(chosen, config):
        return chosen
    for candidate in profiles:
        if candidate.get('strategy') != 'auto' and profile_ready(candidate, config):
            log.info('Perfil %s sem motor pronto; usando %s', chosen['id'], candidate['id'])
            return candidate
    return chosen


# ----------------------------------------------------------------------------------
# Execução
# ----------------------------------------------------------------------------------

LegacySearch = Callable[..., Awaitable[list[SearchResult]]]


async def _call_engine(
    request, engine: str, query: str, user, cfg: dict, params: dict, legacy_search: LegacySearch
) -> list[SearchResult]:
    count = cfg['web.search.result_count']
    filters = cfg['web.search.domain.filter_list']
    extra = dict(params or {})
    if engine == 'tavily':
        depth = extra.pop('search_depth', None) or cfg.get('web.search.tavily_search_depth') or 'basic'
        return await asyncio.to_thread(
            search_tavily, cfg['web.search.tavily_api_key'], query, count, filters, search_depth=depth, extra=extra or None
        )
    if engine == 'serper':
        return await search_serper(cfg['web.search.serper_api_key'], query, count, filters, extra=extra or None)
    if engine == 'brave':
        return await search_brave(cfg['web.search.brave_search_api_key'], query, count, filters, extra=extra or None)
    if engine == 'exa':
        return await asyncio.to_thread(
            search_exa,
            cfg['web.search.exa_api_key'],
            query,
            count,
            filters,
            max_content_length=cfg.get('web.search.exa_max_content_length'),
            extra=extra or None,
        )
    if engine == 'perplexity_search':
        return await asyncio.to_thread(
            search_perplexity_search,
            cfg['web.search.perplexity_api_key'],
            query,
            count,
            filters,
            cfg['web.search.perplexity_search_api_url'],
            user,
            extra=extra or None,
        )
    if engine == 'duckduckgo':
        return await asyncio.to_thread(
            search_duckduckgo,
            query,
            count,
            filters,
            concurrent_requests=cfg.get('web.search.concurrent_requests'),
            backend=cfg.get('web.search.ddgs_backend'),
            extra=extra or None,
        )
    if engine == 'searxng':
        kwargs = {'language': cfg.get('web.search.searxng_language') or 'all'}
        kwargs.update({k: v for k, v in extra.items() if k in ('language', 'time_range', 'categories', 'safesearch')})
        return await search_searxng(cfg['web.search.searxng_query_url'], query, count, filters, **kwargs)
    # Demais motores: usa o despachante original, sem ajustes por perfil.
    return await legacy_search(request, engine, query, user, config=cfg)


def _url_key(link: str) -> str:
    parsed = urlparse(link or '')
    host = (parsed.hostname or '').removeprefix('www.')
    return f'{host}{parsed.path.rstrip("/")}?{parsed.query}'.lower()


def fuse_results(result_lists: list[list[SearchResult]], count: int) -> list[SearchResult]:
    """Junta listas de motores diferentes: fusão por posição (RRF), sem links repetidos."""
    scores: dict[str, float] = {}
    best: dict[str, SearchResult] = {}
    for results in result_lists:
        for rank, item in enumerate(results or []):
            link = getattr(item, 'link', '') or ''
            if not link:
                continue
            key = _url_key(link)
            scores[key] = scores.get(key, 0.0) + 1.0 / (60 + rank)
            current = best.get(key)
            # Mantém a versão com o trecho mais longo (mais contexto para o modelo).
            if current is None or len(getattr(item, 'snippet', '') or '') > len(getattr(current, 'snippet', '') or ''):
                best[key] = item
    ordered = sorted(scores, key=lambda k: scores[k], reverse=True)
    return [best[k] for k in ordered[:count]]


async def run_profile(
    request, profile: dict, query: str, user, config: dict, legacy_search: LegacySearch
) -> tuple[list[SearchResult], dict]:
    """Executa um perfil. Devolve (resultados, info) com os motores usados."""
    ready = [e for e in profile.get('engines', []) if engine_ready(e['engine'], config)]
    if not ready:
        raise NoEngineReady(f"O perfil '{profile.get('name', profile['id'])}' não tem nenhum motor com chave configurada.")

    cfg = dict(config)
    cfg['web.search.result_count'] = profile.get('count') or config.get('web.search.result_count') or 5
    count = cfg['web.search.result_count']
    info: dict[str, Any] = {'profile': profile['id'], 'engines': [], 'failed': []}

    if profile.get('strategy') == 'merge':
        outcomes = await asyncio.gather(
            *[
                _call_engine(request, e['engine'], query, user, cfg, e.get('params') or {}, legacy_search)
                for e in ready
            ],
            return_exceptions=True,
        )
        lists = []
        for e, outcome in zip(ready, outcomes):
            if isinstance(outcome, Exception):
                log.warning('Motor %s falhou no perfil %s: %s', e['engine'], profile['id'], outcome)
                info['failed'].append(e['engine'])
            elif outcome:
                lists.append(outcome)
                info['engines'].append(e['engine'])
            else:
                info['failed'].append(e['engine'])
        return fuse_results(lists, count), info

    for e in ready:
        try:
            results = await _call_engine(request, e['engine'], query, user, cfg, e.get('params') or {}, legacy_search)
        except Exception as exc:
            log.warning('Motor %s falhou no perfil %s: %s', e['engine'], profile['id'], exc)
            info['failed'].append(e['engine'])
            continue
        if results:
            info['engines'].append(e['engine'])
            return list(results)[:count], info
        info['failed'].append(e['engine'])
    return [], info


async def search_with_profiles(
    request,
    query: str,
    user,
    config: dict,
    legacy_search: LegacySearch,
    *,
    requested: str | None = None,
) -> tuple[list[SearchResult], dict]:
    """Ponto de entrada: escolhe o perfil (pedido, padrão ou automático) e executa."""
    profiles = normalize_profiles(config.get(CONFIG_PROFILES))
    profile = resolve_profile(profiles, requested, config.get(CONFIG_DEFAULT_PROFILE), query, config)
    results, info = await run_profile(request, profile, query, user, config, legacy_search)
    log.info('Pesquisa web: perfil=%s motores=%s falhas=%s', info['profile'], info['engines'], info['failed'])
    return results, info


def describe_profiles(config: dict) -> dict[str, Any]:
    """Resumo para a interface: perfis, motores e se cada um está pronto."""
    profiles = normalize_profiles(config.get(CONFIG_PROFILES))
    return {
        # '' = sem perfil padrão (usa o motor único configurado); o seletor do chat trata '' como automático
        'default': config.get(CONFIG_DEFAULT_PROFILE) or '',
        'profiles': [
            {
                'id': p['id'],
                'name': p['name'],
                'description': p['description'],
                'strategy': p['strategy'],
                'ready': profile_ready(p, config),
                'engines': [{'engine': e['engine'], 'ready': engine_ready(e['engine'], config)} for e in p['engines']],
            }
            for p in profiles
        ],
    }

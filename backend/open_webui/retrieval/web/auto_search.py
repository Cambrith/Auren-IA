"""Pesquisa na web automática da Minerva.

Não há nada para o usuário escolher: para cada pergunta a Minerva decide sozinha que
motores usar, com base no tipo da pergunta e em quais motores têm chave configurada.

Três rotas internas:

* ``noticias``: assuntos recentes. Tenta Tavily (tópico notícias), Brave, Serper e
  DuckDuckGo, nessa ordem, e usa o primeiro que responder.
* ``geral``: perguntas comuns. Consulta até dois motores ao mesmo tempo (Tavily traz
  texto longo; Serper traz o ranking do Google) e funde os resultados.
* ``profunda``: pesquisas longas ou comparações. Igual à geral, mas com até três motores,
  Tavily no modo avançado e mais resultados.

Se nenhum motor com chave responder, o DuckDuckGo (sem chave) é o último recurso.
Os motores sem chave são ignorados.

Cota: o saldo real de Tavily e Serper é consultado (com cache). Motor sem saldo sai da
busca; motor com saldo baixo é poupado (a busca usa o outro, e ele só entra se for o único);
e o Tavily avançado, que custa 2 créditos, vira básico quando o saldo está curto.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import re
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from open_webui.retrieval.web import quota as Q
from open_webui.retrieval.web.brave import search_brave
from open_webui.retrieval.web.duckduckgo import search_duckduckgo
from open_webui.retrieval.web.exa import search_exa
from open_webui.retrieval.web.main import SearchResult
from open_webui.retrieval.web.perplexity_search import search_perplexity_search
from open_webui.retrieval.web.searxng import search_searxng
from open_webui.retrieval.web.serper import search_serper
from open_webui.retrieval.web.tavily import search_tavily

log = logging.getLogger(__name__)

# Chaves de configuração que cada motor exige para estar "pronto".
ENGINE_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    'duckduckgo': (),
    'tavily': ('web.search.tavily_api_key',),
    'exa': ('web.search.exa_api_key',),
    'brave': ('web.search.brave_search_api_key',),
    'serper': ('web.search.serper_api_key',),
    'perplexity_search': ('web.search.perplexity_api_key',),
    'searxng': ('web.search.searxng_query_url',),
}

DUCKDUCKGO_LAST_RESORT = {'engine': 'duckduckgo', 'params': {'region': 'br-pt'}}

# Rotas internas (não editáveis pelo usuário). Ordem = prioridade.
ROUTES: dict[str, dict[str, Any]] = {
    'noticias': {
        'name': 'Notícias recentes',
        'description': 'Assuntos do momento: Tavily (notícias da semana) primeiro; reserva em Brave, Serper e DuckDuckGo.',
        'strategy': 'fallback',
        'count': 6,
        'engines': [
            {'engine': 'tavily', 'params': {'topic': 'news', 'time_range': 'week'}},
            {'engine': 'brave', 'params': {'country': 'BR', 'search_lang': 'pt-br', 'freshness': 'pw'}},
            {'engine': 'serper', 'params': {'gl': 'br', 'hl': 'pt-br', 'tbs': 'qdr:w'}},
            {'engine': 'duckduckgo', 'params': {'region': 'br-pt', 'timelimit': 'w'}},
        ],
    },
    'geral': {
        'name': 'Geral',
        'description': 'Perguntas do dia a dia: junta Tavily (texto longo) e Serper (ranking do Google) e remove repetidos.',
        'strategy': 'merge',
        'max_engines': 2,
        'count': 5,
        'engines': [
            {'engine': 'tavily', 'params': {'country': 'brazil'}},
            {'engine': 'serper', 'params': {'gl': 'br', 'hl': 'pt-br'}},
            {'engine': 'brave', 'params': {'country': 'BR', 'search_lang': 'pt-br'}},
            {'engine': 'exa', 'params': {'userLocation': 'BR'}},
        ],
    },
    'profunda': {
        'name': 'Pesquisa profunda',
        'description': 'Comparações e pesquisas longas: até três motores ao mesmo tempo, Tavily no modo avançado.',
        'strategy': 'merge',
        'max_engines': 3,
        'count': 8,
        'engines': [
            {'engine': 'tavily', 'params': {'search_depth': 'advanced', 'country': 'brazil'}},
            {'engine': 'serper', 'params': {'gl': 'br', 'hl': 'pt-br'}},
            {'engine': 'exa', 'params': {'userLocation': 'BR'}},
            {'engine': 'brave', 'params': {'country': 'BR', 'search_lang': 'pt-br'}},
            {'engine': 'perplexity_search', 'params': {'country': 'BR'}},
        ],
    },
}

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

# Dicas aceitas da ferramenta (o modelo pode sugerir o tipo da pergunta).
_HINTS = {
    'noticias': 'noticias',
    'notícias': 'noticias',
    'news': 'noticias',
    'profunda': 'profunda',
    'deep': 'profunda',
    'geral': 'geral',
    'general': 'geral',
}


class NoEngineReady(Exception):
    """Nenhum motor está disponível (nem o DuckDuckGo)."""


def engine_ready(engine: str, config: dict) -> bool:
    """O motor tem tudo o que precisa para rodar agora?"""
    if engine == 'duckduckgo':
        return importlib.util.find_spec('ddgs') is not None
    required = ENGINE_REQUIREMENTS.get(engine)
    if required is None:
        return False
    return all(bool(config.get(key)) for key in required)


def classify_query(query: str, hint: str | None = None) -> str:
    """Tipo da pergunta: 'noticias', 'profunda' ou 'geral'. A dica do modelo vale mais que a heurística."""
    if hint and hint.strip().lower() in _HINTS:
        return _HINTS[hint.strip().lower()]
    text = query or ''
    if _NEWS_RE.search(text):
        return 'noticias'
    if len(text) > 180 or len(text.split()) > 28 or _DEEP_RE.search(text):
        return 'profunda'
    return 'geral'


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
    return await legacy_search(request, engine, query, user, config=cfg)


def _host(link: str) -> str:
    return (urlparse(link or '').hostname or '').removeprefix('www.').lower()


def _drop_google_pages(results: list[SearchResult]) -> list[SearchResult]:
    """O Serper às vezes devolve páginas do próprio Google (notícias, finanças, mapas): não servem de fonte."""
    return [r for r in results if not (_host(getattr(r, 'link', '')) == 'google.com' or _host(r.link).endswith('.google.com'))]


def _url_key(link: str) -> str:
    parsed = urlparse(link or '')
    return f'{_host(link)}{parsed.path.rstrip("/")}?{parsed.query}'.lower()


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


ADVANCED_TAVILY_MIN_CREDITS = 100


def _plan_by_quota(ready: list[dict], quotas: dict, strategy: str) -> tuple[list[dict], list[str]]:
    """Ordena/filtra os motores prontos pela cota. Devolve (motores a usar, motores poupados ou sem saldo)."""
    usable, skipped = [], []
    for e in ready:
        q = quotas.get(e['engine'])
        (skipped if q is not None and q.remaining <= 0 else usable).append(e)
    normal = [e for e in usable if not (quotas.get(e['engine']) and quotas[e['engine']].low)]
    low = [e for e in usable if e not in normal]
    if strategy == 'merge' and normal:
        # Há motor com folga: poupa os que estão acabando.
        return normal, [e['engine'] for e in skipped + low]
    return normal + low, [e['engine'] for e in skipped]


def _effective_params(e: dict, quotas: dict) -> dict:
    """Ajusta os parâmetros ao saldo: Tavily avançado (2 créditos) vira básico se o saldo está curto."""
    params = dict(e.get('params') or {})
    q = quotas.get(e['engine'])
    if e['engine'] == 'tavily' and params.get('search_depth') == 'advanced' and q is not None:
        if q.low or q.remaining < ADVANCED_TAVILY_MIN_CREDITS:
            params.pop('search_depth')
    return params


async def _run_engine(request, e: dict, query: str, user, cfg: dict, legacy_search: LegacySearch) -> list[SearchResult]:
    params = e.get('params') or {}
    results = await _call_engine(request, e['engine'], query, user, cfg, params, legacy_search)
    Q.note_usage(e['engine'], Q.cost_of(e['engine'], params))  # só chega aqui se a chamada não falhou
    return _drop_google_pages(list(results or [])) if e['engine'] == 'serper' else list(results or [])


async def run_route(
    request, route: dict, query: str, user, config: dict, legacy_search: LegacySearch
) -> tuple[list[SearchResult], dict]:
    """Executa uma rota. Devolve (resultados, info) com os motores usados e os que falharam."""
    cfg = dict(config)
    count = route.get('count') or config.get('web.search.result_count') or 5
    cfg['web.search.result_count'] = count
    ready = [e for e in route['engines'] if engine_ready(e['engine'], config)]
    info: dict[str, Any] = {'route': route.get('id'), 'engines': [], 'failed': [], 'spared': []}
    quotas = await Q.get_quotas([e['engine'] for e in ready], config)
    ready, info['spared'] = _plan_by_quota(ready, quotas, route['strategy'])
    ready = [{**e, 'params': _effective_params(e, quotas)} for e in ready]

    if route['strategy'] == 'merge':
        chosen = ready[: route.get('max_engines') or len(ready)]
        outcomes = await asyncio.gather(
            *[_run_engine(request, e, query, user, cfg, legacy_search) for e in chosen], return_exceptions=True
        )
        lists = []
        for e, outcome in zip(chosen, outcomes):
            if isinstance(outcome, Exception):
                log.warning('Motor %s falhou na rota %s: %s', e['engine'], route.get('id'), outcome)
                info['failed'].append(e['engine'])
            elif outcome:
                lists.append(outcome)
                info['engines'].append(e['engine'])
            else:
                info['failed'].append(e['engine'])
        if lists:
            return fuse_results(lists, count), info
    else:
        for e in ready:
            try:
                results = await _run_engine(request, e, query, user, cfg, legacy_search)
            except Exception as exc:
                log.warning('Motor %s falhou na rota %s: %s', e['engine'], route.get('id'), exc)
                info['failed'].append(e['engine'])
                continue
            if results:
                info['engines'].append(e['engine'])
                return results[:count], info
            info['failed'].append(e['engine'])

    # Último recurso: DuckDuckGo, que não precisa de chave.
    if engine_ready('duckduckgo', config) and 'duckduckgo' not in info['engines'] and 'duckduckgo' not in info['failed']:
        try:
            results = await _run_engine(request, DUCKDUCKGO_LAST_RESORT, query, user, cfg, legacy_search)
        except Exception as exc:
            log.warning('DuckDuckGo (último recurso) falhou: %s', exc)
            info['failed'].append('duckduckgo')
        else:
            if results:
                info['engines'].append('duckduckgo')
                return results[:count], info
    if not ready and not engine_ready('duckduckgo', config):
        raise NoEngineReady('Nenhum motor de pesquisa está disponível. Configure uma chave em Pesquisa na web.')
    return [], info


async def search_auto(
    request, query: str, user, config: dict, legacy_search: LegacySearch, *, hint: str | None = None
) -> tuple[list[SearchResult], dict]:
    """Ponto de entrada: classifica a pergunta e executa a rota certa."""
    kind = classify_query(query, hint)
    route = {**ROUTES[kind], 'id': kind}
    results, info = await run_route(request, route, query, user, config, legacy_search)
    log.info('Pesquisa web automática: rota=%s motores=%s falhas=%s poupados=%s', kind, info['engines'], info['failed'], info['spared'])
    return results, info


async def describe_routing(config: dict) -> dict[str, Any]:
    """Resumo para o painel do administrador: motores prontos, cota e como a Minerva decide."""
    quotas = await Q.get_quotas([n for n in ENGINE_REQUIREMENTS if engine_ready(n, config)], config)

    def engine_info(name: str) -> dict[str, Any]:
        q = quotas.get(name)
        return {'engine': name, 'ready': engine_ready(name, config), 'quota': q.public() if q else None}

    return {
        'engines': [engine_info(name) for name in ENGINE_REQUIREMENTS],
        'routes': [
            {
                'id': rid,
                'name': route['name'],
                'description': route['description'],
                'engines': [engine_info(e['engine']) for e in route['engines']],
            }
            for rid, route in ROUTES.items()
        ],
    }

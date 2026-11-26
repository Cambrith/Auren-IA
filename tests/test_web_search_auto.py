"""Testes da pesquisa na web automática (rotas, fusão, reserva, idioma e último recurso)."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

# O backend exige uma chave e grava dados ao importar; usa valores de teste e uma pasta temporária.
os.environ.setdefault('WEBUI_SECRET_KEY', 'chave-de-teste')
os.environ.setdefault('DATA_DIR', tempfile.mkdtemp(prefix='owu-test-'))

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

import pytest  # noqa: E402
from open_webui.retrieval.web import auto_search as A  # noqa: E402
from open_webui.retrieval.web import quota as Q  # noqa: E402
from open_webui.retrieval.web.main import SearchResult  # noqa: E402

BASE = {
    'web.search.result_count': 3,
    'web.search.domain.filter_list': [],
    'web.search.tavily_api_key': '',
    'web.search.serper_api_key': '',
    'web.search.brave_search_api_key': '',
    'web.search.exa_api_key': '',
    'web.search.perplexity_api_key': '',
    'web.search.tavily_search_depth': 'basic',
    'web.search.perplexity_search_api_url': 'https://api.perplexity.ai/search',
}


def cfg(**keys):
    return {**BASE, **{k.replace('__', '.'): v for k, v in keys.items()}}


def run(coro):
    return asyncio.run(coro)


def res(link, snippet='x'):
    return SearchResult(link=link, title=link, snippet=snippet)


@pytest.fixture(autouse=True)
def ddgs_present(monkeypatch):
    monkeypatch.setattr(A.importlib.util, 'find_spec', lambda name: object() if name == 'ddgs' else None)


@pytest.fixture(autouse=True)
def no_quota_by_default(monkeypatch):
    # Os testes nunca chamam a internet para ler saldo; cada teste de cota define o seu.
    set_quotas(monkeypatch, {})
    Q.clear_cache()


def set_quotas(monkeypatch, table):
    """table: motor -> (restante, limite). Motores fora da tabela não informam cota."""

    async def fake_get_quotas(engines, config):
        return {e: (Q.Quota(e, *table[e], 'api', time.time()) if e in table else None) for e in engines}

    monkeypatch.setattr(A.Q, 'get_quotas', fake_get_quotas)


def fake_engines(monkeypatch, table):
    """table: engine -> lista de resultados, Exception, ou callable. Registra as chamadas."""
    calls = []

    async def fake(request, engine, query, user, cfg_, params, legacy):
        calls.append((engine, dict(params or {})))
        out = table.get(engine, [])
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(A, '_call_engine', fake)
    return calls


def test_engine_ready_depends_on_keys():
    assert A.engine_ready('duckduckgo', cfg())
    assert not A.engine_ready('tavily', cfg())
    assert A.engine_ready('tavily', cfg(web__search__tavily_api_key='k'))
    assert not A.engine_ready('motor-inexistente', cfg())


@pytest.mark.parametrize(
    'query,expected',
    [
        ('quais as notícias de hoje sobre o dólar', 'noticias'),
        ('cotação do dólar agora', 'noticias'),
        ('compare Postgres e MySQL, prós e contras', 'profunda'),
        ('qual a capital da Austrália', 'geral'),
        ('x ' * 100, 'profunda'),
    ],
)
def test_classify_query(query, expected):
    assert A.classify_query(query) == expected


def test_model_hint_beats_heuristics():
    assert A.classify_query('qual a capital da Austrália', 'noticias') == 'noticias'
    assert A.classify_query('notícias de hoje', 'geral') == 'geral'
    assert A.classify_query('qualquer', 'tipo-desconhecido') == 'geral'


def test_geral_merges_two_engines_dedupes_and_drops_google_pages(monkeypatch):
    calls = fake_engines(
        monkeypatch,
        {
            'tavily': [res('https://www.a.com/x/', 'trecho longo e rico'), res('https://b.com/y')],
            'serper': [
                res('https://news.google.com/artigos/123'),
                res('https://a.com/x', 'curto'),
                res('https://c.com/z'),
            ],
        },
    )
    c = cfg(web__search__tavily_api_key='k', web__search__serper_api_key='k')
    results, info = run(A.search_auto(None, 'capital do Acre', None, c, None))
    links = [r.link for r in results]
    assert not any('google.com' in link for link in links)
    assert len(links) == 3 and links[0].rstrip('/').endswith('a.com/x')  # está nos dois: sobe ao topo
    assert [r.snippet for r in results if 'a.com' in r.link] == ['trecho longo e rico']
    assert info['engines'] == ['tavily', 'serper']
    assert dict(calls)['serper'] == {'gl': 'br', 'hl': 'pt-br'}
    assert dict(calls)['tavily'] == {'country': 'brazil'}


def test_geral_with_a_single_ready_engine_uses_only_it(monkeypatch):
    calls = fake_engines(monkeypatch, {'tavily': [res('https://a.com')]})
    results, info = run(A.search_auto(None, 'oi', None, cfg(web__search__tavily_api_key='k'), None))
    assert [e for e, _ in calls] == ['tavily'] and info['engines'] == ['tavily']
    assert [r.link for r in results] == ['https://a.com']


def test_geral_without_any_key_falls_to_duckduckgo(monkeypatch):
    calls = fake_engines(monkeypatch, {'duckduckgo': [res('https://ddg.com/1')]})
    results, info = run(A.search_auto(None, 'oi', None, cfg(), None))
    assert [e for e, _ in calls] == ['duckduckgo'] and info['engines'] == ['duckduckgo']
    assert calls[0][1] == {'region': 'br-pt'}


def test_geral_when_all_keyed_engines_fail_uses_duckduckgo(monkeypatch):
    fake_engines(monkeypatch, {'tavily': RuntimeError('x'), 'serper': [], 'duckduckgo': [res('https://ddg.com/1')]})
    c = cfg(web__search__tavily_api_key='k', web__search__serper_api_key='k')
    results, info = run(A.search_auto(None, 'oi', None, c, None))
    assert info['engines'] == ['duckduckgo'] and set(info['failed']) == {'tavily', 'serper'}


def test_noticias_is_a_fallback_chain_in_order(monkeypatch):
    calls = fake_engines(monkeypatch, {'tavily': RuntimeError('boom'), 'serper': [], 'duckduckgo': [res('https://n.com/1'), res('https://n.com/2')]})
    c = cfg(web__search__tavily_api_key='k', web__search__serper_api_key='k')
    results, info = run(A.search_auto(None, 'últimas notícias de hoje', None, c, None))
    assert [e for e, _ in calls] == ['tavily', 'serper', 'duckduckgo']  # brave sem chave: pulado
    assert dict(calls)['tavily'] == {'topic': 'news', 'time_range': 'week'}
    assert dict(calls)['duckduckgo'] == {'region': 'br-pt', 'timelimit': 'w'}
    assert len(results) == 2 and info['engines'] == ['duckduckgo']


def test_noticias_stops_at_first_engine_with_results(monkeypatch):
    calls = fake_engines(monkeypatch, {'tavily': [res('https://n.com/1')], 'serper': [res('https://s.com')]})
    c = cfg(web__search__tavily_api_key='k', web__search__serper_api_key='k')
    run(A.search_auto(None, 'notícias de hoje', None, c, None))
    assert [e for e, _ in calls] == ['tavily']


def test_duckduckgo_is_not_retried_after_failing_in_the_route(monkeypatch):
    calls = fake_engines(monkeypatch, {'duckduckgo': RuntimeError('limite')})
    results, info = run(A.search_auto(None, 'notícias de hoje', None, cfg(), None))
    assert [e for e, _ in calls] == ['duckduckgo'] and results == []
    assert info['failed'] == ['duckduckgo']


def test_profunda_uses_up_to_three_engines_and_advanced_tavily(monkeypatch):
    calls = fake_engines(
        monkeypatch,
        {
            'tavily': [res('https://t.com')],
            'serper': [res('https://s.com')],
            'exa': [res('https://e.com')],
            'brave': [res('https://b.com')],
        },
    )
    c = cfg(
        web__search__tavily_api_key='k',
        web__search__serper_api_key='k',
        web__search__exa_api_key='k',
        web__search__brave_search_api_key='k',
    )
    results, info = run(A.search_auto(None, 'compare Postgres e MySQL', None, c, None))
    assert [e for e, _ in calls] == ['tavily', 'serper', 'exa']  # no máximo 3, na ordem de prioridade
    assert dict(calls)['tavily'] == {'search_depth': 'advanced', 'country': 'brazil'}
    assert len(results) == 3


def test_no_engine_at_all_raises(monkeypatch):
    monkeypatch.setattr(A.importlib.util, 'find_spec', lambda name: None)
    with pytest.raises(A.NoEngineReady):
        run(A.search_auto(None, 'oi', None, cfg(), None))


def test_params_reach_the_adapters(monkeypatch):
    seen = {}

    async def fake_serper(key, query, count, filters, extra=None):
        seen['serper'] = (key, extra)
        return [res('https://s.com')]

    def fake_tavily(key, query, count, filters, search_depth='basic', extra=None):
        seen['tavily'] = (search_depth, extra)
        return [res('https://t.com')]

    monkeypatch.setattr(A, 'search_serper', fake_serper)
    monkeypatch.setattr(A, 'search_tavily', fake_tavily)
    c = cfg(web__search__serper_api_key='sk', web__search__tavily_api_key='tk')
    run(A._call_engine(None, 'serper', 'q', None, c, {'gl': 'br', 'hl': 'pt-br'}, None))
    run(A._call_engine(None, 'tavily', 'q', None, c, {'search_depth': 'advanced', 'country': 'brazil'}, None))
    assert seen['serper'] == ('sk', {'gl': 'br', 'hl': 'pt-br'})
    assert seen['tavily'] == ('advanced', {'country': 'brazil'})


def test_unknown_engine_goes_to_legacy_dispatcher():
    async def legacy(request, engine, query, user, config=None):
        return [res(f'https://{engine}.com')]

    out = run(A._call_engine(None, 'kagi', 'q', None, cfg(), {}, legacy))
    assert out[0].link == 'https://kagi.com'


def test_describe_routing_reports_readiness_without_leaking_keys():
    d = run(A.describe_routing(cfg(web__search__tavily_api_key='segredo-123')))
    assert {e['engine']: e['ready'] for e in d['engines']}['tavily'] is True
    assert {e['engine']: e['ready'] for e in d['engines']}['serper'] is False
    assert [r['id'] for r in d['routes']] == ['noticias', 'geral', 'profunda']
    assert 'segredo-123' not in str(d)


# ---------------------------------- cota ----------------------------------

BOTH = dict(web__search__tavily_api_key='k', web__search__serper_api_key='k')


def test_engine_without_balance_is_skipped(monkeypatch):
    set_quotas(monkeypatch, {'tavily': (0, 1000), 'serper': (2000, 2500)})
    calls = fake_engines(monkeypatch, {'tavily': [res('https://t.com')], 'serper': [res('https://s.com')]})
    results, info = run(A.search_auto(None, 'oi', None, cfg(**BOTH), None))
    assert [e for e, _ in calls] == ['serper'] and info['spared'] == ['tavily']


def test_low_quota_engine_is_spared_in_a_merge(monkeypatch):
    set_quotas(monkeypatch, {'tavily': (40, 1000), 'serper': (2000, 2500)})
    calls = fake_engines(monkeypatch, {'tavily': [res('https://t.com')], 'serper': [res('https://s.com')]})
    run(A.search_auto(None, 'oi', None, cfg(**BOTH), None))
    assert [e for e, _ in calls] == ['serper']


def test_when_every_engine_is_low_they_are_still_used(monkeypatch):
    set_quotas(monkeypatch, {'tavily': (40, 1000), 'serper': (100, 2500)})
    calls = fake_engines(monkeypatch, {'tavily': [res('https://t.com')], 'serper': [res('https://s.com')]})
    run(A.search_auto(None, 'oi', None, cfg(**BOTH), None))
    assert sorted(e for e, _ in calls) == ['serper', 'tavily']


def test_low_quota_engine_becomes_reserve_in_news(monkeypatch):
    set_quotas(monkeypatch, {'tavily': (40, 1000), 'serper': (2000, 2500)})
    calls = fake_engines(monkeypatch, {'tavily': [res('https://t.com')], 'serper': [res('https://s.com/1')]})
    results, info = run(A.search_auto(None, 'notícias de hoje', None, cfg(**BOTH), None))
    assert [e for e, _ in calls] == ['serper']  # serper responde primeiro; o Tavily fica de reserva
    assert info['engines'] == ['serper']


def test_advanced_tavily_falls_back_to_basic_when_credits_are_short():
    low = {'tavily': Q.Quota('tavily', 60, 1000, 'api', time.time())}
    plenty = {'tavily': Q.Quota('tavily', 900, 1000, 'api', time.time())}
    e = {'engine': 'tavily', 'params': {'search_depth': 'advanced', 'country': 'brazil'}}
    assert A._effective_params(e, low) == {'country': 'brazil'}
    assert A._effective_params(e, plenty)['search_depth'] == 'advanced'
    assert A._effective_params(e, {})['search_depth'] == 'advanced'  # sem cota conhecida: não mexe


def test_successful_search_discounts_the_cached_balance(monkeypatch):
    Q.clear_cache()
    Q._cache['tavily'] = Q.Quota('tavily', 100, 1000, 'api', time.time())
    Q._cache['serper'] = Q.Quota('serper', 100, 2500, 'api', time.time())
    Q.note_usage('tavily', Q.cost_of('tavily', {'search_depth': 'advanced'}))
    Q.note_usage('serper', Q.cost_of('serper', {}))
    assert Q._cache['tavily'].remaining == 98 and Q._cache['serper'].remaining == 99
    Q.note_usage('tavily', 500)
    assert Q._cache['tavily'].remaining == 0  # nunca fica negativo


def test_quota_low_and_exhausted_flags():
    now = time.time()
    assert not Q.Quota('t', 900, 1000, 'api', now).low
    assert Q.Quota('t', 100, 1000, 'api', now).low  # abaixo de 15%
    assert Q.Quota('t', 20, 10000, 'api', now).low  # poucas consultas absolutas
    assert Q.Quota('t', 0, 1000, 'api', now).public()['exhausted']


def test_get_quota_uses_cache_and_ignores_unknown_or_unkeyed_engines(monkeypatch):
    Q.clear_cache()
    hits = []

    async def fake_fetch(key):
        hits.append(key)
        return Q.Quota('tavily', 500, 1000, 'api', time.time())

    monkeypatch.setitem(Q._FETCHERS, 'tavily', ('web.search.tavily_api_key', fake_fetch))
    c = cfg(web__search__tavily_api_key='k')
    first = run(Q.get_quota('tavily', c))
    second = run(Q.get_quota('tavily', c))
    assert first.remaining == 500 and second is first and hits == ['k']  # segunda vez vem do cache
    assert run(Q.get_quota('tavily', cfg())) is None  # sem chave
    assert run(Q.get_quota('duckduckgo', c)) is None  # motor sem API de saldo


def test_get_quota_keeps_last_value_when_the_balance_api_fails(monkeypatch):
    Q.clear_cache()
    Q._cache['tavily'] = Q.Quota('tavily', 321, 1000, 'api', time.time() - 10_000)  # vencido

    async def boom(key):
        raise RuntimeError('fora do ar')

    monkeypatch.setitem(Q._FETCHERS, 'tavily', ('web.search.tavily_api_key', boom))
    got = run(Q.get_quota('tavily', cfg(web__search__tavily_api_key='k')))
    assert got is not None and got.remaining == 321

"""Testes dos perfis de pesquisa na web (reserva, junção, escolha automática, idioma)."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

# O backend exige uma chave e grava dados ao importar; usa valores de teste e uma pasta temporária.
os.environ.setdefault('WEBUI_SECRET_KEY', 'chave-de-teste')
os.environ.setdefault('DATA_DIR', tempfile.mkdtemp(prefix='owu-test-'))

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

import pytest  # noqa: E402
from open_webui.retrieval.web import profiles as P  # noqa: E402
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
    'web.search.profiles': [],
    'web.search.default_profile': '',
}


def cfg(**keys):
    return {**BASE, **{k.replace('__', '.'): v for k, v in keys.items()}}


def run(coro):
    return asyncio.run(coro)


def res(link, snippet='x'):
    return SearchResult(link=link, title=link, snippet=snippet)


@pytest.fixture(autouse=True)
def ddgs_present(monkeypatch):
    # Os testes não dependem do pacote ddgs estar instalado.
    monkeypatch.setattr(P.importlib.util, 'find_spec', lambda name: object() if name == 'ddgs' else None)


def test_normalize_uses_defaults_when_empty_or_invalid():
    assert [p['id'] for p in P.normalize_profiles([])] == [p['id'] for p in P.DEFAULT_PROFILES]
    assert P.normalize_profiles('lixo')[0]['id'] == 'auto'


def test_normalize_cleans_and_dedupes():
    out = P.normalize_profiles(
        [
            {'id': 'A', 'engines': ['tavily', {'engine': 'exa', 'params': {'k': 1}}], 'strategy': 'zzz', 'count': 99},
            {'id': 'a', 'engines': []},
            {'nome': 'sem id'},
        ]
    )
    assert [p['id'] for p in out] == ['a']
    assert out[0]['strategy'] == 'fallback' and out[0]['count'] is None
    assert out[0]['engines'][1] == {'engine': 'exa', 'params': {'k': 1}}


def test_engine_ready_depends_on_keys():
    assert P.engine_ready('duckduckgo', cfg())
    assert not P.engine_ready('tavily', cfg())
    assert P.engine_ready('tavily', cfg(web__search__tavily_api_key='k'))
    assert not P.engine_ready('motor-inexistente', cfg())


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
    assert P.classify_query(query) == expected


def test_resolve_profile_falls_back_to_a_ready_profile():
    profiles = P.normalize_profiles([])
    # Sem nenhuma chave, só o DuckDuckGo está pronto: 'profunda' (sem DDG) cai para um perfil com DDG.
    chosen = P.resolve_profile(profiles, 'profunda', None, 'q', cfg())
    assert any(e['engine'] == 'duckduckgo' for e in chosen['engines'])
    # Com chave do Tavily, 'profunda' fica pronto e é respeitado.
    chosen = P.resolve_profile(profiles, 'profunda', None, 'q', cfg(web__search__tavily_api_key='k'))
    assert chosen['id'] == 'profunda'


def test_resolve_profile_auto_uses_classifier_and_default():
    profiles = P.normalize_profiles([])
    c = cfg(web__search__tavily_api_key='k')
    assert P.resolve_profile(profiles, 'auto', None, 'notícias de hoje', c)['id'] == 'noticias'
    assert P.resolve_profile(profiles, None, 'rapida', 'qualquer', c)['id'] == 'rapida'


def test_fallback_skips_failures_and_empty_results(monkeypatch):
    calls = []

    async def fake(request, engine, query, user, cfg_, params, legacy):
        calls.append(engine)
        if engine == 'tavily':
            raise RuntimeError('boom')
        if engine == 'serper':
            return []
        return [res('https://a.com/1'), res('https://b.com/2'), res('https://c.com/3'), res('https://d.com/4')]

    monkeypatch.setattr(P, '_call_engine', fake)
    profile = {
        'id': 't',
        'strategy': 'fallback',
        'count': 2,
        'engines': [{'engine': 'tavily'}, {'engine': 'serper'}, {'engine': 'duckduckgo'}, {'engine': 'brave'}],
    }
    c = cfg(web__search__tavily_api_key='k', web__search__serper_api_key='k', web__search__brave_search_api_key='k')
    results, info = run(P.run_profile(None, profile, 'q', None, c, None))
    assert calls == ['tavily', 'serper', 'duckduckgo']  # brave nem foi chamado
    assert [r.link for r in results] == ['https://a.com/1', 'https://b.com/2']  # respeita count=2
    assert info['engines'] == ['duckduckgo'] and info['failed'] == ['tavily', 'serper']


def test_merge_fuses_and_dedupes(monkeypatch):
    lists = {
        'tavily': [res('https://www.a.com/x/'), res('https://b.com/y')],
        'exa': [res('https://a.com/x', snippet='trecho bem mais longo'), res('https://c.com/z')],
    }

    async def fake(request, engine, query, user, cfg_, params, legacy):
        if engine == 'brave':
            raise RuntimeError('fora do ar')
        return lists[engine]

    monkeypatch.setattr(P, '_call_engine', fake)
    profile = {
        'id': 'm',
        'strategy': 'merge',
        'count': 5,
        'engines': [{'engine': 'tavily'}, {'engine': 'exa'}, {'engine': 'brave'}],
    }
    c = cfg(web__search__tavily_api_key='k', web__search__exa_api_key='k', web__search__brave_search_api_key='k')
    results, info = run(P.run_profile(None, profile, 'q', None, c, None))
    links = [r.link for r in results]
    assert len(links) == 3  # a.com/x aparece uma vez só
    assert links[0].rstrip('/').endswith('a.com/x')  # aparece nas duas listas: sobe para o topo
    assert [r.snippet for r in results if 'a.com' in r.link] == ['trecho bem mais longo']
    assert info['failed'] == ['brave'] and set(info['engines']) == {'tavily', 'exa'}


def test_run_profile_without_ready_engine_raises():
    profile = {'id': 'x', 'name': 'X', 'strategy': 'fallback', 'engines': [{'engine': 'tavily'}]}
    with pytest.raises(P.NoEngineReady):
        run(P.run_profile(None, profile, 'q', None, cfg(), None))


def test_params_reach_the_adapters(monkeypatch):
    seen = {}

    async def fake_serper(key, query, count, filters, extra=None):
        seen['serper'] = (key, extra)
        return [res('https://s.com')]

    def fake_tavily(key, query, count, filters, search_depth='basic', extra=None):
        seen['tavily'] = (search_depth, extra)
        return [res('https://t.com')]

    monkeypatch.setattr(P, 'search_serper', fake_serper)
    monkeypatch.setattr(P, 'search_tavily', fake_tavily)
    c = cfg(web__search__serper_api_key='sk', web__search__tavily_api_key='tk')
    run(P._call_engine(None, 'serper', 'q', None, c, {'gl': 'br', 'hl': 'pt-br'}, None))
    run(P._call_engine(None, 'tavily', 'q', None, c, {'search_depth': 'advanced', 'country': 'brazil'}, None))
    assert seen['serper'] == ('sk', {'gl': 'br', 'hl': 'pt-br'})
    assert seen['tavily'] == ('advanced', {'country': 'brazil'})


def test_unknown_engine_goes_to_legacy_dispatcher():
    async def legacy(request, engine, query, user, config=None):
        return [res(f'https://{engine}.com')]

    out = run(P._call_engine(None, 'kagi', 'q', None, cfg(), {}, legacy))
    assert out[0].link == 'https://kagi.com'


def test_describe_profiles_reports_readiness():
    d = P.describe_profiles(cfg(web__search__tavily_api_key='k', web__search__default_profile='geral'))
    by_id = {p['id']: p for p in d['profiles']}
    assert d['default'] == 'geral'
    assert by_id['profunda']['ready'] is True
    assert {e['engine']: e['ready'] for e in by_id['geral']['engines']}['tavily'] is True
    assert {e['engine']: e['ready'] for e in by_id['geral']['engines']}['serper'] is False
    assert 'key' not in str(d).lower() or 'api_key' not in str(d)  # nenhuma chave vaza

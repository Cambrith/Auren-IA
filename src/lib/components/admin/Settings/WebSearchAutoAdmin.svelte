<script lang="ts">
	import { getContext, onMount } from 'svelte';

	import { getWebSearchAuto, type WebSearchRoute } from '$lib/apis/retrieval';
	import SensitiveInput from '$lib/components/common/SensitiveInput.svelte';
	import AdminSettingField from './AdminSettingField.svelte';

	const i18n = getContext<typeof import('$lib/i18n').default>('i18n');

	// Mesmo objeto do formulário de pesquisa: as chaves são salvas pelo botão Salvar de sempre.
	export let webConfig: any;
	// Mude este número depois de salvar para recarregar o que está "pronto".
	export let refresh = 0;

	let routes: WebSearchRoute[] = [];
	let loaded = false;

	const keyEngines: { label: string; field: string; note: string; url?: boolean }[] = [
		{
			label: 'Tavily',
			field: 'TAVILY_API_KEY',
			note: 'Traz o texto da página já extraído. Plano gratuito de 1.000 créditos por mês.'
		},
		{
			label: 'Serper (Google)',
			field: 'SERPER_API_KEY',
			note: 'Ranking do Google, bom para fontes oficiais e erros técnicos. Cerca de 2.500 consultas grátis.'
		},
		{
			label: 'Exa',
			field: 'EXA_API_KEY',
			note: 'Busca semântica, reforça pesquisas profundas. Crédito grátis inicial; depois pago por uso.'
		},
		{
			label: 'Brave Search',
			field: 'BRAVE_SEARCH_API_KEY',
			note: 'Índice próprio. Pré-pago com crédito mensal; costuma exigir cartão.'
		},
		{
			label: 'Perplexity Search',
			field: 'PERPLEXITY_API_KEY',
			note: 'Pago, cerca de US$ 5 por 1.000 buscas.'
		},
		{
			label: 'SearXNG',
			field: 'SEARXNG_QUERY_URL',
			note: 'Endereço do seu SearXNG (ex.: http://localhost:8888/search). Você hospeda.',
			url: true
		}
	];

	const load = async () => {
		const data = await getWebSearchAuto(localStorage.token);
		if (!data) return;
		routes = data.routes;
		loaded = true;
	};

	onMount(load);
	$: refresh, loaded && load();

	const engineLabel = (id: string) =>
		({
			duckduckgo: 'DuckDuckGo',
			tavily: 'Tavily',
			exa: 'Exa',
			brave: 'Brave',
			serper: 'Serper',
			perplexity_search: 'Perplexity',
			searxng: 'SearXNG'
		})[id] ?? id;
</script>

<AdminSettingField
	label={$i18n.t('Automatic search')}
	description={$i18n.t(
		'Minerva chooses the best engine for each question on its own. Green means the engine already has its key; gray is skipped. DuckDuckGo is the last resort and needs no key.'
	)}
>
	<div class="flex flex-col gap-1.5">
		{#each routes as r (r.id)}
			<div class="rounded-lg border border-gray-100/50 px-2.5 py-1.5 dark:border-white/[0.06]">
				<div class="text-xs font-medium text-gray-800 dark:text-gray-200">{r.name}</div>
				<div class="mt-0.5 text-[0.6875rem] text-gray-500 dark:text-gray-400">{r.description}</div>
				<div class="mt-1 flex flex-wrap gap-1">
					{#each r.engines as e (e.engine)}
						<span
							class="rounded-md px-1.5 py-0.5 text-[0.6875rem] {e.ready
								? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
								: 'bg-gray-100 text-gray-400 dark:bg-gray-800 dark:text-gray-500'}"
						>
							{engineLabel(e.engine)}
						</span>
					{/each}
				</div>
			</div>
		{/each}
	</div>
</AdminSettingField>

<AdminSettingField
	label={$i18n.t('Search engine keys')}
	description={$i18n.t('Fill in only the engines you want to use, then click Save.')}
>
	<div class="flex flex-col gap-2">
		{#each keyEngines as eng (eng.field)}
			<div>
				<div class="mb-0.5 text-xs text-gray-600 dark:text-gray-400">{eng.label}</div>
				<SensitiveInput
					variant="settings"
					required={false}
					placeholder={eng.url ? 'http://localhost:8888/search' : 'sk-...'}
					bind:value={webConfig[eng.field]}
				/>
				<div class="mt-0.5 text-[0.6875rem] text-gray-400 dark:text-gray-500">{eng.note}</div>
			</div>
		{/each}
	</div>
</AdminSettingField>

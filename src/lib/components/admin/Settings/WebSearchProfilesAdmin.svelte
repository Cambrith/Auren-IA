<script lang="ts">
	import { getContext, onMount } from 'svelte';
	import { toast } from 'svelte-sonner';

	import {
		getWebSearchProfiles,
		updateWebSearchProfiles,
		type WebSearchProfile
	} from '$lib/apis/retrieval';
	import SensitiveInput from '$lib/components/common/SensitiveInput.svelte';
	import SettingsSelect from '$lib/components/common/SettingsSelect.svelte';
	import AdminSettingRow from './AdminSettingRow.svelte';
	import AdminSettingField from './AdminSettingField.svelte';

	const i18n = getContext<typeof import('$lib/i18n').default>('i18n');

	// Mesmo objeto do formulário de pesquisa: as chaves são salvas pelo botão Salvar de sempre.
	export let webConfig: any;
	// Mude este número depois de salvar para recarregar o que está "pronto".
	export let refresh = 0;

	let profiles: WebSearchProfile[] = [];
	let defaultProfile = '';
	let loaded = false;

	const keyEngines: { label: string; field: string; note: string; url?: boolean }[] = [
		{
			label: 'Tavily',
			field: 'TAVILY_API_KEY',
			note: 'Feito para IA. Plano gratuito de 1.000 créditos por mês, sem cartão.'
		},
		{
			label: 'Exa',
			field: 'EXA_API_KEY',
			note: 'Busca semântica, boa para pesquisa. Crédito grátis inicial; depois pago por uso.'
		},
		{
			label: 'Brave Search',
			field: 'BRAVE_SEARCH_API_KEY',
			note: 'Índice próprio. Pré-pago com crédito mensal; costuma exigir cartão.'
		},
		{
			label: 'Serper (Google)',
			field: 'SERPER_API_KEY',
			note: 'Resultados do Google. Cerca de 2.500 consultas grátis para começar.'
		},
		{
			label: 'Perplexity Search',
			field: 'PERPLEXITY_API_KEY',
			note: 'Pago, cerca de US$ 5 por 1.000 buscas.'
		},
		{
			label: 'SearXNG',
			field: 'SEARXNG_QUERY_URL',
			note: 'Endereço do seu SearXNG (ex.: http://localhost:8888/search). Privado, mas você hospeda.',
			url: true
		}
	];

	const load = async () => {
		const data = await getWebSearchProfiles(localStorage.token);
		if (!data) return;
		profiles = data.profiles;
		defaultProfile = data.default;
		loaded = true;
	};

	onMount(load);
	$: refresh, loaded && load();

	const changeDefault = async () => {
		try {
			const res = await updateWebSearchProfiles(localStorage.token, { default: defaultProfile });
			profiles = res.profiles;
			toast.success($i18n.t('Saved'));
		} catch (error) {
			toast.error(`${error}`);
		}
	};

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

<AdminSettingRow
	label={$i18n.t('Default search profile')}
	description={$i18n.t(
		'Profiles combine several search engines, with automatic fallback. Leave empty to use only the single engine below.'
	)}
	let:labelId
>
	<SettingsSelect
		id={`${labelId}-control`}
		bind:value={defaultProfile}
		on:change={changeDefault}
		placeholder={$i18n.t('Single engine (below)')}
	>
		<option value="">{$i18n.t('Single engine (below)')}</option>
		{#each profiles as p (p.id)}
			<option value={p.id}>{p.name}</option>
		{/each}
	</SettingsSelect>
</AdminSettingRow>

{#if profiles.length}
	<AdminSettingField
		label={$i18n.t('Available profiles')}
		description={$i18n.t('Green means the engine already has its key; gray will be skipped.')}
	>
		<div class="flex flex-col gap-1.5">
			{#each profiles.filter((p) => p.strategy !== 'auto') as p (p.id)}
				<div class="rounded-lg border border-gray-100/50 px-2.5 py-1.5 dark:border-white/[0.06]">
					<div class="flex items-baseline justify-between gap-2">
						<div class="text-xs font-medium text-gray-800 dark:text-gray-200">{p.name}</div>
						<div class="text-[0.6875rem] text-gray-400">
							{p.strategy === 'merge' ? $i18n.t('merge results') : $i18n.t('fallback in order')}
						</div>
					</div>
					<div class="mt-0.5 text-[0.6875rem] text-gray-500 dark:text-gray-400">{p.description}</div>
					<div class="mt-1 flex flex-wrap gap-1">
						{#each p.engines as e (e.engine)}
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
{/if}

<AdminSettingField
	label={$i18n.t('Search engine keys')}
	description={$i18n.t(
		'Fill in only the engines you want to use, then click Save. DuckDuckGo needs no key.'
	)}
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

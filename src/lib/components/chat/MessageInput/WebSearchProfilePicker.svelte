<script lang="ts">
	import { getContext, onMount } from 'svelte';

	import { getWebSearchProfiles } from '$lib/apis/retrieval';
	import { webSearchProfile, webSearchProfiles } from '$lib/stores/webSearchProfile';

	const i18n = getContext<typeof import('$lib/i18n').default>('i18n');

	onMount(async () => {
		const data = await getWebSearchProfiles(localStorage.token);
		if (!data) return;
		webSearchProfiles.set(data.profiles);
		// Escolha antiga que não existe mais: volta para o automático.
		if (!data.profiles.some((p) => p.id === $webSearchProfile)) {
			webSearchProfile.set('auto');
		}
	});

	const hint = (p: { description: string; ready: boolean }) =>
		p.ready ? p.description : `${p.description} (${$i18n.t('No search engine configured for this profile')})`;
</script>

{#if $webSearchProfiles.length > 1}
	<div class="px-2 pb-1 pt-0.5" role="group" aria-label={$i18n.t('Search profile')}>
		<div class="mb-1 pl-[1.375rem] text-[0.6875rem] text-gray-500 dark:text-gray-400">
			{$i18n.t('Search profile')}
		</div>
		<div class="flex flex-wrap gap-1 pl-[1.375rem]">
			{#each $webSearchProfiles as p (p.id)}
				<button
					type="button"
					title={hint(p)}
					aria-pressed={$webSearchProfile === p.id}
					class="rounded-lg px-2 py-0.5 text-[0.6875rem] transition-colors cursor-pointer {$webSearchProfile ===
					p.id
						? 'bg-gray-900 text-white dark:bg-white dark:text-gray-900'
						: 'bg-gray-100 text-gray-700 hover:bg-gray-200 dark:bg-gray-800 dark:text-gray-300 dark:hover:bg-gray-700'} {p.ready
						? ''
						: 'opacity-50'}"
					on:click|stopPropagation={() => webSearchProfile.set(p.id)}
				>
					{p.name}
				</button>
			{/each}
		</div>
	</div>
{/if}

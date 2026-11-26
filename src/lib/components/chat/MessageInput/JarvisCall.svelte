<script lang="ts">
	import { getContext, onDestroy } from 'svelte';

	import { showCallOverlay } from '$lib/stores';
	import { jarvisActive } from '$lib/stores/jarvisVoice';
	import type { RealtimeCall } from '$lib/utils/realtime';
	import CallPanel from './CallPanel.svelte';
	import JarvisOrb from './JarvisOrb.svelte';

	const i18n = getContext<any>('i18n');

	// Mesmas propriedades que o CallPanel recebia dentro do painel de abas.
	export let bridge: RealtimeCall;
	export let callMode = 'current';
	export let files: any[];
	export let submitPrompt: Function;
	export let stopResponse: Function;
	export let modelId: string;
	export let chatId: string;
	export let eventTarget: EventTarget;

	// Fechar a tela desmonta o CallPanel, que solta o microfone e para o áudio sozinho.
	// O orbe completo só existe na chamada comum; a ponte em tempo real mantém o dela.
	$: jarvisActive.set(callMode !== 'bridge');
	onDestroy(() => jarvisActive.set(false));

	const leave = () => showCallOverlay.set(false);
	const onKeydown = (event: KeyboardEvent) => {
		if (event.key === 'Escape') leave();
	};
</script>

<svelte:window on:keydown={onKeydown} />

<!--
	Modo de voz da Minerva: tela cheia, fundo escuro com brilho azul, orbe no centro e
	anéis pulsando ao redor. Não depende do painel de abas (que deixava o orbe torto ou
	a tela vazia quando a aba "Voz" não abria).
-->
<div
	class="jarvis"
	role="dialog"
	aria-modal="true"
	aria-label={$i18n.t('Voice mode')}
>
	{#if callMode !== 'bridge'}
		<JarvisOrb />
	{/if}

	<header class="jarvis-header">
		<div class="jarvis-title">MINERVA</div>
		<div class="jarvis-hint">{$i18n.t('Speak with Minerva · Esc to leave')}</div>
	</header>

	<div class="jarvis-stage">
		<CallPanel
			{bridge}
			bind:callMode
			bind:files
			{submitPrompt}
			{stopResponse}
			{modelId}
			{chatId}
			{eventTarget}
			on:close={leave}
		/>
	</div>
</div>

<style>
	.jarvis {
		position: fixed;
		inset: 0;
		z-index: 9990;
		display: flex;
		flex-direction: column;
		align-items: center;
		overflow: hidden;
		color: #e6edf7;
		background:
			radial-gradient(
				ellipse at 50% 42%,
				rgba(37, 99, 235, 0.3) 0%,
				rgba(12, 22, 44, 0.9) 48%,
				transparent 100%
			),
			#060b14;
	}

	.jarvis-header {
		position: relative;
		z-index: 1;
		padding-top: 1.5rem;
		text-align: center;
	}
	.jarvis-title {
		font-size: 0.8125rem;
		font-weight: 600;
		letter-spacing: 0.42em;
		padding-left: 0.42em; /* compensa o espaçamento da última letra */
		color: rgba(147, 197, 253, 0.9);
	}
	.jarvis-hint {
		margin-top: 0.35rem;
		font-size: 0.6875rem;
		color: rgba(148, 163, 184, 0.75);
	}

	.jarvis-stage {
		position: relative;
		z-index: 1;
		flex: 1;
		min-height: 0;
		width: 100%;
		display: flex;
		justify-content: center;
		align-items: stretch;
	}
	/* O CallOverlay foi feito para ocupar a altura do contêiner e se centralizar nele. */
	.jarvis-stage :global(> div) {
		height: 100%;
	}
</style>

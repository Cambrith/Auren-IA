<script lang="ts">
	import { getContext } from 'svelte';

	import { showCallOverlay } from '$lib/stores';
	import type { RealtimeCall } from '$lib/utils/realtime';
	import CallPanel from './CallPanel.svelte';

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
	<div class="jarvis-glow" aria-hidden="true"></div>
	<div class="jarvis-ring jarvis-ring-1" aria-hidden="true"></div>
	<div class="jarvis-ring jarvis-ring-2" aria-hidden="true"></div>
	<div class="jarvis-ring jarvis-ring-3" aria-hidden="true"></div>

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

	.jarvis-glow {
		position: absolute;
		left: 50%;
		top: 42%;
		width: 28rem;
		height: 28rem;
		transform: translate(-50%, -50%);
		border-radius: 9999px;
		background: radial-gradient(circle, rgba(96, 165, 250, 0.28), transparent 68%);
		filter: blur(8px);
		pointer-events: none;
	}

	.jarvis-ring {
		position: absolute;
		left: 50%;
		top: 42%;
		border-radius: 9999px;
		border: 1px solid rgba(96, 165, 250, 0.28);
		transform: translate(-50%, -50%) scale(1);
		pointer-events: none;
		animation: jarvis-pulse 5.4s ease-in-out infinite;
	}
	.jarvis-ring-1 {
		width: 15rem;
		height: 15rem;
	}
	.jarvis-ring-2 {
		width: 21rem;
		height: 21rem;
		animation-delay: 1.2s;
		border-color: rgba(96, 165, 250, 0.18);
	}
	.jarvis-ring-3 {
		width: 28rem;
		height: 28rem;
		animation-delay: 2.4s;
		border-color: rgba(96, 165, 250, 0.1);
	}

	@keyframes jarvis-pulse {
		0%,
		100% {
			transform: translate(-50%, -50%) scale(0.94);
			opacity: 0.55;
		}
		50% {
			transform: translate(-50%, -50%) scale(1.06);
			opacity: 1;
		}
	}

	@media (prefers-reduced-motion: reduce) {
		.jarvis-ring {
			animation: none;
		}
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

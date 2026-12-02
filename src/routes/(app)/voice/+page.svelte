<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import { goto } from '$app/navigation';

	import JarvisOrb from '$lib/components/chat/MessageInput/JarvisOrb.svelte';
	import AgentLog from '$lib/components/voice/AgentLog.svelte';
	import ApprovalQueue from '$lib/components/voice/ApprovalQueue.svelte';
	import TelemetryStrip from '$lib/components/voice/TelemetryStrip.svelte';
	import {
		VoiceLink,
		voiceOrb,
		voiceOrbBins,
		voiceSession,
		voiceStateLabel,
		type VoiceView
	} from '$lib/stores/voice';

	// Modo Voz: abrir esta rota liga o pipeline (microfone, VAD, STT, TTS); sair dela o desliga.
	const link = new VoiceLink();

	// Teto de quadros por estado: barato na UHD 620. Janela oculta = 0 fps (o navegador pausa o rAF).
	const ORB_FPS = { idle: 12, listening: 30, thinking: 30, tool_call: 30, speaking: 45 };

	let typed = '';

	const VIEWS: { id: VoiceView; label: string }[] = [
		{ id: 'orb', label: 'Orbe' },
		{ id: 'agents', label: 'Agentes' },
		{ id: 'approvals', label: 'Aprovações' }
	];

	const setView = (view: VoiceView) => {
		voiceSession.update((s) => ({ ...s, view }));
		link.send({ cmd: 'view', view });
	};

	const toggle = () => link.send({ cmd: 'toggle' });

	const leave = async () => {
		link.close();
		await goto(sessionStorage.getItem('minerva.lastPath') || '/');
	};

	const sendTyped = () => {
		const text = typed.trim();
		if (!text) return;
		link.send({ cmd: 'text', text });
		typed = '';
	};

	const onKeydown = (event: KeyboardEvent) => {
		const target = event.target as HTMLElement | null;
		if (target && ['INPUT', 'TEXTAREA'].includes(target.tagName)) {
			if (event.key === 'Escape') target.blur();
			return;
		}
		if (event.key === 'Escape') void leave();
		else if (event.key === ' ') {
			event.preventDefault();
			toggle();
		}
	};

	onMount(() => {
		link.open();
		// Atalho global (minerva-trigger) quando já estamos no Modo Voz.
		window.addEventListener('minerva-voice-toggle', toggle);
		document.body.classList.add('minerva-voice-active');
	});

	onDestroy(() => {
		link.close();
		if (typeof window !== 'undefined') {
			window.removeEventListener('minerva-voice-toggle', toggle);
			document.body.classList.remove('minerva-voice-active');
		}
	});

	$: s = $voiceSession;
	$: lastUser = [...s.transcript].reverse().find((l) => l.role === 'user')?.text ?? '';
	$: lastReply = s.partial || ([...s.transcript].reverse().find((l) => l.role === 'assistant')?.text ?? '');
	$: hint =
		s.state === 'listening'
			? 'Pode falar, Mestre · Espaço pausa'
			: s.state === 'idle'
				? 'Escuta pausada · Espaço retoma'
				: s.state === 'speaking' || s.state === 'thinking' || s.state === 'tool_call'
					? 'Espaço interrompe'
					: '';
</script>

<svelte:head>
	<title>Minerva Voz</title>
</svelte:head>

<svelte:window on:keydown={onKeydown} />

<div class="voice" role="application" aria-label="Minerva Voz">
	<div class="orb" class:dim={s.view !== 'orb'}>
		<JarvisOrb voice={voiceOrb} bins={voiceOrbBins} particles={1800} maxFps={ORB_FPS} />
	</div>

	<header class="top">
		<div class="brand">
			<span class="title">MINERVA</span>
			<span class="state {s.state}">
				<span class="mic" class:on={s.mic} aria-label={s.mic ? 'Microfone ligado' : 'Microfone desligado'}></span>
				{voiceStateLabel(s.state, s.detail)}
			</span>
		</div>

		<nav class="views" aria-label="Visualização">
			{#each VIEWS as v}
				<button class:active={s.view === v.id} on:click={() => setView(v.id)}>{v.label}</button>
			{/each}
		</nav>

		<button class="close" on:click={leave} aria-label="Sair do Modo Voz (Esc)" title="Sair (Esc)">
			<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round">
				<path d="M4 4l8 8M12 4l-8 8" />
			</svg>
		</button>
	</header>

	<div class="telemetry">
		<TelemetryStrip telemetry={s.telemetry} stt={s.stt} tts={s.tts} briefing={s.briefing} />
	</div>

	{#if s.view !== 'orb'}
		<section class="panel" aria-label={s.view === 'agents' ? 'Agentes' : 'Aprovações'}>
			{#if s.view === 'agents'}
				<AgentLog logs={s.logs} />
			{:else}
				<ApprovalQueue active={s.view === 'approvals'} />
			{/if}
		</section>
	{/if}

	<footer class="captions">
		{#if s.error}
			<p class="error">{s.error}</p>
		{/if}
		{#if lastUser}
			<p class="user">{lastUser}</p>
		{/if}
		{#if lastReply}
			<p class="reply">{lastReply}</p>
		{/if}
		<p class="hint">{hint}</p>
		<form class="typed" on:submit|preventDefault={sendTyped}>
			<input
				bind:value={typed}
				placeholder="Ou escreva para a Minerva…"
				aria-label="Escrever para a Minerva"
				autocomplete="off"
			/>
		</form>
	</footer>
</div>

<style>
	.voice {
		position: fixed;
		inset: 0;
		z-index: 40;
		overflow: hidden;
		background: radial-gradient(ellipse at 50% 42%, #0b1a33 0%, #080d17 62%);
		color: rgb(226 232 240);
		font-family: 'Inter', system-ui, sans-serif;
	}
	.orb {
		position: absolute;
		inset: 0;
		transition: opacity 0.4s ease, transform 0.4s ease;
	}
	.orb.dim {
		opacity: 0.35;
		transform: translateX(-18%) scale(0.8);
	}
	.top {
		position: absolute;
		top: 0;
		left: 0;
		right: 0;
		display: flex;
		align-items: center;
		justify-content: space-between;
		padding: 1.1rem 1.4rem 0;
	}
	.brand {
		display: flex;
		align-items: center;
		gap: 1rem;
	}
	.title {
		font-weight: 600;
		letter-spacing: 0.32em;
		font-size: 13px;
		color: rgb(186 230 253 / 0.9);
	}
	.state {
		display: inline-flex;
		align-items: center;
		gap: 0.45rem;
		font-size: 12.5px;
		color: rgb(148 163 184);
	}
	.state.listening {
		color: #7dd3fc;
	}
	.state.speaking {
		color: #67e8f9;
	}
	.state.tool_call {
		color: #fbbf24;
	}
	.mic {
		width: 7px;
		height: 7px;
		border-radius: 999px;
		background: rgb(71 85 105);
	}
	.mic.on {
		background: #f43f5e;
		box-shadow: 0 0 8px #f43f5e;
	}
	.views {
		display: flex;
		gap: 0.25rem;
		padding: 0.2rem;
		border-radius: 10px;
		background: rgb(15 23 42 / 0.55);
		border: 1px solid rgb(148 163 184 / 0.12);
	}
	.views button {
		font-size: 12px;
		padding: 0.3rem 0.8rem;
		border-radius: 8px;
		color: rgb(148 163 184);
		transition: background 0.15s, color 0.15s;
	}
	.views button:hover {
		color: rgb(226 232 240);
	}
	.views button.active {
		background: rgb(56 189 248 / 0.16);
		color: #bae6fd;
	}
	.close {
		width: 32px;
		height: 32px;
		display: grid;
		place-items: center;
		border-radius: 10px;
		color: rgb(148 163 184);
		transition: background 0.15s, color 0.15s;
	}
	.close:hover {
		background: rgb(148 163 184 / 0.12);
		color: rgb(226 232 240);
	}
	.close svg {
		width: 15px;
		height: 15px;
	}
	.telemetry {
		position: absolute;
		top: 3.6rem;
		left: 1.4rem;
	}
	.panel {
		position: absolute;
		top: 5.5rem;
		right: 1.4rem;
		bottom: 9.5rem;
		width: min(30rem, 44vw);
		padding: 1rem 1.1rem;
		border-radius: 14px;
		background: rgb(8 13 23 / 0.72);
		border: 1px solid rgb(148 163 184 / 0.12);
		backdrop-filter: blur(6px);
	}
	.captions {
		position: absolute;
		left: 50%;
		bottom: 1.6rem;
		transform: translateX(-50%);
		width: min(46rem, 86vw);
		text-align: center;
	}
	.captions p {
		margin: 0.25rem 0;
	}
	.user {
		font-size: 13.5px;
		color: rgb(148 163 184);
	}
	.reply {
		font-size: 17px;
		line-height: 1.5;
		color: rgb(226 232 240);
		display: -webkit-box;
		-webkit-line-clamp: 3;
		line-clamp: 3;
		-webkit-box-orient: vertical;
		overflow: hidden;
	}
	.error {
		font-size: 13px;
		color: #fca5a5;
	}
	.hint {
		font-size: 11.5px;
		color: rgb(100 116 139);
		min-height: 1.2em;
	}
	.typed input {
		margin-top: 0.6rem;
		width: min(26rem, 80vw);
		padding: 0.45rem 0.85rem;
		border-radius: 10px;
		font-size: 13px;
		color: rgb(226 232 240);
		background: rgb(15 23 42 / 0.6);
		border: 1px solid rgb(148 163 184 / 0.14);
		outline: none;
		text-align: center;
	}
	.typed input:focus {
		border-color: rgb(56 189 248 / 0.45);
	}
</style>

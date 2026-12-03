<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import { goto } from '$app/navigation';

	import JarvisOrb from '$lib/components/chat/MessageInput/JarvisOrb.svelte';
	import AgentLog from '$lib/components/voice/AgentLog.svelte';
	import ApprovalQueue from '$lib/components/voice/ApprovalQueue.svelte';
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
	let showVoices = false;

	const VIEWS: { id: VoiceView; label: string }[] = [
		{ id: 'orb', label: 'Orbe' },
		{ id: 'agents', label: 'Agentes' },
		{ id: 'approvals', label: 'Aprovações' }
	];

	const setView = (view: VoiceView) => {
		voiceSession.update((s) => ({ ...s, view }));
		link.send({ cmd: 'view', view });
	};

	const setVoice = (voiceId: string) => {
		showVoices = false;
		voiceSession.update((s) => ({ ...s, voice: voiceId }));
		link.send({ cmd: 'voice', voice: voiceId });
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
		if (event.key === 'Escape') {
			if (showVoices) showVoices = false;
			else void leave();
		} else if (event.key === ' ') {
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
	$: activeVoiceObj = s.voices.find((v) => v.id === s.voice) ?? s.voices[0] ?? null;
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

	{#if s.view !== 'orb'}
		<section class="panel" aria-label={s.view === 'agents' ? 'Agentes' : 'Aprovações'}>
			{#if s.view === 'agents'}
				<AgentLog logs={s.logs} />
			{:else}
				<ApprovalQueue active={s.view === 'approvals'} />
			{/if}
		</section>
	{/if}

	{#if showVoices}
		<!-- svelte-ignore a11y_click_events_have_key_events a11y_no_static_element_interactions -->
		<div class="voice-backdrop" on:click={() => (showVoices = false)}></div>
	{/if}

	<footer class="dock">
		{#if s.error}
			<div class="error-banner" role="alert">{s.error}</div>
		{/if}

		{#if lastUser || lastReply}
			<div class="transcript-card">
				{#if lastUser}
					<div class="msg msg-user">
						<span class="speaker">Você</span>
						<p class="msg-text">{lastUser}</p>
					</div>
				{/if}
				{#if lastReply}
					<div class="msg msg-assistant">
						<span class="speaker accent">Minerva</span>
						<p class="msg-text">{lastReply}</p>
					</div>
				{/if}
			</div>
		{/if}

		<div class="controls-row">
			<button
				type="button"
				class="mic-btn"
				class:active={s.mic}
				on:click={toggle}
				aria-label={s.mic ? 'Pausar escuta' : 'Ativar escuta'}
				title={s.mic ? 'Pausar microfone' : 'Ativar microfone'}
			>
				<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
					<rect x="5.75" y="2" width="4.5" height="7.5" rx="2.25" />
					<path d="M3.5 7.75a4.5 4.5 0 0 0 9 0M8 12.25V14M6 14h4" />
				</svg>
			</button>

			<form class="typed" on:submit|preventDefault={sendTyped}>
				<input
					bind:value={typed}
					placeholder="Escrever para a Minerva…"
					aria-label="Escrever para a Minerva"
					autocomplete="off"
				/>
				{#if typed.trim()}
					<button class="send-btn" type="submit" aria-label="Enviar mensagem">
						<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
							<path d="M3 8h10M9 4l4 4-4 4" />
						</svg>
					</button>
				{/if}
			</form>

			{#if s.voices.length > 0}
				<div class="voice-menu-anchor">
					{#if showVoices}
						<div class="voice-menu" role="listbox" aria-label="Escolher voz da Minerva">
							<div class="voice-menu-header">Voz da Minerva</div>
							<div class="voice-menu-list">
								{#each s.voices as v}
									<button
										type="button"
										role="option"
										aria-selected={v.id === s.voice}
										class="voice-option"
										class:selected={v.id === s.voice}
										on:click={() => setVoice(v.id)}
									>
										<div class="voice-option-top">
											<span class="voice-option-name">{v.label}</span>
											{#if v.id === s.voice}
												<svg class="voice-check" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
													<path d="M3.5 8.5 6.5 11.5 12.5 4.5" />
												</svg>
											{/if}
										</div>
										<span class="voice-option-desc">{v.detail}</span>
									</button>
								{/each}
							</div>
						</div>
					{/if}

					<button
						type="button"
						class="voice-trigger"
						class:open={showVoices}
						on:click={() => (showVoices = !showVoices)}
						aria-expanded={showVoices}
						aria-label="Selecionar voz da Minerva"
						title="Trocar voz da Minerva"
					>
						<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
							<path d="M8 2.5v11M5 5v6M11 5v6M2.5 7v2M13.5 7v2" />
						</svg>
						<span>{activeVoiceObj?.label ?? 'Voz'}</span>
					</button>
				</div>
			{/if}
		</div>
	</footer>
</div>

<style>
	.voice {
		position: fixed;
		inset: 0;
		z-index: 40;
		overflow: hidden;
		background: radial-gradient(ellipse at 50% 42%, #0b1a33 0%, #080d17 64%);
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
		padding: 1.15rem 1.5rem 0;
		z-index: 10;
	}
	.brand {
		display: flex;
		align-items: center;
		gap: 0.85rem;
	}
	.title {
		font-weight: 600;
		letter-spacing: 0.34em;
		font-size: 13px;
		color: rgb(224 242 254 / 0.92);
	}
	.state {
		display: inline-flex;
		align-items: center;
		gap: 0.45rem;
		padding: 0.24rem 0.65rem;
		border-radius: 999px;
		font-size: 12px;
		color: rgb(148 163 184);
		background: rgb(15 23 42 / 0.52);
		border: 1px solid rgb(148 163 184 / 0.12);
	}
	.state.listening {
		color: #7dd3fc;
		border-color: rgb(56 189 248 / 0.25);
	}
	.state.speaking {
		color: #67e8f9;
		border-color: rgb(34 211 238 / 0.28);
	}
	.state.tool_call {
		color: #fbbf24;
		border-color: rgb(251 191 36 / 0.28);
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
		padding: 0.22rem;
		border-radius: 11px;
		background: rgb(15 23 42 / 0.6);
		border: 1px solid rgb(148 163 184 / 0.14);
		backdrop-filter: blur(8px);
	}
	.views button {
		font-size: 12px;
		padding: 0.32rem 0.85rem;
		border-radius: 8px;
		color: rgb(148 163 184);
		transition: background 0.15s, color 0.15s;
	}
	.views button:hover {
		color: rgb(226 232 240);
	}
	.views button.active {
		background: rgb(56 189 248 / 0.18);
		color: #e0f2fe;
	}
	.close {
		width: 34px;
		height: 34px;
		display: grid;
		place-items: center;
		border-radius: 10px;
		color: rgb(148 163 184);
		background: rgb(15 23 42 / 0.45);
		border: 1px solid rgb(148 163 184 / 0.12);
		transition: background 0.15s, color 0.15s, border-color 0.15s;
	}
	.close:hover {
		background: rgb(148 163 184 / 0.14);
		border-color: rgb(148 163 184 / 0.25);
		color: rgb(241 245 249);
	}
	.close svg {
		width: 15px;
		height: 15px;
	}
	.panel {
		position: absolute;
		top: 5.5rem;
		right: 1.5rem;
		bottom: 9.5rem;
		width: min(30rem, 44vw);
		padding: 1rem 1.1rem;
		border-radius: 16px;
		background: rgb(8 13 23 / 0.76);
		border: 1px solid rgb(148 163 184 / 0.14);
		backdrop-filter: blur(10px);
	}
	.voice-backdrop {
		position: fixed;
		inset: 0;
		z-index: 15;
	}
	.dock {
		position: absolute;
		left: 50%;
		bottom: 1.45rem;
		transform: translateX(-50%);
		width: min(41rem, 92vw);
		display: flex;
		flex-direction: column;
		align-items: center;
		gap: 0.75rem;
		z-index: 20;
		pointer-events: none;
	}
	.dock > * {
		pointer-events: auto;
	}
	.transcript-card {
		width: 100%;
		max-height: 12rem;
		overflow-y: auto;
		padding: 0.95rem 1.15rem;
		border-radius: 18px;
		background: linear-gradient(180deg, rgb(12 20 36 / 0.78) 0%, rgb(8 13 23 / 0.84) 100%);
		border: 1px solid rgb(148 163 184 / 0.15);
		backdrop-filter: blur(16px);
		box-shadow: 0 16px 40px rgb(0 0 0 / 0.42), inset 0 1px 0 rgb(255 255 255 / 0.04);
		display: flex;
		flex-direction: column;
		gap: 0.7rem;
		scrollbar-width: thin;
		scrollbar-color: rgb(148 163 184 / 0.25) transparent;
	}
	.msg {
		display: flex;
		flex-direction: column;
		gap: 0.22rem;
		text-align: left;
	}
	.msg-user {
		padding-bottom: 0.6rem;
		border-bottom: 1px solid rgb(148 163 184 / 0.1);
	}
	.msg-assistant {
		padding-left: 0.7rem;
		border-left: 2px solid rgb(56 189 248 / 0.45);
	}
	.speaker {
		font-size: 10.5px;
		font-weight: 600;
		letter-spacing: 0.09em;
		text-transform: uppercase;
		color: rgb(148 163 184 / 0.8);
	}
	.speaker.accent {
		color: #7dd3fc;
	}
	.msg-text {
		margin: 0;
		font-size: 14.5px;
		line-height: 1.55;
		color: rgb(241 245 249);
		word-break: break-word;
	}
	.msg-user .msg-text {
		font-size: 13.5px;
		color: rgb(203 213 225 / 0.88);
	}
	.error-banner {
		padding: 0.45rem 0.9rem;
		border-radius: 10px;
		font-size: 12.5px;
		color: #fecaca;
		background: rgb(127 29 29 / 0.5);
		border: 1px solid rgb(248 113 113 / 0.3);
		backdrop-filter: blur(8px);
	}
	.controls-row {
		width: 100%;
		display: flex;
		align-items: center;
		gap: 0.55rem;
	}
	.mic-btn {
		width: 40px;
		height: 40px;
		flex-shrink: 0;
		display: grid;
		place-items: center;
		border-radius: 13px;
		color: rgb(148 163 184);
		background: rgb(15 23 42 / 0.76);
		border: 1px solid rgb(148 163 184 / 0.16);
		backdrop-filter: blur(12px);
		transition: border-color 0.15s, background 0.15s, color 0.15s, box-shadow 0.15s;
	}
	.mic-btn:hover {
		color: rgb(226 232 240);
		border-color: rgb(148 163 184 / 0.3);
	}
	.mic-btn.active {
		color: #fda4af;
		background: rgb(159 18 57 / 0.25);
		border-color: rgb(244 63 94 / 0.45);
		box-shadow: 0 0 16px rgb(244 63 94 / 0.22);
	}
	.mic-btn svg {
		width: 16px;
		height: 16px;
	}
	.typed {
		position: relative;
		flex: 1;
		min-width: 0;
		display: flex;
		align-items: center;
	}
	.typed input {
		width: 100%;
		height: 40px;
		padding: 0 2.6rem 0 1rem;
		border-radius: 13px;
		font-size: 13.5px;
		color: rgb(241 245 249);
		background: rgb(15 23 42 / 0.76);
		border: 1px solid rgb(148 163 184 / 0.16);
		backdrop-filter: blur(12px);
		outline: none;
		transition: border-color 0.15s, background 0.15s;
	}
	.typed input::placeholder {
		color: rgb(148 163 184 / 0.65);
	}
	.typed input:focus {
		border-color: rgb(56 189 248 / 0.5);
		background: rgb(15 23 42 / 0.9);
	}
	.send-btn {
		position: absolute;
		right: 0.4rem;
		width: 28px;
		height: 28px;
		display: grid;
		place-items: center;
		border-radius: 9px;
		color: #e0f2fe;
		background: rgb(56 189 248 / 0.22);
		transition: background 0.15s;
	}
	.send-btn:hover {
		background: rgb(56 189 248 / 0.35);
	}
	.send-btn svg {
		width: 14px;
		height: 14px;
	}
	.voice-menu-anchor {
		position: relative;
		flex-shrink: 0;
	}
	.voice-trigger {
		height: 40px;
		display: inline-flex;
		align-items: center;
		gap: 0.45rem;
		padding: 0 0.85rem;
		border-radius: 13px;
		font-size: 12.5px;
		font-weight: 500;
		color: rgb(226 232 240);
		background: rgb(15 23 42 / 0.76);
		border: 1px solid rgb(148 163 184 / 0.16);
		backdrop-filter: blur(12px);
		transition: border-color 0.15s, background 0.15s;
	}
	.voice-trigger:hover,
	.voice-trigger.open {
		border-color: rgb(56 189 248 / 0.45);
		background: rgb(15 23 42 / 0.92);
	}
	.voice-trigger svg {
		width: 14px;
		height: 14px;
		color: #7dd3fc;
	}
	.voice-menu {
		position: absolute;
		right: 0;
		bottom: calc(100% + 0.6rem);
		width: 18.5rem;
		border-radius: 16px;
		background: rgb(9 15 28 / 0.94);
		border: 1px solid rgb(148 163 184 / 0.18);
		backdrop-filter: blur(18px);
		box-shadow: 0 20px 44px rgb(0 0 0 / 0.55);
		overflow: hidden;
	}
	.voice-menu-header {
		padding: 0.7rem 0.95rem 0.55rem;
		font-size: 11px;
		font-weight: 600;
		letter-spacing: 0.08em;
		text-transform: uppercase;
		color: rgb(148 163 184 / 0.85);
		border-bottom: 1px solid rgb(148 163 184 / 0.1);
	}
	.voice-menu-list {
		max-height: 17.5rem;
		overflow-y: auto;
		padding: 0.35rem;
		display: flex;
		flex-direction: column;
		gap: 0.15rem;
		scrollbar-width: thin;
		scrollbar-color: rgb(148 163 184 / 0.25) transparent;
	}
	.voice-option {
		width: 100%;
		text-align: left;
		padding: 0.55rem 0.7rem;
		border-radius: 10px;
		display: flex;
		flex-direction: column;
		gap: 0.15rem;
		transition: background 0.12s;
	}
	.voice-option:hover {
		background: rgb(148 163 184 / 0.1);
	}
	.voice-option.selected {
		background: rgb(56 189 248 / 0.14);
	}
	.voice-option-top {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 0.5rem;
	}
	.voice-option-name {
		font-size: 13px;
		font-weight: 500;
		color: rgb(241 245 249);
	}
	.voice-option.selected .voice-option-name {
		color: #bae6fd;
	}
	.voice-check {
		width: 14px;
		height: 14px;
		color: #38bdf8;
		flex-shrink: 0;
	}
	.voice-option-desc {
		font-size: 11.5px;
		line-height: 1.35;
		color: rgb(148 163 184 / 0.85);
	}
</style>

<script lang="ts">
	import { onDestroy, onMount, tick } from 'svelte';
	import { goto } from '$app/navigation';

	import JarvisOrb from '$lib/components/chat/MessageInput/JarvisOrb.svelte';
	import AgentLog from '$lib/components/voice/AgentLog.svelte';
	import { RemoteVoiceAudio } from '$lib/utils/remoteVoiceAudio';
	import {
		VoiceLink,
		pushOrbLevel,
		voiceOrb,
		voiceOrbBins,
		voiceSession,
		voiceStateLabel,
		type VoiceView
	} from '$lib/stores/voice';

	const link = new VoiceLink();
	const ORB_FPS = { idle: 12, listening: 30, thinking: 30, tool_call: 30, speaking: 45 };

	const VIEWS: { id: VoiceView; label: string }[] = [
		{ id: 'orb', label: 'Orbe' },
		{ id: 'sessions', label: 'Conversas' },
		{ id: 'memory', label: 'Memória' },
		{ id: 'settings', label: 'Config & Remoto' }
	];

	const VOICES = ['Kore', 'Aoede', 'Puck', 'Charon', 'Fenrir'];
	const SCOPES = ['geral', 'projetos', 'sistema', 'identidade', 'trabalho', 'pessoal'];

	let typed = '';
	let feedEl: HTMLElement | null = null;
	let isMobileMode = false;
	let remoteToken = '';
	let remoteAudio: RemoteVoiceAudio | null = null;
	let remoteActive = false;

	// Sessões sincronizadas (webui.db)
	let sessions: Array<{ id: string; title: string; updated_at: number; msg_count: number; is_voice: boolean }> = [];
	let sessionFilter: 'all' | 'voice' | 'chat' = 'all';
	let sessionQuery = '';
	let loadingSessions = false;

	function groupSessionsByDate(list: typeof sessions) {
		const now = new Date();
		const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime() / 1000;
		const startOfYesterday = startOfToday - 86400;
		const startOf7d = startOfToday - 6 * 86400;
		const startOfMonth = new Date(now.getFullYear(), now.getMonth(), 1).getTime() / 1000;
		const buckets: Record<string, typeof sessions> = {
			Hoje: [],
			Ontem: [],
			'Últimos 7 dias': [],
			'Este mês': [],
			Anteriores: []
		};
		for (const item of list) {
			const ts = item.updated_at || 0;
			if (ts >= startOfToday) buckets.Hoje.push(item);
			else if (ts >= startOfYesterday) buckets.Ontem.push(item);
			else if (ts >= startOf7d) buckets['Últimos 7 dias'].push(item);
			else if (ts >= startOfMonth) buckets['Este mês'].push(item);
			else buckets.Anteriores.push(item);
		}
		return Object.entries(buckets).filter(([, items]) => items.length > 0);
	}

	$: visibleSessions = sessions.filter((x) => {
		if (!sessionQuery.trim()) return true;
		return (x.title || '').toLowerCase().includes(sessionQuery.trim().toLowerCase());
	});
	$: groupedSessions = groupSessionsByDate(visibleSessions);

	// Memória persistente
	let memFacts: Array<{ id: number; scope: string; category: string; content: string }> = [];
	let memEpisodes: Array<{ id: number; title: string; summary: string; updated_at: number }> = [];
	let memStats: any = {};
	let newFactText = '';
	let newFactScope = 'geral';
	let memBusy = false;

	// Pareamento Mobile (Minerva Remote)
	let devices: Array<{ id: string; name: string; created_at: number }> = [];
	let newDeviceName = 'Motorola Edge 60 Pro';
	let pairedUrl = '';
	let pairCopied = false;

	function authHeaders(): Record<string, string> {
		const h: Record<string, string> = { 'Content-Type': 'application/json' };
		const jwt = localStorage.getItem('token') ?? '';
		if (jwt) h['Authorization'] = `Bearer ${jwt}`;
		const devTok = remoteToken || localStorage.getItem('minerva.remote_token') || '';
		if (devTok) h['X-Minerva-Device-Token'] = devTok;
		return h;
	}

	async function api(path: string, init?: RequestInit) {
		const res = await fetch(path, { ...init, headers: { ...authHeaders(), ...(init?.headers ?? {}) } });
		if (!res.ok) throw new Error(`HTTP ${res.status}`);
		return res.json();
	}

	async function loadSessions(kind: 'all' | 'voice' | 'chat' = sessionFilter) {
		sessionFilter = kind;
		loadingSessions = true;
		try {
			const data = await api(`/api/v1/voice/sessions?limit=60&kind=${kind}`);
			sessions = data.sessions ?? [];
		} catch {
			sessions = [];
		} finally {
			loadingSessions = false;
		}
	}

	async function loadMemory() {
		try {
			const data = await api('/api/v1/voice/memory');
			memFacts = data.facts ?? [];
			memEpisodes = data.episodes ?? [];
			memStats = data.stats ?? {};
		} catch {
			/* silêncio */
		}
	}

	async function addFact() {
		const content = newFactText.trim();
		if (!content) return;
		memBusy = true;
		try {
			await api('/api/v1/voice/memory', {
				method: 'POST',
				body: JSON.stringify({ content, scope: newFactScope, category: 'preferencia' })
			});
			newFactText = '';
			await loadMemory();
		} finally {
			memBusy = false;
		}
	}

	async function deleteFact(id: number) {
		await api(`/api/v1/voice/memory/${id}`, { method: 'DELETE' });
		await loadMemory();
	}

	async function reindexVault() {
		memBusy = true;
		try {
			await api('/api/v1/voice/memory/reindex', { method: 'POST' });
			await loadMemory();
		} finally {
			memBusy = false;
		}
	}

	async function loadDevices() {
		if (!localStorage.getItem('token')) return;
		try {
			const data = await api('/api/v1/voice/remote/devices');
			devices = data.devices ?? [];
		} catch {
			devices = [];
		}
	}

	async function pairDevice() {
		try {
			const data = await api('/api/v1/voice/remote/pair', {
				method: 'POST',
				body: JSON.stringify({ name: newDeviceName.trim() || 'Celular Android' })
			});
			pairedUrl = data.pair_url || `${location.origin}${data.pair_path}`;
			pairCopied = false;
			await loadDevices();
		} catch {
			voiceSession.update((s) => ({ ...s, error: 'Não foi possível gerar o token de pareamento.' }));
		}
	}

	async function revokeDevice(id: string) {
		await api(`/api/v1/voice/remote/devices/${id}`, { method: 'DELETE' });
		await loadDevices();
	}

	async function copyPairUrl() {
		if (!pairedUrl) return;
		await navigator.clipboard?.writeText(pairedUrl);
		pairCopied = true;
		setTimeout(() => (pairCopied = false), 2000);
	}

	const setView = async (view: VoiceView) => {
		voiceSession.update((s) => ({ ...s, view }));
		if (view === 'sessions') await loadSessions();
		if (view === 'memory') await loadMemory();
		if (view === 'settings') await loadDevices();
	};

	async function enableRemoteAudio() {
		if (remoteActive) return;
		try {
			remoteAudio = new RemoteVoiceAudio(
				(buf) => link.sendBinary(buf),
				(lvl) => {
					if (getState() === 'listening') pushOrbLevel(lvl);
				}
			);
			link.onRemoteAudio = (buf) => remoteAudio?.enqueuePcm24(buf);
			link.onFlushPlayback = () => remoteAudio?.flushPlayback();
			await remoteAudio.start();
			link.send({ cmd: 'remote_start' });
			remoteActive = true;
		} catch (err: any) {
			await disableRemoteAudio();
			voiceSession.update((s) => ({
				...s,
				error: 'Permissão de microfone negada ou HTTPS necessário (use Tailscale Serve).'
			}));
		}
	}

	async function disableRemoteAudio() {
		if (remoteActive) {
			link.send({ cmd: 'remote_stop' });
		}
		remoteActive = false;
		if (remoteAudio) {
			await remoteAudio.stop();
			remoteAudio = null;
		}
		link.onRemoteAudio = undefined;
	}

	function getState() {
		return $voiceSession.state;
	}

	const toggleAudioMode = async () => {
		if (remoteActive) {
			await disableRemoteAudio();
		} else {
			await enableRemoteAudio();
		}
	};

	const toggle = async () => {
		if (isMobileMode && !remoteActive) {
			await enableRemoteAudio();
			return;
		}
		link.send({ cmd: 'toggle' });
	};

	const newChat = () => {
		link.send({ cmd: 'new_chat' });
		voiceSession.update((s) => ({ ...s, view: 'orb' }));
	};

	const openSession = (sess: { id: string; title: string }) => {
		link.send({ cmd: 'set_chat', chat_id: sess.id, title: sess.title });
		voiceSession.update((s) => ({ ...s, view: 'orb' }));
	};

	const openInChat = async () => {
		const cid = $voiceSession.activeChatId;
		await leave(cid ? `/c/${cid}` : '/');
	};

	const updateConfig = (patch: Record<string, unknown>) => {
		link.send({ cmd: 'set_config', ...patch });
	};

	const leave = async (dest?: string) => {
		await disableRemoteAudio();
		link.close();
		await goto(dest || sessionStorage.getItem('minerva.lastPath') || '/');
	};

	const sendTyped = () => {
		const text = typed.trim();
		if (!text) return;
		link.send({ cmd: 'text', text });
		typed = '';
	};

	const onKeydown = (event: KeyboardEvent) => {
		const target = event.target as HTMLElement | null;
		if (target && ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName)) {
			if (event.key === 'Escape') target.blur();
			return;
		}
		if (event.key === 'Escape') void leave();
		else if (event.key === ' ') {
			event.preventDefault();
			void toggle();
		}
	};

	const fmtDate = (ts: number) => {
		if (!ts) return '';
		const d = new Date(ts * 1000);
		return d.toLocaleString('pt-BR', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
	};

	$: s = $voiceSession;
	$: if (feedEl && (s.transcript.length || s.partial)) {
		tick().then(() => {
			if (feedEl) feedEl.scrollTop = feedEl.scrollHeight;
		});
	}

	onMount(() => {
		const params = new URLSearchParams(location.search);
		const urlTok = params.get('remote_token');
		if (urlTok) {
			remoteToken = urlTok;
			localStorage.setItem('minerva.remote_token', urlTok);
			params.delete('remote_token');
			const cleanQs = params.toString();
			history.replaceState({}, '', `${location.pathname}${cleanQs ? '?' + cleanQs : ''}`);
		} else {
			remoteToken = localStorage.getItem('minerva.remote_token') || '';
		}
		isMobileMode = params.get('mobile') === '1' || /Android|iPhone|iPad/i.test(navigator.userAgent);
		const targetChatId = params.get('chat_id');

		// Registra Service Worker para instalação PWA no Android
		if ('serviceWorker' in navigator) {
			navigator.serviceWorker.register('/minerva-sw.js').catch(() => {});
		}

		link.open({ remoteMode: false, deviceToken: remoteToken });
		if (targetChatId) {
			setTimeout(() => link.send({ cmd: 'set_chat', chat_id: targetChatId }), 500);
		}
		window.addEventListener('minerva-voice-toggle', toggle);
		document.body.classList.add('minerva-voice-active');
	});

	onDestroy(() => {
		void disableRemoteAudio();
		link.close();
		if (typeof window !== 'undefined') {
			window.removeEventListener('minerva-voice-toggle', toggle);
			document.body.classList.remove('minerva-voice-active');
		}
	});
</script>

<svelte:head>
	<title>Minerva Voz</title>
	<meta name="theme-color" content="#080d17" />
	<meta name="mobile-web-app-capable" content="yes" />
	<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
</svelte:head>

<svelte:window on:keydown={onKeydown} />

<div class="voice" class:mobile={isMobileMode} role="application" aria-label="Minerva Voz">
	<div class="orb" class:dim={s.view !== 'orb'}>
		<JarvisOrb voice={voiceOrb} bins={voiceOrbBins} particles={isMobileMode ? 900 : 1800} maxFps={ORB_FPS} />
	</div>

	<header class="top">
		<div class="brand">
			<span class="title">MINERVA</span>
			<span class="state {s.state}">
				<span class="mic" class:on={s.mic || remoteActive}></span>
				<span class="state-txt">{voiceStateLabel(s.state, s.detail)}</span>
			</span>
		</div>

		<nav class="views" aria-label="Seções">
			{#each VIEWS as v}
				<button class:active={s.view === v.id} on:click={() => setView(v.id)}>{v.label}</button>
			{/each}
		</nav>

		<div class="top-actions">
			<button class="pill-btn" class:active={remoteActive} on:click={toggleAudioMode} title="Alternar áudio PC/Celular">
				{remoteActive ? 'Celular' : 'PC'}
			</button>
			<button class="close" on:click={() => leave()} aria-label="Sair" title="Sair (Esc)">
				<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round">
					<path d="M4 4l8 8M12 4l-8 8" />
				</svg>
			</button>
		</div>
	</header>

	{#if s.view === 'sessions'}
		<section class="panel" aria-label="Conversas">
			<div class="panel-head">
				<h3>Conversas</h3>
				<button class="small-btn" on:click={newChat}>+ Nova</button>
			</div>
			<div class="seg-filter" role="tablist" aria-label="Filtrar conversas">
				<button type="button" class:active={sessionFilter === 'all'} on:click={() => loadSessions('all')}>Todas</button>
				<button type="button" class:active={sessionFilter === 'voice'} on:click={() => loadSessions('voice')}>Voz</button>
				<button type="button" class:active={sessionFilter === 'chat'} on:click={() => loadSessions('chat')}>Chat</button>
			</div>
			<input class="search-field" type="search" bind:value={sessionQuery} placeholder="Buscar conversas…" />
			{#if loadingSessions}
				<p class="muted">Carregando…</p>
			{:else if groupedSessions.length === 0}
				<p class="muted">Nenhuma conversa encontrada.</p>
			{:else}
				<div class="chat-groups">
					{#each groupedSessions as [label, items]}
						<div class="chat-group">
							<div class="group-label">{label}</div>
							{#each items as sess}
								<div class="chat-row">
									<button class="chat-row-btn" on:click={() => openSession(sess)}>
										{#if sess.is_voice && sessionFilter !== 'voice'}
											<svg class="voice-ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-label="Minerva Voz">
												<rect x="5.75" y="2" width="4.5" height="7.5" rx="2.25" />
												<path d="M3.5 7.75a4.5 4.5 0 0 0 9 0M8 12.25V14" />
											</svg>
										{/if}
										<span class="chat-row-title">{sess.title}</span>
									</button>
									<button class="row-action" on:click={() => leave(`/c/${sess.id}`)}>Chat</button>
								</div>
							{/each}
						</div>
					{/each}
				</div>
			{/if}
		</section>
	{:else if s.view === 'memory'}
		<section class="panel" aria-label="Memória persistente">
			<div class="panel-head">
				<h3>Memória persistente</h3>
				<button class="small-btn" disabled={memBusy} on:click={reindexVault}>
					{memBusy ? 'Indexando…' : 'Reindexar Obsidian'}
				</button>
			</div>
			<p class="muted stats">
				{memStats.facts ?? 0} fatos · {memStats.episodes ?? 0} episódios · {memStats.vault_notes ?? 0} notas Obsidian ({memStats.size_kb ?? 0} KB)
			</p>
			<form class="mem-form" on:submit|preventDefault={addFact}>
				<input bind:value={newFactText} placeholder="Salvar preferência ou decisão…" />
				<select bind:value={newFactScope}>
					{#each SCOPES as sc}
						<option value={sc}>{sc}</option>
					{/each}
				</select>
				<button class="small-btn" type="submit" disabled={memBusy || !newFactText.trim()}>Salvar</button>
			</form>
			<div class="list">
				{#each memFacts as f}
					<div class="list-item">
						<div class="item-main static">
							<span class="item-title"><span class="tag">{f.scope}</span>{f.content}</span>
						</div>
						<button class="small-btn ghost danger" on:click={() => deleteFact(f.id)}>Apagar</button>
					</div>
				{/each}
				{#if memEpisodes.length}
					<div class="subhead">Episódios recentes</div>
					{#each memEpisodes as ep}
						<div class="list-item">
							<div class="item-main static">
								<span class="item-title">{ep.title}</span>
								<span class="item-meta">{fmtDate(ep.updated_at)} — {ep.summary}</span>
							</div>
						</div>
					{/each}
				{/if}
			</div>
		</section>
	{:else if s.view === 'settings'}
		<section class="panel" aria-label="Configurações e Minerva Remote">
			<div class="panel-head">
				<h3>Configurações &amp; Minerva Remote</h3>
			</div>
			<div class="cfg-grid">
				<label class="cfg-row">
					<span>Voz (Gemini Live)</span>
					<select value={s.voice} on:change={(e) => updateConfig({ voice: e.currentTarget.value })}>
						{#each VOICES as v}
							<option value={v}>{v}</option>
						{/each}
					</select>
				</label>
				<label class="cfg-row">
					<span>Interromper falando (Barge-in)</span>
					<input type="checkbox" checked={s.bargeIn} on:change={(e) => updateConfig({ barge_in: e.currentTarget.checked })} />
				</label>
				<label class="cfg-row">
					<span>Ativar apenas com "Minerva" isolado</span>
					<input type="checkbox" checked={s.wakeIsolatedOnly} on:change={(e) => updateConfig({ wake_isolated_only: e.currentTarget.checked })} />
				</label>
			</div>

			<div class="subhead">Parear celular (PWA · zero créditos extras)</div>
			<form class="mem-form" on:submit|preventDefault={pairDevice}>
				<input bind:value={newDeviceName} placeholder="Nome do dispositivo" />
				<button class="small-btn" type="submit">Gerar link</button>
			</form>
			{#if pairedUrl}
				<div class="pair-box">
					<code>{pairedUrl}</code>
					<button class="small-btn" on:click={copyPairUrl}>{pairCopied ? 'Copiado!' : 'Copiar'}</button>
				</div>
				<p class="muted tiny">
					No celular (via HTTPS Tailscale), abra este link uma vez e toque em "Adicionar à tela inicial".
					Script de setup no PC: <code>scripts/minerva_remote_setup.sh</code>.
				</p>
			{/if}
			{#if devices.length}
				<div class="list compact">
					{#each devices as dev}
						<div class="list-item">
							<div class="item-main static">
								<span class="item-title">{dev.name}</span>
								<span class="item-meta">Pareado em {fmtDate(dev.created_at)}</span>
							</div>
							<button class="small-btn ghost danger" on:click={() => revokeDevice(dev.id)}>Revogar</button>
						</div>
					{/each}
				</div>
			{/if}

			<div class="subhead">Log dos agentes</div>
			<div class="agent-box">
				<AgentLog logs={s.logs} />
			</div>
		</section>
	{/if}

	<footer class="dock">
		{#if s.error}
			<div class="error-banner" role="alert">{s.error}</div>
		{/if}

		{#if s.toolSteps.length}
			<div class="steps-row">
				{#each s.toolSteps as step}
					<span class="step-pill">{step}</span>
				{/each}
			</div>
		{/if}

		{#if s.view === 'orb' && (s.transcript.length || s.partial)}
			<div class="transcript-card" bind:this={feedEl}>
				{#each s.transcript as line}
					<div class="msg" class:msg-user={line.role === 'user'} class:msg-assistant={line.role === 'assistant'}>
						<span class="speaker" class:accent={line.role === 'assistant'}>{line.role === 'user' ? 'Você' : 'Minerva'}</span>
						<p class="msg-text">{line.text}</p>
					</div>
				{/each}
				{#if s.partial}
					<div class="msg msg-assistant">
						<span class="speaker accent">Minerva</span>
						<p class="msg-text">{s.partial}</p>
					</div>
				{/if}
			</div>
		{/if}

		<div class="controls-row">
			<button
				type="button"
				class="mic-btn"
				class:active={s.mic || remoteActive}
				on:click={toggle}
				aria-label={remoteActive ? 'Microfone do celular ativo' : s.mic ? 'Pausar escuta' : 'Ativar escuta'}
			>
				<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
					<rect x="5.75" y="2" width="4.5" height="7.5" rx="2.25" />
					<path d="M3.5 7.75a4.5 4.5 0 0 0 9 0M8 12.25V14M6 14h4" />
				</svg>
			</button>

			<form class="typed" on:submit|preventDefault={sendTyped}>
				<input bind:value={typed} placeholder="Escrever para a Minerva…" autocomplete="off" />
				{#if typed.trim()}
					<button class="send-btn" type="submit" aria-label="Enviar">
						<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
							<path d="M3 8h10M9 4l4 4-4 4" />
						</svg>
					</button>
				{/if}
			</form>

			<button type="button" class="icon-pill" on:click={newChat} title="Nova conversa">Nova</button>
			{#if s.activeChatId}
				<button type="button" class="icon-pill" on:click={openInChat} title="Continuar no Minerva Chat">Chat</button>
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
		padding-top: env(safe-area-inset-top);
		padding-bottom: env(safe-area-inset-bottom);
	}
	.orb {
		position: absolute;
		inset: 0;
		transition: opacity 0.35s ease, transform 0.35s ease;
	}
	.orb.dim {
		opacity: 0.22;
		transform: scale(0.88);
	}
	.top {
		position: absolute;
		top: env(safe-area-inset-top);
		left: 0;
		right: 0;
		display: flex;
		align-items: center;
		justify-content: space-between;
		flex-wrap: wrap;
		gap: 0.5rem;
		padding: 0.9rem 1.2rem 0;
		z-index: 15;
	}
	.brand, .top-actions {
		display: flex;
		align-items: center;
		gap: 0.55rem;
	}
	.title {
		font-weight: 600;
		letter-spacing: 0.28em;
		font-size: 12px;
		color: rgb(224 242 254 / 0.92);
	}
	.state {
		display: inline-flex;
		align-items: center;
		gap: 0.4rem;
		padding: 0.22rem 0.6rem;
		border-radius: 999px;
		font-size: 11.5px;
		color: rgb(148 163 184);
		background: rgb(15 23 42 / 0.6);
		border: 1px solid rgb(148 163 184 / 0.14);
	}
	.state.listening { color: #7dd3fc; border-color: rgb(56 189 248 / 0.3); }
	.state.speaking { color: #67e8f9; border-color: rgb(34 211 238 / 0.32); }
	.state.tool_call { color: #fbbf24; border-color: rgb(251 191 36 / 0.32); }
	.mic { width: 7px; height: 7px; border-radius: 999px; background: rgb(71 85 105); }
	.mic.on { background: #22d3ee; box-shadow: 0 0 8px #22d3ee; }
	.views {
		display: flex;
		gap: 0.2rem;
		padding: 0.2rem;
		border-radius: 11px;
		background: rgb(15 23 42 / 0.66);
		border: 1px solid rgb(148 163 184 / 0.16);
		backdrop-filter: blur(10px);
	}
	.views button {
		font-size: 12px;
		padding: 0.32rem 0.7rem;
		border-radius: 8px;
		color: rgb(148 163 184);
		min-height: 32px;
	}
	.views button.active { background: rgb(56 189 248 / 0.2); color: #e0f2fe; }
	.pill-btn, .icon-pill, .small-btn {
		font-size: 12px;
		padding: 0.35rem 0.7rem;
		border-radius: 9px;
		background: rgb(15 23 42 / 0.65);
		border: 1px solid rgb(148 163 184 / 0.18);
		color: rgb(226 232 240);
		cursor: pointer;
	}
	.pill-btn.active { background: rgb(14 165 233 / 0.28); border-color: #38bdf8; color: #e0f2fe; }
	.small-btn.ghost { background: transparent; }
	.small-btn.danger { color: #fca5a5; border-color: rgb(248 113 113 / 0.25); }
	.close {
		width: 34px;
		height: 34px;
		display: grid;
		place-items: center;
		border-radius: 10px;
		color: rgb(148 163 184);
		background: rgb(15 23 42 / 0.5);
		border: 1px solid rgb(148 163 184 / 0.14);
	}
	.close svg { width: 15px; height: 15px; }
	.panel {
		position: absolute;
		top: 4.5rem;
		left: 50%;
		transform: translateX(-50%);
		bottom: 6.2rem;
		width: min(46rem, 94vw);
		padding: 1rem 1.1rem;
		border-radius: 16px;
		background: rgb(8 13 23 / 0.86);
		border: 1px solid rgb(148 163 184 / 0.16);
		backdrop-filter: blur(14px);
		display: flex;
		flex-direction: column;
		gap: 0.7rem;
		overflow-y: auto;
		z-index: 14;
	}
	.panel-head { display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; }
	.panel-head h3 { font-size: 14px; font-weight: 600; margin: 0; }
	.subhead { font-size: 11px; letter-spacing: 0.08em; text-transform: uppercase; color: rgb(148 163 184); margin-top: 0.35rem; }
	.muted { font-size: 12px; color: rgb(148 163 184); margin: 0; }
	.tiny { font-size: 11px; }
	.list { display: flex; flex-direction: column; gap: 0.45rem; overflow-y: auto; }
	.seg-filter {
		display: grid;
		grid-template-columns: repeat(3, 1fr);
		gap: 2px;
		padding: 3px;
		border-radius: 10px;
		background: rgb(15 23 42 / 0.72);
		border: 1px solid rgb(148 163 184 / 0.14);
	}
	.seg-filter button {
		min-height: 30px;
		border: none;
		border-radius: 7px;
		background: transparent;
		color: rgb(148 163 184);
		font-size: 12px;
		font-weight: 500;
		cursor: pointer;
	}
	.seg-filter button.active { background: rgb(56 189 248 / 0.18); color: #e0f2fe; }
	.search-field {
		width: 100%;
		min-height: 36px;
		padding: 0 12px;
		border-radius: 9px;
		border: 1px solid rgb(148 163 184 / 0.14);
		background: rgb(15 23 42 / 0.55);
		color: rgb(241 245 249);
		font-size: 12.5px;
		outline: none;
	}
	.search-field:focus { border-color: rgb(56 189 248 / 0.45); }
	.chat-groups { display: flex; flex-direction: column; gap: 1rem; overflow-y: auto; padding-right: 2px; }
	.chat-group { display: flex; flex-direction: column; gap: 2px; }
	.group-label {
		padding: 0 10px 4px;
		font-size: 11px;
		font-weight: 500;
		color: rgb(100 116 139);
	}
	.chat-row {
		display: flex;
		align-items: center;
		gap: 6px;
		border-radius: 9px;
		padding: 0 8px 0 10px;
		min-height: 38px;
		transition: background-color 0.12s ease;
	}
	.chat-row:hover { background: rgb(255 255 255 / 0.05); }
	.chat-row-btn {
		flex: 1;
		min-width: 0;
		display: flex;
		align-items: center;
		gap: 8px;
		background: none;
		border: none;
		color: inherit;
		padding: 0;
		cursor: pointer;
		text-align: left;
		min-height: 38px;
	}
	.voice-ic { width: 13px; height: 13px; flex-shrink: 0; color: rgb(56 189 248 / 0.8); }
	.chat-row-title {
		flex: 1;
		min-width: 0;
		overflow: hidden;
		white-space: nowrap;
		font-size: 13.5px;
		color: rgb(226 232 240);
		mask-image: linear-gradient(90deg, #000 88%, transparent);
		-webkit-mask-image: linear-gradient(90deg, #000 88%, transparent);
	}
	.row-action {
		opacity: 0;
		font-size: 11.5px;
		color: rgb(148 163 184);
		background: rgb(15 23 42 / 0.7);
		border: 1px solid rgb(148 163 184 / 0.16);
		border-radius: 7px;
		padding: 3px 8px;
		cursor: pointer;
		transition: opacity 0.12s ease;
	}
	.chat-row:hover .row-action, .chat-row:focus-within .row-action { opacity: 1; }
	.list-item {
		display: flex;
		align-items: center;
		gap: 0.5rem;
		padding: 0.55rem 0.7rem;
		border-radius: 11px;
		background: rgb(15 23 42 / 0.62);
		border: 1px solid rgb(148 163 184 / 0.12);
	}
	.item-main {
		flex: 1;
		display: flex;
		flex-direction: column;
		align-items: flex-start;
		text-align: left;
		gap: 0.15rem;
		background: none;
		border: none;
		color: inherit;
		cursor: pointer;
	}
	.item-main.static { cursor: default; }
	.item-title { font-size: 13px; color: rgb(241 245 249); }
	.item-meta { font-size: 11px; color: rgb(148 163 184); }
	.tag {
		display: inline-block;
		margin-right: 0.38rem;
		padding: 0.08rem 0.4rem;
		border-radius: 6px;
		font-size: 10px;
		text-transform: uppercase;
		background: rgb(56 189 248 / 0.18);
		color: #7dd3fc;
	}
	.mem-form { display: flex; gap: 0.45rem; flex-wrap: wrap; }
	.mem-form input, .mem-form select, .cfg-row select {
		background: rgb(15 23 42 / 0.75);
		border: 1px solid rgb(148 163 184 / 0.2);
		color: rgb(241 245 249);
		border-radius: 9px;
		padding: 0.42rem 0.65rem;
		font-size: 12.5px;
	}
	.mem-form input { flex: 1; min-width: 11rem; }
	.cfg-grid { display: flex; flex-direction: column; gap: 0.55rem; }
	.cfg-row { display: flex; align-items: center; justify-content: space-between; font-size: 13px; }
	.pair-box {
		display: flex;
		gap: 0.5rem;
		align-items: center;
		padding: 0.55rem 0.7rem;
		border-radius: 10px;
		background: rgb(15 23 42 / 0.8);
		border: 1px solid rgb(56 189 248 / 0.25);
	}
	.pair-box code { flex: 1; font-size: 11px; word-break: break-all; color: #7dd3fc; }
	.agent-box { max-height: 12rem; overflow-y: auto; }
	.dock {
		position: absolute;
		left: 50%;
		bottom: calc(1rem + env(safe-area-inset-bottom));
		transform: translateX(-50%);
		width: min(43rem, 94vw);
		display: flex;
		flex-direction: column;
		align-items: center;
		gap: 0.6rem;
		z-index: 20;
	}
	.error-banner {
		width: 100%;
		padding: 0.55rem 0.85rem;
		border-radius: 11px;
		background: rgb(127 29 29 / 0.72);
		border: 1px solid rgb(248 113 113 / 0.4);
		font-size: 12.5px;
		color: #fecaca;
	}
	.steps-row { display: flex; flex-wrap: wrap; gap: 0.35rem; justify-content: center; }
	.step-pill {
		font-size: 11px;
		padding: 0.18rem 0.55rem;
		border-radius: 999px;
		background: rgb(251 191 36 / 0.14);
		border: 1px solid rgb(251 191 36 / 0.28);
		color: #fde68a;
	}
	.transcript-card {
		width: 100%;
		max-height: 14rem;
		overflow-y: auto;
		padding: 0.85rem 1.05rem;
		border-radius: 16px;
		background: linear-gradient(180deg, rgb(12 20 36 / 0.78) 0%, rgb(8 13 23 / 0.86) 100%);
		border: 1px solid rgb(148 163 184 / 0.16);
		backdrop-filter: blur(14px);
		display: flex;
		flex-direction: column;
		gap: 0.6rem;
	}
	.msg { display: flex; flex-direction: column; gap: 0.16rem; text-align: left; }
	.msg-user { padding-bottom: 0.45rem; border-bottom: 1px solid rgb(148 163 184 / 0.1); }
	.msg-assistant { padding-left: 0.65rem; border-left: 2px solid rgb(56 189 248 / 0.45); }
	.speaker { font-size: 10.5px; font-weight: 600; letter-spacing: 0.06em; text-transform: uppercase; color: rgb(148 163 184); }
	.speaker.accent { color: #7dd3fc; }
	.msg-text { font-size: 13.5px; line-height: 1.45; margin: 0; color: rgb(241 245 249); white-space: pre-wrap; }
	.controls-row { width: 100%; display: flex; align-items: center; gap: 0.55rem; }
	.mic-btn {
		width: 46px;
		height: 46px;
		flex-shrink: 0;
		display: grid;
		place-items: center;
		border-radius: 999px;
		background: rgb(15 23 42 / 0.82);
		border: 1px solid rgb(148 163 184 / 0.24);
		color: rgb(226 232 240);
		cursor: pointer;
	}
	.mic-btn.active { background: rgb(14 165 233 / 0.28); border-color: #38bdf8; color: #e0f2fe; }
	.mic-btn svg { width: 20px; height: 20px; }
	.typed {
		flex: 1;
		display: flex;
		align-items: center;
		padding: 0.25rem 0.35rem 0.25rem 0.9rem;
		border-radius: 999px;
		background: rgb(15 23 42 / 0.78);
		border: 1px solid rgb(148 163 184 / 0.2);
	}
	.typed input {
		flex: 1;
		background: transparent;
		border: none;
		outline: none;
		color: rgb(241 245 249);
		font-size: 13.5px;
		min-height: 36px;
	}
	.send-btn {
		width: 34px;
		height: 34px;
		display: grid;
		place-items: center;
		border-radius: 999px;
		background: #0284c7;
		color: #fff;
		border: none;
	}
	.send-btn svg { width: 16px; height: 16px; }
	@media (max-width: 640px) {
		.panel { top: 6.4rem; bottom: 5.8rem; }
		.state-txt { display: none; }
		.views button { padding: 0.28rem 0.55rem; font-size: 11px; }
		.icon-pill { display: none; }
		.transcript-card { max-height: 11.5rem; }
	}
</style>

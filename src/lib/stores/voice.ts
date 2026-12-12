import { get, writable } from 'svelte/store';
import { VOICE_BINS } from '$lib/stores/jarvisVoice';

// Modo Voz (/voice): espelho do estado do pipeline (minerva_voice) recebido pelo WebSocket.
// A página só desenha; microfone, VAD, STT e TTS vivem no pipeline, que existe
// apenas enquanto este WebSocket estiver aberto.

export type VoiceState = 'off' | 'starting' | 'idle' | 'standby' | 'listening' | 'thinking' | 'tool_call' | 'speaking';
export type VoiceView = 'orb' | 'agents';

export interface VoiceLine {
	role: 'user' | 'assistant';
	text: string;
}
export interface VoiceLog {
	ts: number;
	level: string;
	msg: string;
}
export interface VoiceOption {
	id: string;
	label: string;
	detail: string;
}
export interface VoiceTelemetry {
	cpu: number;
	mem: number;
	mem_used_gb: number;
	mem_total_gb: number;
	load: number;
	voice_rss_mb: number;
	agents: Record<string, boolean | string>;
}

export const voiceSession = writable<{
	connected: boolean;
	state: VoiceState;
	detail: string;
	mic: boolean;
	view: VoiceView;
	transcript: VoiceLine[];
	partial: string;
	logs: VoiceLog[];
	telemetry: VoiceTelemetry | null;
	error: string | null;
	stt: string;
	tts: string;
	voice: string;
	voices: VoiceOption[];
	briefing: boolean;
}>({
	connected: false,
	state: 'off',
	detail: '',
	mic: false,
	view: 'orb',
	transcript: [],
	partial: '',
	logs: [],
	telemetry: null,
	error: null,
	stt: '',
	tts: '',
	voice: '',
	voices: [],
	briefing: false
});

// Mesmo formato da store do orbe do Chat, para reaproveitar o JarvisOrb.
export const voiceOrb = writable({ state: 'starting', level: 0, bass: 0, high: 0, real: true });
export const voiceOrbBins = new Float32Array(VOICE_BINS);

const ORB_STATE: Record<VoiceState, string> = {
	off: 'idle',
	starting: 'thinking',
	idle: 'idle',
	standby: 'idle',
	listening: 'listening',
	thinking: 'thinking',
	tool_call: 'tool_call',
	speaking: 'speaking'
};

const setOrbState = (state: VoiceState) =>
	voiceOrb.update((v) => (v.state === ORB_STATE[state] ? v : { ...v, state: ORB_STATE[state] }));

const pushLevel = (level: number, bins: number[]) => {
	if (bins.length === 0) {
		voiceOrbBins.fill(0);
	} else {
		// 16 faixas do pipeline → 32 do orbe (interpolação linear).
		for (let k = 0; k < VOICE_BINS; k++) {
			const pos = (k / (VOICE_BINS - 1)) * (bins.length - 1);
			const i = Math.floor(pos);
			const f = pos - i;
			voiceOrbBins[k] = (bins[i] ?? 0) * (1 - f) + (bins[i + 1] ?? bins[i] ?? 0) * f;
		}
	}
	const mean = (a: number, b: number) => {
		let s = 0;
		for (let i = a; i < b; i++) s += voiceOrbBins[i];
		return s / Math.max(1, b - a);
	};
	voiceOrb.update((v) => ({
		...v,
		level,
		bass: Math.min(1, mean(0, 8) * 1.6),
		high: Math.min(1, mean(22, VOICE_BINS) * 2.2)
	}));
};

const MAX_LOGS = 120;

function handle(ev: any) {
	switch (ev.t) {
		case 'snapshot':
			voiceSession.update((s) => ({
				...s,
				state: ev.state,
				detail: ev.detail ?? '',
				mic: !!ev.mic,
				view: ev.view ?? s.view,
				transcript: ev.transcript ?? [],
				logs: ev.logs ?? [],
				stt: ev.stt ?? '',
				tts: ev.tts ?? '',
				voice: ev.voice ?? s.voice,
				voices: Array.isArray(ev.voices) ? ev.voices : s.voices,
				briefing: !!ev.briefing
			}));
			setOrbState(ev.state);
			break;
		case 'state':
			voiceSession.update((s) => ({
				...s,
				state: ev.state,
				detail: ev.detail ?? '',
				mic: !!ev.mic,
				error: ev.state === 'listening' ? null : s.error
			}));
			setOrbState(ev.state);
			break;
		case 'level':
			pushLevel(ev.level ?? 0, ev.bins ?? []);
			break;
		case 'transcript':
			voiceSession.update((s) => ({
				...s,
				partial: '',
				transcript: [...s.transcript, { role: ev.role, text: ev.text }].slice(-40)
			}));
			break;
		case 'reply':
			voiceSession.update((s) => ({ ...s, partial: s.partial + ev.delta }));
			break;
		case 'reply_done':
			voiceSession.update((s) => ({
				...s,
				partial: '',
				transcript: [...s.transcript, { role: 'assistant', text: ev.text } as VoiceLine].slice(-40)
			}));
			break;
		case 'telemetry':
			voiceSession.update((s) => ({ ...s, telemetry: ev }));
			break;
		case 'log':
			voiceSession.update((s) => ({
				...s,
				logs: [...s.logs, { ts: ev.ts, level: ev.level, msg: ev.msg }].slice(-MAX_LOGS)
			}));
			break;
		case 'view':
			voiceSession.update((s) => ({ ...s, view: ev.view }));
			break;
		case 'voice':
			voiceSession.update((s) => ({
				...s,
				voice: ev.voice ?? s.voice,
				tts: ev.tts ?? s.tts
			}));
			break;
		case 'error':
			voiceSession.update((s) => ({ ...s, error: ev.msg }));
			break;
	}
}

/** Conexão com o pipeline. Fechar (sair da rota) faz o backend encerrar o pipeline. */
export class VoiceLink {
	private ws: WebSocket | null = null;
	private closed = false;
	private retries = 0;
	private timer: ReturnType<typeof setTimeout> | null = null;

	open() {
		this.closed = false;
		const proto = location.protocol === 'https:' ? 'wss' : 'ws';
		const ws = new WebSocket(`${proto}://${location.host}/api/v1/voice/events`);
		this.ws = ws;
		ws.onopen = () => {
			ws.send(JSON.stringify({ type: 'auth', token: localStorage.token ?? '' }));
			this.retries = 0;
			voiceSession.update((s) => ({ ...s, connected: true, error: null }));
		};
		ws.onmessage = (msg) => {
			for (const line of String(msg.data).split('\n')) {
				if (!line.trim()) continue;
				try {
					handle(JSON.parse(line));
				} catch {
					/* linha incompleta: ignora */
				}
			}
		};
		ws.onclose = () => {
			voiceSession.update((s) => ({ ...s, connected: false }));
			if (this.ws === ws) this.ws = null;
			if (!this.closed && this.retries < 5) {
				this.retries += 1;
				this.timer = setTimeout(() => this.open(), 600 * this.retries);
			} else if (!this.closed) {
				voiceSession.update((s) => ({ ...s, state: 'off', error: 'Conexão com o Modo Voz perdida.' }));
			}
		};
	}

	send(payload: Record<string, unknown>) {
		if (this.ws?.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify(payload));
	}

	close() {
		this.closed = true;
		if (this.timer) clearTimeout(this.timer);
		this.ws?.close();
		this.ws = null;
		voiceSession.update((s) => ({ ...s, connected: false, state: 'off', partial: '' }));
		setOrbState('off');
		pushLevel(0, []);
	}
}

export const voiceStateLabel = (state: VoiceState, detail = ''): string =>
	({
		off: 'Desligado',
		starting: 'Iniciando…',
		idle: 'Pausado',
		standby: 'Em espera: diga "Minerva"',
		listening: 'Ouvindo',
		thinking: detail || 'Pensando…',
		tool_call: detail ? `Usando ${detail}` : 'Usando ferramenta',
		speaking: 'Falando'
	})[state] ?? state;

export const currentView = () => get(voiceSession).view;

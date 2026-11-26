import { writable } from 'svelte/store';

export type JarvisState = 'listening' | 'thinking' | 'speaking' | 'muted';

// A tela Jarvis (JarvisCall) desenha o orbe; o CallOverlay só informa o que está acontecendo.
export const jarvisActive = writable(false);

export const jarvisVoice = writable<{
	state: JarvisState;
	level: number; // 0..1, volume geral (microfone ao ouvir, voz da Minerva ao falar)
	bass: number; // 0..1, graves (~80–400 Hz)
	high: number; // 0..1, agudos (~2,5–7,5 kHz)
	real: boolean; // já recebemos o áudio real da Minerva (senão o orbe simula a fala)
}>({ state: 'listening', level: 0, bass: 0, high: 0, real: false });

// Espectro da voz (80 Hz–7,5 kHz em escala logarítmica), 0..1 por faixa.
// Fica fora da store para não criar objetos a cada quadro.
export const VOICE_BINS = 32;
export const voiceBins = new Float32Array(VOICE_BINS);

const LOW_HZ = 80;
const HIGH_HZ = 7500;

/** Converte um espectro do AnalyserNode (bytes 0..255) nas faixas de `voiceBins`. */
const fillBins = (freq: Uint8Array, sampleRate: number) => {
	const nyquist = sampleRate / 2;
	const ratio = HIGH_HZ / LOW_HZ;
	for (let k = 0; k < VOICE_BINS; k++) {
		const f0 = LOW_HZ * Math.pow(ratio, k / VOICE_BINS);
		const f1 = LOW_HZ * Math.pow(ratio, (k + 1) / VOICE_BINS);
		const i0 = Math.min(freq.length - 1, Math.floor((f0 / nyquist) * freq.length));
		const i1 = Math.min(freq.length - 1, Math.max(i0, Math.ceil((f1 / nyquist) * freq.length)));
		let peak = 0;
		for (let i = i0; i <= i1; i++) if (freq[i] > peak) peak = freq[i];
		voiceBins[k] = Math.pow(peak / 255, 1.25);
	}
};

const mean = (from: number, to: number) => {
	let sum = 0;
	for (let i = from; i < to; i++) sum += voiceBins[i];
	return sum / Math.max(1, to - from);
};

/** Publica o volume e o espectro atuais. `source` diz de onde vem (microfone ou voz da Minerva). */
export const pushAudio = (
	freq: Uint8Array,
	sampleRate: number,
	level: number,
	source: 'mic' | 'voice'
) => {
	fillBins(freq, sampleRate);
	const bass = Math.min(1, mean(0, 8) * 1.6);
	const high = Math.min(1, mean(22, VOICE_BINS) * 2.2);
	jarvisVoice.update((v) => ({
		...v,
		level: Math.max(0, Math.min(1, level)),
		bass,
		high,
		real: source === 'voice' ? true : v.real
	}));
};

/** Zera volume e espectro (fim de um trecho de fala, microfone mudo etc.). */
export const pushSilence = () => {
	voiceBins.fill(0);
	jarvisVoice.update((v) => (v.level === 0 && v.bass === 0 && v.high === 0 ? v : { ...v, level: 0, bass: 0, high: 0 }));
};

export const setJarvisState = (state: JarvisState) =>
	jarvisVoice.update((v) => (v.state === state ? v : { ...v, state }));

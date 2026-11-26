import { describe, expect, it } from 'vitest';
import { get } from 'svelte/store';
import { jarvisVoice, pushAudio, pushSilence, voiceBins, VOICE_BINS } from './jarvisVoice';

// Espectro de 256 faixas a 48 kHz (cada faixa = 93,75 Hz), com energia só em `hz`.
const spectrumAt = (hz: number) => {
	const freq = new Uint8Array(256);
	freq[Math.round(hz / ((48000 / 2) / 256))] = 255;
	return freq;
};

describe('jarvisVoice', () => {
	it('voz grave acende os graves e não os agudos', () => {
		pushAudio(spectrumAt(190), 48000, 0.5, 'voice');
		const v = get(jarvisVoice);
		expect(v.bass).toBeGreaterThan(0.1);
		expect(v.high).toBe(0);
		expect(v.real).toBe(true);
		expect(v.level).toBeCloseTo(0.5);
	});

	it('som agudo acende os agudos e não os graves', () => {
		pushAudio(spectrumAt(5000), 48000, 0.4, 'voice');
		const v = get(jarvisVoice);
		expect(v.high).toBeGreaterThan(0.1);
		expect(v.bass).toBe(0);
	});

	it('o volume fica entre 0 e 1 e o silêncio zera tudo', () => {
		pushAudio(spectrumAt(1000), 48000, 7, 'mic');
		expect(get(jarvisVoice).level).toBe(1);
		pushSilence();
		const v = get(jarvisVoice);
		expect([v.level, v.bass, v.high]).toEqual([0, 0, 0]);
		expect(Array.from(voiceBins).every((x) => x === 0)).toBe(true);
		expect(voiceBins.length).toBe(VOICE_BINS);
	});
});

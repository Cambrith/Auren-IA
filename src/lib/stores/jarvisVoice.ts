import { writable } from 'svelte/store';

export type JarvisState = 'listening' | 'thinking' | 'speaking' | 'muted';

// A tela Jarvis (JarvisCall) desenha o orbe; o CallOverlay só informa o que está acontecendo.
export const jarvisActive = writable(false);
export const jarvisVoice = writable<{ state: JarvisState; level: number }>({
	state: 'listening',
	level: 0
});

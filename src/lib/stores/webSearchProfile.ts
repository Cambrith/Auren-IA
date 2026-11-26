import { writable } from 'svelte/store';

import type { WebSearchProfile } from '$lib/apis/retrieval';

const KEY = 'minervaWebSearchProfile';

const read = (): string => {
	try {
		return (typeof localStorage !== 'undefined' && localStorage.getItem(KEY)) || 'auto';
	} catch {
		return 'auto';
	}
};

/** Perfil de pesquisa na web escolhido neste aparelho ('auto' = a Minerva escolhe). */
export const webSearchProfile = writable<string>(read());

webSearchProfile.subscribe((value) => {
	try {
		if (typeof localStorage !== 'undefined') localStorage.setItem(KEY, value);
	} catch {
		// armazenamento indisponível: a escolha vale só nesta sessão
	}
});

/** Perfis disponíveis, carregados do servidor ao abrir o menu. */
export const webSearchProfiles = writable<WebSearchProfile[]>([]);

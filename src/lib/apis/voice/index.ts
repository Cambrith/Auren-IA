import { WEBUI_API_BASE_URL } from '$lib/constants';

const request = async (token: string, path: string, init: RequestInit = {}) => {
	const res = await fetch(`${WEBUI_API_BASE_URL}/voice${path}`, {
		...init,
		headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` }
	});
	if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || 'Falha no Modo Voz.');
	return res.json();
};

export const getVoiceStatus = (token: string) => request(token, '/status');

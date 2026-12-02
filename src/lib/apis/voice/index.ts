import { WEBUI_API_BASE_URL } from '$lib/constants';

export interface VoiceApproval {
	id: string;
	description?: string;
	summary?: string;
	action_type?: string;
	tool_name?: string;
	payload?: unknown;
	arguments?: unknown;
	[key: string]: unknown;
}

const request = async (token: string, path: string, init: RequestInit = {}) => {
	const res = await fetch(`${WEBUI_API_BASE_URL}/voice${path}`, {
		...init,
		headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` }
	});
	if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || 'Falha no Modo Voz.');
	return res.json();
};

export const listVoiceApprovals = (token: string): Promise<{ actions: VoiceApproval[]; count: number }> =>
	request(token, '/approvals');

export const decideVoiceApproval = (token: string, id: string, decision: 'approve' | 'deny') =>
	request(token, `/approvals/${encodeURIComponent(id)}/${decision}`, { method: 'POST' });

export const getVoiceStatus = (token: string) => request(token, '/status');

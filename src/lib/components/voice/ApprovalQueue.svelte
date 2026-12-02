<script lang="ts">
	import { onDestroy, onMount } from 'svelte';
	import { toast } from 'svelte-sonner';
	import { decideVoiceApproval, listVoiceApprovals, type VoiceApproval } from '$lib/apis/voice';

	// Ações sensíveis (mensagens, e-mails…) que o OpenJarvis segurou até o Mestre decidir.
	// Só um clique aqui aprova: o modelo não tem como se autoaprovar.
	export let active = true;

	let items: VoiceApproval[] = [];
	let error = '';
	let busy: Record<string, boolean> = {};
	let timer: ReturnType<typeof setInterval> | null = null;

	const refresh = async () => {
		try {
			items = (await listVoiceApprovals(localStorage.token)).actions ?? [];
			error = '';
		} catch (e: any) {
			error = e?.message ?? 'Fila indisponível.';
		}
	};

	const decide = async (id: string, decision: 'approve' | 'deny') => {
		busy = { ...busy, [id]: true };
		try {
			await decideVoiceApproval(localStorage.token, id, decision);
			toast.success(decision === 'approve' ? 'Ação aprovada.' : 'Ação recusada.');
			await refresh();
		} catch (e: any) {
			toast.error(e?.message ?? 'Não foi possível registrar a decisão.');
		} finally {
			busy = { ...busy, [id]: false };
		}
	};

	$: if (active && !timer) {
		void refresh();
		timer = setInterval(refresh, 3000);
	} else if (!active && timer) {
		clearInterval(timer);
		timer = null;
	}

	onMount(refresh);
	onDestroy(() => timer && clearInterval(timer));

	const describe = (a: VoiceApproval) => a.description || a.summary || a.action_type || a.tool_name || 'Ação';
</script>

<div class="queue">
	{#if error}
		<p class="muted">{error}</p>
	{:else if items.length === 0}
		<p class="muted">Nenhuma aprovação pendente.</p>
	{/if}
	{#each items as item (item.id)}
		<div class="card">
			<div class="what">{describe(item)}</div>
			{#if item.payload || item.arguments}
				<pre class="args">{JSON.stringify(item.payload ?? item.arguments, null, 2)}</pre>
			{/if}
			<div class="actions">
				<button class="deny" disabled={busy[item.id]} on:click={() => decide(item.id, 'deny')}>Recusar</button>
				<button class="approve" disabled={busy[item.id]} on:click={() => decide(item.id, 'approve')}>Aprovar</button>
			</div>
		</div>
	{/each}
</div>

<style>
	.queue {
		display: flex;
		flex-direction: column;
		gap: 0.75rem;
		height: 100%;
		overflow-y: auto;
		scrollbar-width: none;
	}
	.muted {
		color: rgb(100 116 139);
		font-size: 13px;
	}
	.card {
		border: 1px solid rgb(56 189 248 / 0.18);
		background: rgb(15 23 42 / 0.55);
		border-radius: 12px;
		padding: 0.85rem 1rem;
	}
	.what {
		color: rgb(226 232 240);
		font-size: 14px;
		font-weight: 500;
	}
	.args {
		margin: 0.5rem 0 0;
		max-height: 10rem;
		overflow: auto;
		font: 11.5px/1.5 ui-monospace, monospace;
		color: rgb(148 163 184);
		white-space: pre-wrap;
	}
	.actions {
		display: flex;
		justify-content: flex-end;
		gap: 0.5rem;
		margin-top: 0.75rem;
	}
	button {
		font-size: 12.5px;
		font-weight: 500;
		padding: 0.35rem 0.9rem;
		border-radius: 8px;
		transition: background 0.15s;
	}
	button:disabled {
		opacity: 0.5;
	}
	.deny {
		color: rgb(203 213 225);
		background: rgb(51 65 85 / 0.6);
	}
	.deny:hover {
		background: rgb(71 85 105 / 0.7);
	}
	.approve {
		color: #04131f;
		background: #38bdf8;
	}
	.approve:hover {
		background: #7dd3fc;
	}
</style>

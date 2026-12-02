<script lang="ts">
	import { afterUpdate } from 'svelte';
	import type { VoiceLog } from '$lib/stores/voice';

	export let logs: VoiceLog[] = [];

	let box: HTMLDivElement;
	afterUpdate(() => {
		if (box) box.scrollTop = box.scrollHeight;
	});

	const time = (ts: number) =>
		new Date(ts * 1000).toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
</script>

<div class="log" bind:this={box} role="log" aria-label="Registro dos agentes">
	{#if logs.length === 0}
		<p class="empty">Nenhum evento ainda.</p>
	{/if}
	{#each logs as entry (entry.ts + entry.msg)}
		<div class="row {entry.level}">
			<span class="ts">{time(entry.ts)}</span>
			<span class="msg">{entry.msg}</span>
		</div>
	{/each}
</div>

<style>
	.log {
		height: 100%;
		overflow-y: auto;
		font: 12px/1.55 ui-monospace, 'JetBrains Mono', monospace;
		color: rgb(203 213 225 / 0.9);
		scrollbar-width: none;
	}
	.row {
		display: flex;
		gap: 0.75rem;
		padding: 0.15rem 0;
	}
	.ts {
		color: rgb(100 116 139);
		flex-shrink: 0;
	}
	.row.warn .msg {
		color: #fbbf24;
	}
	.row.error .msg {
		color: #f87171;
	}
	.empty {
		color: rgb(100 116 139);
	}
</style>

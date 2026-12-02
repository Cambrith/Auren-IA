<script lang="ts">
	import type { VoiceTelemetry } from '$lib/stores/voice';

	export let telemetry: VoiceTelemetry | null;
	export let stt = '';
	export let tts = '';
	export let briefing = false;

	const ok = (v: unknown) => v === true;
</script>

<div class="strip" aria-label="Telemetria">
	{#if telemetry}
		<span title="Uso total de CPU">CPU {telemetry.cpu.toFixed(0)}%</span>
		<span title="Memória em uso">RAM {telemetry.mem_used_gb}/{telemetry.mem_total_gb} GB</span>
		<span title="Memória do pipeline de voz">Voz {Math.round(telemetry.voice_rss_mb)} MB</span>
		<span class="dot" class:on={ok(telemetry.agents?.openjarvis)} title="OpenJarvis (:8000)">OpenJarvis</span>
	{:else}
		<span>—</span>
	{/if}
	{#if stt}<span title="Fala → texto">STT {stt}</span>{/if}
	{#if tts}<span title="Texto → fala">TTS {tts}</span>{/if}
	<span class="dot" class:on={briefing} title="Briefing do dia pré-carregado">Briefing</span>
</div>

<style>
	.strip {
		display: flex;
		flex-wrap: wrap;
		gap: 0.35rem 0.9rem;
		font: 500 11px/1.4 'Inter', system-ui, sans-serif;
		letter-spacing: 0.02em;
		color: rgb(148 163 184 / 0.85);
		font-variant-numeric: tabular-nums;
	}
	.dot::before {
		content: '';
		display: inline-block;
		width: 6px;
		height: 6px;
		margin-right: 5px;
		border-radius: 999px;
		background: rgb(100 116 139 / 0.6);
		vertical-align: 1px;
	}
	.dot.on::before {
		background: #34d399;
		box-shadow: 0 0 6px #34d399;
	}
</style>

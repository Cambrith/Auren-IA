<script lang="ts">
	import { createEventDispatcher } from 'svelte';
	import hljs from 'highlight.js';
	import 'highlight.js/styles/github-dark.min.css';
	import { highlightCodeBlock } from '$lib/utils/codeHighlight';

	export let code: string = '';
	export let lang: string = '';
	export let label: string = '';
	export let compact: boolean = false;
	export let initiallyCollapsed: boolean = false;
	export let streaming: boolean = false;

	const dispatch = createEventDispatcher<{
		copy: string;
	}>();

	let copied = false;
	let wrapLines = false;
	let collapsed = initiallyCollapsed;
	let shikiHtml: string | null = null;
	let shikiTimer: ReturnType<typeof setTimeout> | null = null;
	let shikiGen = 0;

	const LANG_ALIASES: Record<string, string> = {
		py: 'python',
		js: 'javascript',
		mjs: 'javascript',
		cjs: 'javascript',
		ts: 'typescript',
		mts: 'typescript',
		sh: 'bash',
		shell: 'bash',
		zsh: 'bash',
		yml: 'yaml',
		md: 'markdown',
		rs: 'rust',
		rb: 'ruby',
		cs: 'csharp',
		cpp: 'cpp',
		'c++': 'cpp',
		html: 'html',
		xml: 'xml',
		svelte: 'svelte'
	};

	const LANG_DISPLAY: Record<string, string> = {
		python: 'Python',
		javascript: 'JavaScript',
		typescript: 'TypeScript',
		tsx: 'TSX',
		jsx: 'JSX',
		bash: 'Bash',
		json: 'JSON',
		yaml: 'YAML',
		html: 'HTML',
		css: 'CSS',
		scss: 'SCSS',
		sql: 'SQL',
		rust: 'Rust',
		go: 'Go',
		svelte: 'Svelte',
		markdown: 'Markdown',
		diff: 'Diff',
		patch: 'Diff',
		text: 'Texto'
	};

	$: normalizedLang = (() => {
		const raw = (lang || '').trim().toLowerCase().split(/\s+/)[0] || '';
		return LANG_ALIASES[raw] || raw || 'text';
	})();

	$: displayLang = label || LANG_DISPLAY[normalizedLang] || (normalizedLang === 'text' ? 'Código' : normalizedLang.toUpperCase());
	$: isDiff = normalizedLang === 'diff' || normalizedLang === 'patch';
	$: lines = (code || '').replace(/\r\n/g, '\n').split('\n');
	$: lineCount = lines.length > 1 && lines[lines.length - 1] === '' ? lines.length - 1 : lines.length;
	$: showLineNumbers = !isDiff && lineCount > 3 && lineCount <= 400;

	$: hljsHtml = (() => {
		if (isDiff) return '';
		try {
			if (normalizedLang !== 'text' && hljs.getLanguage(normalizedLang)) {
				return hljs.highlight(code, { language: normalizedLang, ignoreIllegals: true }).value;
			}
		} catch {
			// Fallback to escaped text
		}
		return '';
	})();

	$: diffRows = isDiff
		? lines.map((line) => {
				if (line.startsWith('@@')) return { kind: 'hunk', text: line };
				if (
					line.startsWith('diff --git') ||
					line.startsWith('index ') ||
					line.startsWith('--- ') ||
					line.startsWith('+++ ')
				) {
					return { kind: 'meta', text: line };
				}
				if (line.startsWith('+')) return { kind: 'add', text: line };
				if (line.startsWith('-')) return { kind: 'del', text: line };
				return { kind: 'ctx', text: line };
			})
		: [];

	$: if (typeof window !== 'undefined' && !isDiff && !collapsed && code && normalizedLang !== 'text') {
		scheduleShiki(code, normalizedLang, streaming);
	} else if (isDiff || !code) {
		shikiHtml = null;
	}

	function scheduleShiki(src: string, targetLang: string, isLive: boolean) {
		if (shikiTimer) clearTimeout(shikiTimer);
		const delay = isLive ? 260 : 40;
		const gen = ++shikiGen;
		shikiTimer = setTimeout(async () => {
			try {
				const html = await highlightCodeBlock(src, targetLang);
				if (gen === shikiGen && html) {
					shikiHtml = html;
				}
			} catch {
				// Keep hljs highlight visible on unsupported languages
			}
		}, delay);
	}

	function handleCopy() {
		copied = true;
		dispatch('copy', code);
		setTimeout(() => {
			copied = false;
		}, 1400);
	}
</script>

<div
	class="dev-code-card group/code relative {compact ? 'my-1.5' : 'my-3'} rounded-xl border border-gray-200/85 dark:border-white/[0.08] bg-[#f8fafc] dark:bg-[var(--code-surface)] overflow-hidden text-left shadow-sm"
	dir="ltr"
>
	<!-- Cabeçalho limpo estilo Claude -->
	<div class="flex h-8.5 items-center justify-between gap-2 border-b border-gray-200/75 dark:border-white/[0.06] bg-gray-100/80 dark:bg-white/[0.03] px-3 text-[11.5px] select-none">
		<div class="flex items-center gap-2 min-w-0">
			<span class="font-medium text-gray-700 dark:text-slate-300 truncate">{displayLang}</span>
			{#if lineCount > 4}
				<span class="font-mono text-[10.5px] text-gray-400 dark:text-slate-500 tabular-nums">
					{lineCount} {lineCount === 1 ? 'linha' : 'linhas'}
				</span>
			{/if}
		</div>

		<div class="flex items-center gap-1 shrink-0">
			{#if !isDiff && lineCount > 1}
				<button
					type="button"
					class="rounded-md px-1.5 py-0.5 text-[11px] transition {wrapLines
						? 'bg-sky-500/15 text-sky-600 dark:text-sky-300'
						: 'text-gray-500 dark:text-slate-400 hover:bg-gray-200/70 dark:hover:bg-white/[0.06] hover:text-gray-800 dark:hover:text-slate-200'}"
					title="Alternar quebra de linha"
					on:click={() => (wrapLines = !wrapLines)}
				>
					Quebra
				</button>
			{/if}
			{#if lineCount > 18 || initiallyCollapsed}
				<button
					type="button"
					class="rounded-md px-1.5 py-0.5 text-[11px] text-gray-500 dark:text-slate-400 hover:bg-gray-200/70 dark:hover:bg-white/[0.06] hover:text-gray-800 dark:hover:text-slate-200 transition"
					on:click={() => (collapsed = !collapsed)}
				>
					{collapsed ? 'Expandir' : 'Recolher'}
				</button>
			{/if}
			<button
				type="button"
				class="inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-[11px] font-medium transition {copied
					? 'text-emerald-600 dark:text-emerald-400'
					: 'text-gray-600 dark:text-slate-300 hover:bg-gray-200/70 dark:hover:bg-white/[0.06] hover:text-gray-900 dark:hover:text-white'}"
				on:click={handleCopy}
			>
				{#if copied}
					<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" class="size-3.5">
						<path fill-rule="evenodd" d="M16.704 4.153a.75.75 0 0 1 .143 1.052l-8 10.5a.75.75 0 0 1-1.127.075l-4.5-4.5a.75.75 0 0 1 1.06-1.06l3.894 3.893 7.48-9.817a.75.75 0 0 1 1.05-.143Z" clip-rule="evenodd" />
					</svg>
					<span>Copiado</span>
				{:else}
					<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" class="size-3.5">
						<rect x="6.75" y="6.75" width="9.5" height="9.5" rx="1.75" />
						<path stroke-linecap="round" stroke-linejoin="round" d="M13.25 6.75V5.5A1.75 1.75 0 0 0 11.5 3.75h-6A1.75 1.75 0 0 0 3.75 5.5v6a1.75 1.75 0 0 0 1.75 1.75h1.25" />
					</svg>
					<span>Copiar</span>
				{/if}
			</button>
		</div>
	</div>

	{#if collapsed}
		<button
			type="button"
			class="flex w-full items-center justify-between px-3.5 py-2 text-left text-xs text-gray-500 dark:text-slate-400 hover:bg-gray-100/60 dark:hover:bg-white/[0.025] transition"
			on:click={() => (collapsed = false)}
		>
			<span class="font-mono text-[11.5px] truncate text-gray-600 dark:text-slate-300">
				{lines.slice(0, 2).join(' ').trim().slice(0, 90) || 'Bloco recolhido'}
			</span>
			<span class="shrink-0 ml-2 text-sky-500 font-medium">Mostrar {lineCount} linhas</span>
		</button>
	{:else if isDiff}
		<div class="max-h-[420px] overflow-auto py-1 font-mono text-[12px] leading-[1.55]">
			{#each diffRows as row}
				<div
					class="px-3.5 whitespace-pre {row.kind === 'add'
						? 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-300'
						: row.kind === 'del'
							? 'bg-rose-500/12 text-rose-700 dark:text-rose-300'
							: row.kind === 'hunk'
								? 'bg-sky-500/10 text-sky-600 dark:text-sky-300 py-0.5'
								: row.kind === 'meta'
									? 'text-gray-400 dark:text-slate-500'
									: 'text-gray-700 dark:text-slate-300'}"
				>
					{row.text}
				</div>
			{/each}
		</div>
	{:else}
		<div class="relative flex max-h-[520px] overflow-auto text-[12.5px] leading-[1.6] font-mono">
			{#if showLineNumbers}
				<div
					class="sticky left-0 shrink-0 select-none border-r border-gray-200/70 dark:border-white/[0.05] bg-gray-100/50 dark:bg-[var(--code-surface)] px-2.5 py-3 text-right text-[11px] leading-[1.6] text-gray-400/80 dark:text-slate-600 tabular-nums"
					aria-hidden="true"
				>
					{#each Array(lineCount) as _, i}
						<div>{i + 1}</div>
					{/each}
				</div>
			{/if}

			<div class="min-w-0 flex-1">
				{#if shikiHtml}
					<div class="dev-shiki {wrapLines ? 'dev-wrap' : ''}">
						{@html shikiHtml}
					</div>
				{:else}
					<pre
						class="dev-hljs m-0 px-4 py-3 text-gray-800 dark:text-slate-200 {wrapLines
							? 'whitespace-pre-wrap break-words'
							: 'whitespace-pre'}"
					>{#if hljsHtml}<code>{@html hljsHtml}</code>{:else}<code>{code}</code>{/if}</pre>
				{/if}
			</div>
		</div>
	{/if}
</div>

<style>
	.dev-code-card :global(code),
	.dev-code-card pre {
		font-family: 'JetBrains Mono', 'Fira Code', ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
		font-size: 12.5px;
		line-height: 1.6;
	}
	.dev-shiki :global(pre.shiki) {
		margin: 0 !important;
		padding: 0.75rem 1rem !important;
		background: transparent !important;
		overflow: visible !important;
	}
	.dev-shiki.dev-wrap :global(pre.shiki),
	.dev-shiki.dev-wrap :global(pre.shiki code) {
		white-space: pre-wrap !important;
		word-break: break-word !important;
	}
	.dev-hljs {
		background: transparent !important;
	}
	:global(.dark) .dev-shiki :global(.shiki),
	:global(.dark) .dev-shiki :global(.shiki span) {
		color: var(--shiki-dark) !important;
		font-style: var(--shiki-dark-font-style) !important;
		font-weight: var(--shiki-dark-font-weight) !important;
		text-decoration: var(--shiki-dark-text-decoration) !important;
	}
</style>

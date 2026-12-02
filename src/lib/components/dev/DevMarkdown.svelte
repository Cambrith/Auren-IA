<script context="module">
	import { marked } from 'marked';
	import markedKatexExtension from '$lib/utils/marked/katex-extension';
	import { disableSingleTilde } from '$lib/utils/marked/strikethrough-extension';

	marked.use(markedKatexExtension({ throwOnError: false }));
	marked.use(disableSingleTilde);
	marked.use({ breaks: true, gfm: true });
</script>

<script lang="ts">
	import { createEventDispatcher, onDestroy } from 'svelte';
	import { type Token } from 'marked';
	import type { DevToolImage } from '$lib/apis/dev';
	import DevCodeBlock from './DevCodeBlock.svelte';
	import MarkdownInlineTokens from '$lib/components/chat/Messages/Markdown/MarkdownInlineTokens.svelte';
	import KatexRenderer from '$lib/components/chat/Messages/Markdown/KatexRenderer.svelte';

	export let id: string = '';
	export let content: string = '';
	export let streaming: boolean = false;

	const dispatch = createEventDispatcher<{
		copy: string;
		openImage: DevToolImage;
	}>();

	let tokens: Token[] = [];
	let pendingRaf: number | null = null;
	let lastParsed = '';

	function lexNow() {
		const src = content || '';
		if (src === lastParsed) return;
		lastParsed = src;
		try {
			tokens = marked.lexer(src);
		} catch {
			tokens = [{ type: 'paragraph', raw: src, text: src, tokens: [{ type: 'text', raw: src, text: src }] } as Token];
		}
	}

	$: {
		const _src = content;
		if (typeof window === 'undefined' || !streaming) {
			if (pendingRaf !== null && typeof cancelAnimationFrame !== 'undefined') {
				cancelAnimationFrame(pendingRaf);
				pendingRaf = null;
			}
			lexNow();
		} else if (pendingRaf === null) {
			pendingRaf = requestAnimationFrame(() => {
				pendingRaf = null;
				lexNow();
			});
		}
	}

	onDestroy(() => {
		if (pendingRaf !== null && typeof cancelAnimationFrame !== 'undefined') {
			cancelAnimationFrame(pendingRaf);
		}
	});
</script>

<div class="dev-markdown space-y-2.5 text-[14px] leading-[1.65] text-gray-800 dark:text-slate-200">
	{#each tokens as token, idx (`${id}-${idx}-${token.type}`)}
		{#if token.type === 'space'}
			<!-- Espaço entre blocos -->
		{:else if token.type === 'code'}
			<DevCodeBlock
				code={token.text || ''}
				lang={token.lang || ''}
				{streaming}
				on:copy={(e) => dispatch('copy', e.detail)}
			/>
		{:else if token.type === 'heading'}
			{@const depth = Math.min(Math.max(token.depth || 2, 1), 6)}
			<svelte:element
				this={`h${depth}`}
				class="font-semibold tracking-tight text-gray-900 dark:text-slate-50 {depth === 1
					? 'text-lg mt-4 mb-1.5'
					: depth === 2
						? 'text-[16px] mt-3.5 mb-1'
						: 'text-[14.5px] mt-2.5 mb-0.5'}"
			>
				<MarkdownInlineTokens id={`${id}-h-${idx}`} tokens={token.tokens || []} done={!streaming} />
			</svelte:element>
		{:else if token.type === 'hr'}
			<hr class="my-3 border-gray-200/80 dark:border-white/[0.08]" />
		{:else if token.type === 'blockquote'}
			<blockquote class="my-2 border-l-2 border-sky-400/50 pl-3.5 py-0.5 text-gray-600 dark:text-slate-300/90">
				{#if token.tokens && token.tokens.length > 0}
					{#each token.tokens as qt, qIdx}
						{#if qt.type === 'paragraph'}
							<p class="leading-relaxed">
								<MarkdownInlineTokens id={`${id}-q-${idx}-${qIdx}`} tokens={qt.tokens || []} done={!streaming} />
							</p>
						{:else if qt.type === 'code'}
							<DevCodeBlock code={qt.text || ''} lang={qt.lang || ''} {streaming} on:copy={(e) => dispatch('copy', e.detail)} />
						{:else}
							<p class="leading-relaxed">{qt.raw}</p>
						{/if}
					{/each}
				{:else}
					{token.text}
				{/if}
			</blockquote>
		{:else if token.type === 'list'}
			<svelte:element
				this={token.ordered ? 'ol' : 'ul'}
				start={token.ordered ? token.start || 1 : undefined}
				class="my-1.5 space-y-1 pl-5 {token.ordered ? 'list-decimal' : 'list-disc'} marker:text-gray-400 dark:marker:text-slate-500"
			>
				{#each token.items || [] as item, iIdx}
					<li class="leading-relaxed pl-1">
						{#if item.task}
							<span class="mr-1.5 inline-flex align-middle">
								<input
									type="checkbox"
									checked={Boolean(item.checked)}
									disabled
									class="size-3.5 rounded accent-sky-500"
								/>
							</span>
						{/if}
						{#if item.tokens}
							{#each item.tokens as subTok, sIdx}
								{#if subTok.type === 'text' || subTok.type === 'paragraph'}
									<MarkdownInlineTokens
										id={`${id}-li-${idx}-${iIdx}-${sIdx}`}
										tokens={subTok.tokens || [subTok]}
										done={!streaming}
									/>
								{:else if subTok.type === 'code'}
									<DevCodeBlock
										code={subTok.text || ''}
										lang={subTok.lang || ''}
										{streaming}
										on:copy={(e) => dispatch('copy', e.detail)}
									/>
								{:else if subTok.type === 'list'}
									<svelte:element
										this={subTok.ordered ? 'ol' : 'ul'}
										class="mt-1 space-y-1 pl-5 {subTok.ordered ? 'list-decimal' : 'list-disc'}"
									>
										{#each subTok.items || [] as nested, nIdx}
											<li>
												<MarkdownInlineTokens
													id={`${id}-li-${idx}-${iIdx}-${sIdx}-${nIdx}`}
													tokens={nested.tokens || []}
													done={!streaming}
												/>
											</li>
										{/each}
									</svelte:element>
								{/if}
							{/each}
						{:else}
							{item.text}
						{/if}
					</li>
				{/each}
			</svelte:element>
		{:else if token.type === 'table'}
			<div class="my-2.5 overflow-x-auto rounded-xl border border-gray-200/80 dark:border-white/[0.08]">
				<table class="w-full border-collapse text-left text-[12.5px]">
					<thead class="bg-gray-100/80 dark:bg-white/[0.04] text-gray-700 dark:text-slate-200">
						<tr>
							{#each token.header || [] as cell, hIdx}
								<th class="border-b border-gray-200/80 dark:border-white/[0.08] px-3 py-2 font-semibold">
									<MarkdownInlineTokens id={`${id}-th-${idx}-${hIdx}`} tokens={cell.tokens || []} done={!streaming} />
								</th>
							{/each}
						</tr>
					</thead>
					<tbody class="divide-y divide-gray-200/60 dark:divide-white/[0.06]">
						{#each token.rows || [] as row, rIdx}
							<tr class="hover:bg-gray-50/70 dark:hover:bg-white/[0.02]">
								{#each row as cell, cIdx}
									<td class="px-3 py-2 align-top">
										<MarkdownInlineTokens
											id={`${id}-td-${idx}-${rIdx}-${cIdx}`}
											tokens={cell.tokens || []}
											done={!streaming}
										/>
									</td>
								{/each}
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		{:else if token.type === 'blockKatex'}
			{#if token.text}
				<KatexRenderer content={token.text} displayMode={true} />
			{/if}
		{:else if token.type === 'paragraph'}
			{@const pTokens = token.tokens || []}
			{#if pTokens.length === 1 && pTokens[0].type === 'image'}
				<div class="my-2">
					<button
						type="button"
						class="overflow-hidden rounded-xl border border-gray-200 dark:border-white/15 bg-black/20 hover:border-sky-400 transition"
						on:click={() => dispatch('openImage', { url: pTokens[0].href, label: pTokens[0].text || 'Imagem' })}
					>
						<img src={pTokens[0].href} alt={pTokens[0].text || 'Imagem'} class="max-h-72 max-w-full object-contain block" />
					</button>
				</div>
			{:else}
				<p class="leading-[1.65] break-words">
					<MarkdownInlineTokens id={`${id}-p-${idx}`} tokens={pTokens} done={!streaming} />
				</p>
			{/if}
		{:else if token.type === 'text'}
			<p class="leading-[1.65] break-words">
				{#if token.tokens}
					<MarkdownInlineTokens id={`${id}-t-${idx}`} tokens={token.tokens} done={!streaming} />
				{:else}
					{token.text}
				{/if}
			</p>
		{/if}
	{/each}
</div>

<style>
	.dev-markdown :global(code:not(pre code)) {
		border-radius: 0.375rem;
		background-color: rgba(148, 163, 184, 0.16);
		padding: 0.125rem 0.375rem;
		font-family: 'JetBrains Mono', 'Fira Code', ui-monospace, monospace;
		font-size: 0.85em;
		color: inherit;
	}
	:global(.dark) .dev-markdown :global(code:not(pre code)) {
		background-color: rgba(255, 255, 255, 0.08);
		color: #e2e8f0;
	}
	.dev-markdown :global(a) {
		color: #38bdf8;
		text-decoration: underline;
		text-underline-offset: 2px;
	}
	.dev-markdown :global(strong) {
		font-weight: 600;
		color: #111827;
	}
	:global(.dark) .dev-markdown :global(strong) {
		color: #f8fafc;
	}
</style>

<script lang="ts">
	import { createEventDispatcher } from 'svelte';
	import type { DevToolImage } from '$lib/apis/dev';
	import DevToolIcon from './DevToolIcon.svelte';
	import type { ToolCallItem } from './types';

	export let tools: ToolCallItem[] = [];
	export let streaming = false;

	const dispatch = createEventDispatcher<{
		toggleTool: string;
		previewFile: string;
		copy: string;
		openImage: DevToolImage;
	}>();

	let manualExpanded: boolean | null = null;

	$: allDone = tools.length > 0 && tools.every((t) => t.done);
	$: hasErrors = tools.some((t) => t.isError);
	$: runningTools = tools.filter((t) => !t.done);
	$: isSingleTool = tools.length === 1;
	$: shouldCollapseGroup =
		!isSingleTool &&
		(manualExpanded === null ? allDone && !hasErrors && !streaming : !manualExpanded);

	$: groupImages = tools.flatMap((t) => t.images || []);

	function basename(p: string): string {
		const clean = (p || '').trim().replace(/\/+$/, '');
		if (!clean) return '';
		const parts = clean.split('/');
		return parts[parts.length - 1] || clean;
	}

	function formatToolLineTitle(t: ToolCallItem): string {
		if (t.name === 'Bash' && t.input?.description) {
			return String(t.input.description);
		}
		if (t.name === 'Read' && t.summary) {
			return `${t.done ? 'Leu' : 'Lendo'} ${basename(t.summary)}`;
		}
		if ((t.name === 'Edit' || t.name === 'MultiEdit') && t.summary) {
			return `${t.done ? 'Editou' : 'Editando'} ${basename(t.summary)}`;
		}
		if (t.name === 'Write' && t.summary) {
			return `${t.done ? 'Criou' : 'Criando'} ${basename(t.summary)}`;
		}
		if (t.name === 'Bash') {
			return t.summary ? `Executou comando · ${t.summary}` : 'Executando comando';
		}
		return t.summary ? `${t.label} ${t.summary}` : t.label;
	}

	function summarizeGroup(items: ToolCallItem[]): string {
		if (items.length === 1) {
			return formatToolLineTitle(items[0]);
		}
		let cmds = 0;
		let reads: string[] = [];
		let edits: string[] = [];
		let searches = 0;
		let others = 0;

		for (const t of items) {
			if (t.name === 'Bash') cmds++;
			else if (t.name === 'Read') reads.push(basename(t.summary));
			else if (t.name === 'Edit' || t.name === 'MultiEdit' || t.name === 'Write') {
				edits.push(basename(t.summary));
			} else if (t.name === 'Grep' || t.name === 'Glob') searches++;
			else others++;
		}

		const parts: string[] = [];
		const active = items.some((t) => !t.done);
		if (cmds) {
			parts.push(
				active && runningTools.some((t) => t.name === 'Bash')
					? `Executando ${cmds === 1 ? 'comando' : `${cmds} comandos`}`
					: `Executou ${cmds} ${cmds === 1 ? 'comando' : 'comandos'}`
			);
		}
		if (reads.length === 1 && reads[0]) {
			parts.push(`leu ${reads[0]}`);
		} else if (reads.length > 1) {
			parts.push(`leu ${reads.length} arquivos`);
		}
		if (edits.length === 1 && edits[0]) {
			parts.push(`editou ${edits[0]}`);
		} else if (edits.length > 1) {
			parts.push(`editou ${edits.length} arquivos`);
		}
		if (searches) {
			parts.push(`${searches} ${searches === 1 ? 'busca' : 'buscas'}`);
		}
		if (others) {
			parts.push(`${others} ${others === 1 ? 'ação' : 'ações'}`);
		}

		const joined = parts.join(', ');
		if (!joined) return `${items.length} etapas`;
		return joined.charAt(0).toUpperCase() + joined.slice(1);
	}

	$: summaryTitle = summarizeGroup(tools);
</script>

{#if tools.length > 0}
	{#snippet liveImageStrip(imgs, compactMode)}
		{#if imgs && imgs.length > 0}
			<div class="mt-2 flex flex-wrap gap-2 {compactMode ? '' : 'pt-0.5'}">
				{#each imgs.slice(0, 4) as img}
					<button
						type="button"
						class="group/img relative overflow-hidden rounded-xl border border-gray-200/80 dark:border-white/[0.12] bg-gray-950/60 hover:border-sky-400/70 transition shadow-sm"
						title={img.label || 'Ampliar imagem'}
						on:click|stopPropagation={() => dispatch('openImage', img)}
					>
						<img
							src={img.url}
							alt={img.label || 'Captura'}
							class="{compactMode ? 'h-28 sm:h-32 max-w-[220px]' : 'max-h-48 max-w-[300px]'} object-cover block transition-transform duration-150 group-hover/img:scale-[1.02]"
						/>
						{#if img.label}
							<span class="pointer-events-none absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/80 via-black/45 to-transparent px-2 py-1 text-left font-mono text-[10px] text-white/90 truncate">
								{img.label}
							</span>
						{/if}
					</button>
				{/each}
			</div>
		{/if}
	{/snippet}

	{#if isSingleTool}
		{@const tool = tools[0]}
		<div class={tool.expanded || tool.isError ? 'rounded-xl border border-gray-200/75 dark:border-white/[0.08] bg-gray-50/50 dark:bg-white/[0.02] overflow-hidden' : ''}>
			<div class="flex items-center justify-between gap-3">
				<button
					type="button"
					class="group inline-flex min-w-0 items-center gap-1.5 text-left text-[12.5px] leading-5 transition {tool.expanded || tool.isError
						? 'w-full px-3 py-2 text-gray-700 dark:text-slate-200 hover:bg-gray-100/60 dark:hover:bg-white/[0.03]'
						: 'py-0.5 text-gray-500 dark:text-slate-400 hover:text-gray-800 dark:hover:text-slate-200'}"
					on:click={() => dispatch('toggleTool', tool.id)}
				>
					{#if !tool.done}
						<span class="size-1.5 rounded-full bg-sky-400 animate-pulse shrink-0"></span>
					{:else if tool.isError}
						<span class="size-1.5 rounded-full bg-rose-500 shrink-0"></span>
					{/if}
					<DevToolIcon name={tool.icon || tool.name} className="size-3.5 shrink-0 opacity-70" />
					<span class="truncate">{formatToolLineTitle(tool)}</span>
					<svg
						xmlns="http://www.w3.org/2000/svg"
						viewBox="0 0 20 20"
						fill="currentColor"
						class="size-3.5 shrink-0 opacity-60 transition-transform {tool.expanded ? 'rotate-90' : ''}"
					>
						<path
							fill-rule="evenodd"
							d="M7.21 14.77a.75.75 0 0 1 .02-1.06L11.168 10 7.23 6.29a.75.75 0 1 1 1.04-1.08l4.5 4.25a.75.75 0 0 1 0 1.08l-4.5 4.25a.75.75 0 0 1-1.06-.02Z"
							clip-rule="evenodd"
						/>
					</svg>
				</button>
			</div>

			{#if !tool.expanded && tool.images && tool.images.length > 0}
				{@render liveImageStrip(tool.images, true)}
			{/if}

			{#if tool.expanded}
				<div class="border-t border-gray-200/70 dark:border-white/[0.07] px-3 py-2.5 text-[11.5px] space-y-2.5 bg-gray-950/[0.03] dark:bg-black/25">
					{#if tool.name === 'Bash' && tool.input?.command}
						<div class="flex items-start justify-between gap-2 rounded-lg bg-gray-900 dark:bg-[#0b101b] border border-gray-800/80 px-3 py-2 font-mono text-[11px] text-gray-100">
							<div class="min-w-0 whitespace-pre-wrap break-all leading-relaxed">
								<span class="text-sky-400 select-none">$ </span><span>{tool.input.command}</span>
							</div>
							<button
								type="button"
								class="shrink-0 text-[10px] text-gray-400 hover:text-sky-400 transition"
								on:click={() => dispatch('copy', tool.input?.command || '')}
							>
								Copiar
							</button>
						</div>
					{/if}

					{#if (tool.name === 'Edit' || tool.name === 'MultiEdit') && (tool.input?.old_string || tool.input?.new_string)}
						<div class="rounded-lg border border-gray-800/80 overflow-hidden font-mono text-[10.5px]">
							{#if tool.input?.old_string}
								<div class="bg-rose-500/12 px-2.5 py-1.5 text-rose-200 whitespace-pre-wrap break-all max-h-36 overflow-y-auto">
									{#each String(tool.input.old_string).split('\n').slice(0, 14) as ln}
										<div><span class="text-rose-400 select-none">- </span>{ln}</div>
									{/each}
								</div>
							{/if}
							{#if tool.input?.new_string}
								<div class="border-t border-gray-800/80 bg-emerald-500/12 px-2.5 py-1.5 text-emerald-200 whitespace-pre-wrap break-all max-h-36 overflow-y-auto">
									{#each String(tool.input.new_string).split('\n').slice(0, 14) as ln}
										<div><span class="text-emerald-400 select-none">+ </span>{ln}</div>
									{/each}
								</div>
							{/if}
						</div>
					{/if}

					{#if tool.name === 'TodoWrite' && Array.isArray(tool.input?.todos)}
						<div class="space-y-1">
							{#each tool.input.todos as todo}
								<div class="flex items-center gap-2 text-[11.5px]">
									<span
										class="inline-flex size-4 items-center justify-center rounded-full text-[9px] {todo.status === 'completed'
											? 'bg-emerald-500/20 text-emerald-400'
											: todo.status === 'in_progress'
												? 'bg-sky-500/20 text-sky-400'
												: 'bg-gray-800 text-gray-500'}"
									>
										{todo.status === 'completed' ? '✓' : todo.status === 'in_progress' ? '●' : '○'}
									</span>
									<span class={todo.status === 'completed' ? 'line-through text-gray-500' : 'text-gray-700 dark:text-gray-200'}>
										{todo.content}
									</span>
								</div>
							{/each}
						</div>
					{/if}

					{@render liveImageStrip(tool.images, false)}

					{#if tool.result}
						<pre class="max-h-44 overflow-auto whitespace-pre-wrap break-words font-mono text-[11px] leading-relaxed {tool.isError ? 'text-rose-400' : 'text-gray-500 dark:text-slate-400'}">{tool.result}</pre>
					{:else if !tool.done}
						<div class="text-gray-500 italic">Aguardando retorno…</div>
					{/if}

					{#if (tool.name === 'Read' || tool.name === 'Edit' || tool.name === 'Write') && tool.summary}
						<div class="flex justify-end">
							<button
								type="button"
								class="text-[11px] text-sky-500 hover:underline"
								on:click={() => dispatch('previewFile', tool.summary)}
							>
								Abrir no inspetor
							</button>
						</div>
					{/if}
				</div>
			{/if}
		</div>
	{:else}
		<!-- Grupo de múltiplas ferramentas estilo Claude Code Desktop -->
		<div class={!shouldCollapseGroup ? 'rounded-xl border border-gray-200/75 dark:border-white/[0.08] bg-gray-50/40 dark:bg-white/[0.02] overflow-hidden' : ''}>
			<div class="flex items-center justify-between gap-3">
				<button
					type="button"
					class="inline-flex min-w-0 items-center gap-1.5 text-left text-[12.5px] leading-5 transition {!shouldCollapseGroup
						? 'w-full px-3 py-2 text-gray-700 dark:text-slate-200 hover:bg-gray-100/60 dark:hover:bg-white/[0.03]'
						: 'py-0.5 text-gray-500 dark:text-slate-400 hover:text-gray-800 dark:hover:text-slate-200'}"
					on:click={() => (manualExpanded = shouldCollapseGroup)}
				>
					{#if runningTools.length > 0}
						<span class="size-1.5 rounded-full bg-sky-400 animate-pulse shrink-0"></span>
					{:else if hasErrors}
						<span class="size-1.5 rounded-full bg-rose-500 shrink-0"></span>
					{/if}
					<span class="truncate">{summaryTitle}</span>
					<svg
						xmlns="http://www.w3.org/2000/svg"
						viewBox="0 0 20 20"
						fill="currentColor"
						class="size-3.5 shrink-0 opacity-60 transition-transform {shouldCollapseGroup ? '' : 'rotate-90'}"
					>
						<path
							fill-rule="evenodd"
							d="M7.21 14.77a.75.75 0 0 1 .02-1.06L11.168 10 7.23 6.29a.75.75 0 1 1 1.04-1.08l4.5 4.25a.75.75 0 0 1 0 1.08l-4.5 4.25a.75.75 0 0 1-1.06-.02Z"
							clip-rule="evenodd"
						/>
					</svg>
				</button>
			</div>

			{#if shouldCollapseGroup && groupImages.length > 0}
				{@render liveImageStrip(groupImages, true)}
			{/if}

			{#if !shouldCollapseGroup}
				<div class="divide-y divide-gray-200/60 dark:divide-white/[0.06] border-t border-gray-200/60 dark:border-white/[0.06]">
					{#each tools as tool (tool.id)}
						<div>
							<div class="flex items-center justify-between gap-2 px-3 py-2">
								<button
									type="button"
									class="flex flex-1 min-w-0 items-center gap-1.5 text-left text-[12px] text-gray-600 dark:text-slate-300 hover:text-gray-900 dark:hover:text-white transition"
									on:click={() => dispatch('toggleTool', tool.id)}
								>
									{#if !tool.done}
										<span class="size-1.5 rounded-full bg-sky-400 animate-pulse shrink-0"></span>
									{:else if tool.isError}
										<span class="size-1.5 rounded-full bg-rose-500 shrink-0"></span>
									{/if}
									<DevToolIcon name={tool.icon || tool.name} className="size-3.5 shrink-0 opacity-70" />
									<span class="truncate">{formatToolLineTitle(tool)}</span>
									<svg
										xmlns="http://www.w3.org/2000/svg"
										viewBox="0 0 20 20"
										fill="currentColor"
										class="size-3.5 shrink-0 opacity-55 transition-transform {tool.expanded ? 'rotate-90' : ''}"
									>
										<path
											fill-rule="evenodd"
											d="M7.21 14.77a.75.75 0 0 1 .02-1.06L11.168 10 7.23 6.29a.75.75 0 1 1 1.04-1.08l4.5 4.25a.75.75 0 0 1 0 1.08l-4.5 4.25a.75.75 0 0 1-1.06-.02Z"
											clip-rule="evenodd"
										/>
									</svg>
								</button>

								<div class="flex items-center gap-2 shrink-0">
									{#if (tool.name === 'Read' || tool.name === 'Edit' || tool.name === 'Write') && tool.summary}
										<button
											type="button"
											class="hidden sm:inline-flex rounded px-1.5 py-0.5 text-[10px] text-gray-400 hover:bg-sky-500/10 hover:text-sky-500 transition"
											on:click|stopPropagation={() => dispatch('previewFile', tool.summary)}
										>
											Abrir
										</button>
									{/if}
								</div>
							</div>

							{#if !tool.expanded && tool.images && tool.images.length > 0}
								<div class="px-3 pb-2.5">
									{@render liveImageStrip(tool.images, true)}
								</div>
							{/if}

							{#if tool.expanded}
								<div class="border-t border-gray-200/60 dark:border-white/[0.06] bg-gray-950/[0.03] dark:bg-black/25 px-3 py-2.5 text-[11.5px] space-y-2.5">
									{#if tool.name === 'Bash' && tool.input?.command}
										<div class="flex items-start justify-between gap-2 rounded-lg bg-gray-900 dark:bg-[#0b101b] border border-gray-800/80 px-3 py-2 font-mono text-[11px] text-gray-100">
											<div class="min-w-0 whitespace-pre-wrap break-all leading-relaxed">
												<span class="text-sky-400 select-none">$ </span><span>{tool.input.command}</span>
											</div>
											<button
												type="button"
												class="shrink-0 text-[10px] text-gray-400 hover:text-sky-400 transition"
												on:click={() => dispatch('copy', tool.input?.command || '')}
											>
												Copiar
											</button>
										</div>
									{/if}

									{#if (tool.name === 'Edit' || tool.name === 'MultiEdit') && (tool.input?.old_string || tool.input?.new_string)}
										<div class="rounded-lg border border-gray-800/80 overflow-hidden font-mono text-[10.5px]">
											{#if tool.input?.old_string}
												<div class="bg-rose-500/12 px-2.5 py-1.5 text-rose-200 whitespace-pre-wrap break-all max-h-32 overflow-y-auto">
													{#each String(tool.input.old_string).split('\n').slice(0, 14) as ln}
														<div><span class="text-rose-400 select-none">- </span>{ln}</div>
													{/each}
												</div>
											{/if}
											{#if tool.input?.new_string}
												<div class="border-t border-gray-800/80 bg-emerald-500/12 px-2.5 py-1.5 text-emerald-200 whitespace-pre-wrap break-all max-h-32 overflow-y-auto">
													{#each String(tool.input.new_string).split('\n').slice(0, 14) as ln}
														<div><span class="text-emerald-400 select-none">+ </span>{ln}</div>
													{/each}
												</div>
											{/if}
										</div>
									{/if}

									{#if tool.name === 'TodoWrite' && Array.isArray(tool.input?.todos)}
										<div class="space-y-1">
											{#each tool.input.todos as todo}
												<div class="flex items-center gap-2 text-[11px]">
													<span
														class="inline-flex size-4 items-center justify-center rounded-full text-[9px] {todo.status === 'completed'
															? 'bg-emerald-500/20 text-emerald-400'
															: todo.status === 'in_progress'
																? 'bg-sky-500/20 text-sky-400'
																: 'bg-gray-800 text-gray-500'}"
													>
														{todo.status === 'completed' ? '✓' : todo.status === 'in_progress' ? '●' : '○'}
													</span>
													<span class={todo.status === 'completed' ? 'line-through text-gray-500' : 'text-gray-700 dark:text-gray-200'}>
														{todo.content}
													</span>
												</div>
											{/each}
										</div>
									{/if}

									{@render liveImageStrip(tool.images, false)}

									{#if tool.result}
										<pre class="max-h-44 overflow-auto whitespace-pre-wrap break-words font-mono text-[11px] leading-relaxed {tool.isError ? 'text-rose-400' : 'text-gray-500 dark:text-slate-400'}">{tool.result}</pre>
									{:else if !tool.done}
										<div class="text-gray-500 italic">Aguardando retorno…</div>
									{/if}
								</div>
							{/if}
						</div>
					{/each}
				</div>
			{/if}
		</div>
	{/if}
{/if}

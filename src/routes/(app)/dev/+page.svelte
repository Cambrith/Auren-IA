<script lang="ts">
	import { onDestroy, onMount, tick } from 'svelte';
	import { toast } from 'svelte-sonner';
	import {
		askDevSideQuestion,
		getDevFileDiff,
		getDevGitStatus,
		getDevHistoryItem,
		getDevProjectInfo,
		getDevStatus,
		listDevFiles,
		listDevSessions,
		pickDevDirectory,
		readDevFile,
		saveDevHistoryItem,
		setDevMode,
		stopDevRun,
		streamDevChat,
		synthesizeDevTitle,
		uploadDevMedia,
		type DevFileContentResponse,
		type DevFileEntry,
		type DevGitFile,
		type DevMediaAttachment,
		type DevModeInfo,
		type DevModelInfo,
		type DevProjectInfoResponse,
		type DevProviderInfo,
		type DevSessionEntry,
		type DevToolImage
	} from '$lib/apis/dev';
	import DevCodeBlock from '$lib/components/dev/DevCodeBlock.svelte';
	import DevComposer from '$lib/components/dev/DevComposer.svelte';
	import DevInspector from '$lib/components/dev/DevInspector.svelte';
	import DevMarkdown from '$lib/components/dev/DevMarkdown.svelte';
	import DevSystemCard from '$lib/components/dev/DevSystemCard.svelte';
	import DevToolIcon from '$lib/components/dev/DevToolIcon.svelte';
	import DevToolTimeline from '$lib/components/dev/DevToolTimeline.svelte';
	import {
		SLASH_COMMANDS,
		type DevAssistantBlock,
		type DevMessage,
		type DevPastedSnippet,
		type DevTodoItem,
		type EffortLevel,
		type PermissionMode,
		type ToolCallItem
	} from '$lib/components/dev/types';
	import { get } from 'svelte/store';
	import { showSidebar } from '$lib/stores';
	import {
		devActiveCwd,
		devActiveHistoryId,
		devLiveSessions,
		devNewSessionTrigger,
		devPendingNewCwd,
		persistDevLiveSession,
		refreshDynamicDevTitle,
		reloadDevHistory,
		updateDevLiveSession,
		type DevLiveSession
	} from '$lib/stores/dev';

	// Estado do motor FCC & Minerva
	let loadingStatus = true;
	let fccOnline = false;
	let claudeInstalled = false;
	let activeModel = '';
	let activeModelName = '';
	let activeMode: string | null = 'sabia';
	let providers: DevProviderInfo[] = [];
	let modes: DevModeInfo[] = [];
	let models: DevModelInfo[] = [];

	// Estado da sessão e workspace
	let cwd = '';
	let recentDirs: string[] = [];
	let pickingDir = false;
	let extraDirs: string[] = [];
	let attachedFiles: string[] = [];
	let attachedMedia: DevMediaAttachment[] = [];
	let pastedSnippets: DevPastedSnippet[] = [];
	let uploadingMedia = false;
	let lightboxImage: DevToolImage | null = null;
	let currentConvId: string | null = null;
	let lastLoadedConvId: string | null = null;
	let lastNewTrigger = 0;
	let sessionId: string | null = null;
	let permissionMode: PermissionMode = 'bypassPermissions';
	let effort: EffortLevel = '';
	let promptText = '';
	let queuedPrompt: string | null = null;
	let messages: DevMessage[] = [];
	let isStreaming = false;
	let activeRunId: string | null = null;
	let abortController: AbortController | null = null;
	let mascotMood: 'idle' | 'listening' | 'happy' = 'idle';
	let moodResetTimer: ReturnType<typeof setTimeout> | null = null;

	// Cronômetro ao vivo do turno em andamento (session-turn-status-row)
	let turnStartedAt = 0;
	let turnElapsedSec = 0;
	let elapsedInterval: ReturnType<typeof setInterval> | null = null;

	// Inteligência de projeto, Git e Painel Inspetor (começa fechado como no Claude Code Desktop)
	let showInspector = false;
	let inspectorTab: 'changes' | 'files' | 'activity' | 'context' = 'changes';
	let gitIsRepo = false;
	let gitBranch = '';
	let gitFiles: DevGitFile[] = [];
	let selectedDiffFile = '';
	let selectedDiffText = '';
	let loadingDiff = false;
	let projectInfo: DevProjectInfoResponse | null = null;

	// Explorador de arquivos (@ menções + aba Arquivos)
	let projectFiles: DevFileEntry[] = [];
	let fileSearchQuery = '';
	let loadingFiles = false;
	let previewFile: DevFileContentResponse | null = null;
	let loadingPreview = false;
	let fileSearchDebounce: ReturnType<typeof setTimeout> | null = null;

	// Modais
	let showSessionsModal = false;
	let recentSessions: DevSessionEntry[] = [];

	let feedContainer: HTMLElement | null = null;
	let feedContentEl: HTMLDivElement | null = null;
	let observedFeedContentEl: HTMLDivElement | null = null;
	let feedResizeObserver: ResizeObserver | null = null;
	let composerRef: DevComposer | null = null;
	let userScrolledUp = false;
	let hasUnreadBelow = false;
	let lastScrollTop = 0;
	let isProgrammaticScroll = false;
	let programmaticResetTimer: ReturnType<typeof setTimeout> | null = null;
	let userWheelUpAt = 0;

	// Sessões em execução em paralelo
	$: activeLiveSession = currentConvId ? ($devLiveSessions[currentConvId] ?? null) : null;
	$: if (activeLiveSession) {
		messages = activeLiveSession.messages;
		isStreaming = activeLiveSession.isStreaming;
		activeRunId = activeLiveSession.activeRunId;
		abortController = activeLiveSession.abortController;
		sessionId = activeLiveSession.sessionId;
		queuedPrompt = activeLiveSession.queuedPrompt;
		turnStartedAt = activeLiveSession.turnStartedAt;
	}
	$: backgroundRunningSessions = Object.values($devLiveSessions).filter(
		(s) => s.isStreaming && s.convId !== currentConvId
	);
	$: if (isStreaming && turnStartedAt > 0) {
		turnElapsedSec = Math.max(0, (Date.now() - turnStartedAt) / 1000);
		if (!elapsedInterval) {
			elapsedInterval = setInterval(() => {
				if (isStreaming && turnStartedAt > 0) {
					turnElapsedSec = Math.max(0, (Date.now() - turnStartedAt) / 1000);
				}
			}, 100);
		}
	} else if (!isStreaming && elapsedInterval) {
		clearInterval(elapsedInterval);
		elapsedInterval = null;
	}

	// Reativos derivados
	$: devActiveCwd.set(cwd || '');
	$: folderName = cwd ? cwd.split('/').filter(Boolean).pop() || cwd : 'Sem pasta';
	$: allTools = messages.flatMap((m) => m.tools || []);
	$: activeModeObj = modes.find((m) => m.id === activeMode) ?? null;
	$: estTokens = Math.round(
		messages.reduce(
			(acc, m) =>
				acc +
				(m.content?.length || 0) +
				(m.thinking?.length || 0) +
				(m.tools || []).reduce((ta, t) => ta + (t.result?.length || 0) + (t.summary?.length || 0), 0),
			0
		) / 4
	);
	$: activeTodos = extractLatestTodos(messages);
	$: resolvedMascotState =
		promptText.trim().length > 0 ? 'listening' : mascotMood;

	$: greeting = (() => {
		const h = new Date().getHours();
		if (h < 12) return 'Bom dia';
		if (h < 18) return 'Boa tarde';
		return 'Boa noite';
	})();

	function extractLatestTodos(list: DevMessage[]): DevTodoItem[] {
		let latest: DevTodoItem[] = [];
		for (const m of list) {
			for (const t of m.tools || []) {
				if (t.name === 'TodoWrite' && Array.isArray(t.input?.todos)) {
					latest = t.input.todos;
				}
			}
		}
		return latest;
	}

	function pulseMascotMood(mood: 'happy' | 'idle') {
		mascotMood = mood;
		if (moodResetTimer) clearTimeout(moodResetTimer);
		moodResetTimer = setTimeout(() => {
			mascotMood = 'idle';
		}, 2400);
	}

	function markProgrammaticScroll(durationMs = 90) {
		isProgrammaticScroll = true;
		if (programmaticResetTimer) clearTimeout(programmaticResetTimer);
		programmaticResetTimer = setTimeout(() => {
			isProgrammaticScroll = false;
		}, durationMs);
	}

	function schedulePinToBottom(smooth = false) {
		if (!feedContainer) return;
		markProgrammaticScroll(smooth ? 420 : 100);
		if (smooth) {
			feedContainer.scrollTo({ top: feedContainer.scrollHeight, behavior: 'smooth' });
		} else {
			requestAnimationFrame(() => {
				if (!feedContainer || userScrolledUp) return;
				markProgrammaticScroll(100);
				feedContainer.scrollTop = feedContainer.scrollHeight;
				lastScrollTop = feedContainer.scrollTop;
			});
		}
	}

	function handleFeedWheel(e: WheelEvent) {
		if (e.deltaY < -2) {
			userWheelUpAt = Date.now();
		} else if (e.deltaY > 2) {
			userWheelUpAt = 0;
		}
	}

	function handleFeedScroll() {
		if (!feedContainer) return;
		const curTop = feedContainer.scrollTop;
		const maxScroll = feedContainer.scrollHeight - feedContainer.clientHeight;
		if (maxScroll <= 24) {
			userScrolledUp = false;
			hasUnreadBelow = false;
			lastScrollTop = curTop;
			return;
		}
		const dist = maxScroll - curTop;
		if (dist <= 32) {
			userScrolledUp = false;
			hasUnreadBelow = false;
		} else if (
			!isProgrammaticScroll &&
			dist > 80 &&
			(curTop < lastScrollTop - 2 || Date.now() - userWheelUpAt < 400)
		) {
			userScrolledUp = true;
		}
		lastScrollTop = curTop;
	}

	async function scrollToBottom(force = false, smooth = false) {
		if (force) {
			userScrolledUp = false;
			hasUnreadBelow = false;
			userWheelUpAt = 0;
		} else if (userScrolledUp) {
			return;
		}
		await tick();
		if (feedContainer && (force || !userScrolledUp)) {
			schedulePinToBottom(smooth);
		}
	}

	function notifyFeedUpdated(targetConvId: string | null) {
		if (!targetConvId || currentConvId !== targetConvId) return;
		if (userScrolledUp) {
			hasUnreadBelow = true;
		} else {
			void scrollToBottom(false);
		}
	}

	$: if (typeof ResizeObserver !== 'undefined' && feedContentEl !== observedFeedContentEl) {
		if (feedResizeObserver) {
			feedResizeObserver.disconnect();
		}
		observedFeedContentEl = feedContentEl;
		if (feedContentEl) {
			feedResizeObserver = new ResizeObserver(() => {
				if (!feedContainer) return;
				const maxScroll = feedContainer.scrollHeight - feedContainer.clientHeight;
				if (maxScroll <= 24) {
					userScrolledUp = false;
					hasUnreadBelow = false;
				} else if (!userScrolledUp) {
					schedulePinToBottom(false);
				}
			});
			feedResizeObserver.observe(feedContentEl);
		}
	}

	const CWD_STORAGE_KEY = 'minerva.dev.cwd';
	const RECENT_DIRS_STORAGE_KEY = 'minerva.dev.recentDirs';

	async function refreshGit() {
		if (!cwd) {
			gitIsRepo = false;
			gitBranch = '';
			gitFiles = [];
			selectedDiffFile = '';
			selectedDiffText = '';
			return;
		}
		const res = await getDevGitStatus(localStorage.token || '', cwd).catch(() => ({
			is_git: false,
			branch: '',
			files: []
		}));
		gitIsRepo = res.is_git;
		gitBranch = res.branch;
		gitFiles = res.files;
		if (selectedDiffFile && !gitFiles.some((f) => f.path === selectedDiffFile)) {
			selectedDiffFile = '';
			selectedDiffText = '';
		}
	}

	async function refreshProjectContext() {
		loadingFiles = true;
		try {
			const [info, filesRes] = await Promise.all([
				getDevProjectInfo(localStorage.token || '', cwd),
				listDevFiles(localStorage.token || '', cwd, fileSearchQuery, 150)
			]);
			projectInfo = info;
			projectFiles = filesRes.files;
		} finally {
			loadingFiles = false;
		}
	}

	function handleFileSearch(query: string) {
		fileSearchQuery = query;
		if (fileSearchDebounce) clearTimeout(fileSearchDebounce);
		fileSearchDebounce = setTimeout(async () => {
			const res = await listDevFiles(localStorage.token || '', cwd, query, 120);
			projectFiles = res.files;
		}, 120);
	}

	async function handlePreviewFile(rawPath: string) {
		if (!rawPath) return;
		let relPath = rawPath.trim();
		if (cwd && relPath.startsWith(cwd)) {
			relPath = relPath.slice(cwd.length).replace(/^\/+/, '');
		}
		showInspector = true;
		inspectorTab = 'files';
		loadingPreview = true;
		try {
			previewFile = await readDevFile(localStorage.token || '', cwd, relPath);
		} catch (err: any) {
			toast.error(err?.message || 'Não foi possível abrir o arquivo.');
			previewFile = null;
		} finally {
			loadingPreview = false;
		}
	}

	async function openFileDiff(filePath: string) {
		if (!cwd) return;
		if (selectedDiffFile === filePath) {
			selectedDiffFile = '';
			selectedDiffText = '';
			return;
		}
		selectedDiffFile = filePath;
		loadingDiff = true;
		try {
			const res = await getDevFileDiff(localStorage.token || '', cwd, filePath);
			selectedDiffText = res.diff;
		} catch {
			selectedDiffText = 'Não foi possível carregar o diff deste arquivo.';
		} finally {
			loadingDiff = false;
		}
	}

	async function loadStatus() {
		loadingStatus = true;
		try {
			const st = await getDevStatus(localStorage.token || '', true);
			fccOnline = st.fcc_online;
			claudeInstalled = st.claude_installed;
			activeModel = st.active_model;
			activeModelName = st.active_model_name;
			activeMode = st.active_mode ?? (st.active_model ? null : 'sabia');
			providers = st.providers;
			modes = st.modes;
			models = st.models;
			// Permite conversar sem pasta (controle total do PC) por padrão, respeitando escolha explícita salva
			if (typeof localStorage !== 'undefined') {
				const savedCwd = localStorage.getItem(CWD_STORAGE_KEY);
				if (savedCwd !== null) {
					cwd = savedCwd;
				}
				try {
					const rawRecent = localStorage.getItem(RECENT_DIRS_STORAGE_KEY);
					if (rawRecent) {
						const parsed = JSON.parse(rawRecent);
						if (Array.isArray(parsed)) {
							recentDirs = parsed.filter((d): d is string => typeof d === 'string' && d.trim().length > 0).slice(0, 6);
						}
					}
				} catch {
					recentDirs = [];
				}
			}
			await Promise.all([refreshGit(), refreshProjectContext()]);
		} catch (err: any) {
			toast.error(err?.message || 'Erro ao carregar estado da Minerva Dev.');
		} finally {
			loadingStatus = false;
		}
	}

	function cyclePermissionMode() {
		const order: PermissionMode[] = ['bypassPermissions', 'acceptEdits', 'plan'];
		const next = order[(order.indexOf(permissionMode) + 1) % order.length];
		permissionMode = next;
		const labels: Record<PermissionMode, string> = {
			plan: 'Planejar (somente leitura)',
			acceptEdits: 'Auto-edição',
			bypassPermissions: 'Acesso total (controle total do PC)'
		};
		toast.info(`Permissão: ${labels[next]}`);
	}

	function toggleInspectorPanel() {
		showInspector = !showInspector;
		if (showInspector && !gitIsRepo && inspectorTab === 'changes') {
			inspectorTab = 'files';
		}
	}

	function handleGlobalKeydown(e: KeyboardEvent) {
		if (e.key === 'Escape') {
			if (lightboxImage) {
				lightboxImage = null;
				return;
			}
			if (showSessionsModal) {
				showSessionsModal = false;
				return;
			}
			if (isStreaming) {
				stopGeneration();
				return;
			}
		}

		// Shift+Tab cicla modo de permissão (atalho nativo do Claude Code)
		if (e.key === 'Tab' && e.shiftKey) {
			e.preventDefault();
			e.stopPropagation();
			cyclePermissionMode();
			return;
		}

		// Ctrl+\ ou Cmd+\ alterna o painel direito (suporta layouts ABNT2 e US)
		if (
			(e.ctrlKey || e.metaKey) &&
			!e.altKey &&
			(e.key === '\\' || e.key === '|' || e.code === 'Backslash' || e.code === 'IntlBackslash')
		) {
			e.preventDefault();
			e.stopPropagation();
			toggleInspectorPanel();
		}
	}

	onMount(() => {
		loadStatus();
		reloadDevHistory(localStorage.token || '');
		window.addEventListener('keydown', handleGlobalKeydown, true);
		return () => {
			window.removeEventListener('keydown', handleGlobalKeydown, true);
		};
	});

	onDestroy(() => {
		if (elapsedInterval) clearInterval(elapsedInterval);
		if (moodResetTimer) clearTimeout(moodResetTimer);
		if (fileSearchDebounce) clearTimeout(fileSearchDebounce);
		if (programmaticResetTimer) clearTimeout(programmaticResetTimer);
		if (feedResizeObserver) feedResizeObserver.disconnect();
	});

	$: if (
		$devActiveHistoryId &&
		$devActiveHistoryId !== lastLoadedConvId &&
		$devActiveHistoryId !== currentConvId
	) {
		loadSavedConversation($devActiveHistoryId);
	}

	$: if ($devNewSessionTrigger > lastNewTrigger) {
		lastNewTrigger = $devNewSessionTrigger;
		openBlankSessionView();
	}

	function openBlankSessionView() {
		const pendingCwd = get(devPendingNewCwd);
		if (pendingCwd !== null) {
			devPendingNewCwd.set(null);
			const normalized = (pendingCwd || '').trim();
			if (normalized !== cwd) {
				cwd = normalized;
				if (typeof localStorage !== 'undefined') {
					localStorage.setItem(CWD_STORAGE_KEY, cwd);
				}
				if (normalized) {
					pushRecentDir(normalized);
				}
				selectedDiffFile = '';
				selectedDiffText = '';
				previewFile = null;
				void Promise.all([refreshGit(), refreshProjectContext()]);
			}
		}
		currentConvId = null;
		lastLoadedConvId = null;
		sessionId = null;
		messages = [];
		isStreaming = false;
		activeRunId = null;
		abortController = null;
		attachedFiles = [];
		attachedMedia = [];
		pastedSnippets = [];
		queuedPrompt = null;
		userScrolledUp = false;
		hasUnreadBelow = false;
		lastScrollTop = 0;
		mascotMood = 'idle';
	}

	async function loadSavedConversation(convId: string) {
		const inMemory = get(devLiveSessions)[convId];
		if (inMemory) {
			currentConvId = inMemory.convId;
			lastLoadedConvId = inMemory.convId;
			const nextCwd = inMemory.cwd || '';
			if (nextCwd !== cwd) {
				cwd = nextCwd;
				void Promise.all([refreshGit(), refreshProjectContext()]);
			} else {
				void refreshGit();
			}
			extraDirs = [...inMemory.extraDirs];
			sessionId = inMemory.sessionId;
			messages = inMemory.messages;
			isStreaming = inMemory.isStreaming;
			activeRunId = inMemory.activeRunId;
			abortController = inMemory.abortController;
			queuedPrompt = inMemory.queuedPrompt;
			turnStartedAt = inMemory.turnStartedAt;
			await scrollToBottom(true);
			return;
		}

		try {
			const rec = await getDevHistoryItem(localStorage.token || '', convId);
			currentConvId = rec.id;
			lastLoadedConvId = rec.id;
			const nextCwd = rec.cwd || '';
			if (nextCwd !== cwd) {
				cwd = nextCwd;
				await Promise.all([refreshGit(), refreshProjectContext()]);
			} else {
				await refreshGit();
			}
			sessionId = rec.session_id || null;
			const loadedMessages = Array.isArray(rec.messages) ? rec.messages : [];
			messages = loadedMessages;
			isStreaming = false;
			activeRunId = null;
			abortController = null;
			queuedPrompt = null;
			devLiveSessions.update((map) => ({
				...map,
				[rec.id]: {
					convId: rec.id,
					title: rec.title || 'Sessão Minerva Dev',
					cwd: nextCwd,
					extraDirs: [...extraDirs],
					sessionId: rec.session_id || null,
					permissionMode,
					effort,
					model: rec.model || activeModel || '',
					modelName: activeModelName,
					messages: loadedMessages,
					isStreaming: false,
					activeRunId: null,
					abortController: null,
					queuedPrompt: null,
					turnStartedAt: 0,
					updatedAt: rec.updated_at || Date.now() / 1000
				}
			}));
			await scrollToBottom(true);
		} catch (err: any) {
			toast.error(err?.message || 'Não foi possível abrir esta conversa Dev.');
		}
	}

	async function persistCurrentConversation() {
		if (!currentConvId) return;
		await persistDevLiveSession(localStorage.token || '', currentConvId, true);
	}

	function syncActiveSessionModel(modelId: string, modelName: string) {
		if (!currentConvId) return;
		const existing = get(devLiveSessions)[currentConvId];
		if (!existing) return;
		updateDevLiveSession(currentConvId, (s) => ({
			...s,
			model: modelId,
			modelName,
			updatedAt: Date.now() / 1000
		}));
		if (!existing.isStreaming) {
			void persistDevLiveSession(localStorage.token || '', currentConvId, false);
		}
	}

	async function selectMode(modeId: string) {
		try {
			const res = await setDevMode(localStorage.token || '', { mode: modeId });
			activeMode = res.mode;
			activeModel = res.model;
			activeModelName = res.model_name;
			syncActiveSessionModel(res.model, res.model_name);
			toast.success(res.message);
		} catch (err: any) {
			toast.error(err?.message || 'Falha ao trocar perfil.');
		}
	}

	async function selectManualModel(modelId: string) {
		try {
			const res = await setDevMode(localStorage.token || '', { model: modelId });
			activeMode = res.mode;
			activeModel = res.model;
			activeModelName = res.model_name;
			syncActiveSessionModel(res.model, res.model_name);
			toast.success(res.message);
		} catch (err: any) {
			toast.error(err?.message || 'Falha ao trocar modelo.');
		}
	}

	function detectFileMediaKind(file: File): 'image' | 'video' | 'audio' | null {
		const mime = (file.type || '').toLowerCase();
		const name = (file.name || '').toLowerCase();
		if (mime.startsWith('image/') || /\.(png|jpe?g|webp|gif|bmp)$/.test(name)) return 'image';
		if (mime.startsWith('video/') || /\.(mp4|webm|mov|mkv|avi|m4v)$/.test(name)) return 'video';
		if (mime.startsWith('audio/') || /\.(mp3|wav|ogg|flac|m4a|aac|opus)$/.test(name)) return 'audio';
		return null;
	}

	async function handleUploadMedia(files: File[]) {
		if (!files || files.length === 0) return;
		const token = localStorage.token || '';
		uploadingMedia = true;
		try {
			for (const file of files) {
				const kind = detectFileMediaKind(file);
				if (!kind) {
					toast.warning(`Formato não suportado para "${file.name}". Use imagem, vídeo ou áudio.`);
					continue;
				}
				const uploaded = await uploadDevMedia(token, file);
				attachedMedia = [...attachedMedia, uploaded];
			}
		} catch (err: any) {
			toast.error(err?.message || 'Falha ao enviar mídia.');
		} finally {
			uploadingMedia = false;
		}
	}

	type TodoItem = {
		content: string;
		status: 'pending' | 'in_progress' | 'completed';
		activeForm?: string;
	};

	function extractMessageTodos(msg: DevMessage): TodoItem[] {
		const tools = msg.tools || [];
		for (let i = tools.length - 1; i >= 0; i--) {
			const t = tools[i];
			if (t.name === 'TodoWrite' && Array.isArray(t.input?.todos)) {
				return (t.input.todos as any[])
					.filter((item) => item && typeof item.content === 'string')
					.map((item) => ({
						content: String(item.content),
						status:
							item.status === 'completed' || item.status === 'in_progress'
								? item.status
								: 'pending',
						activeForm: typeof item.activeForm === 'string' ? item.activeForm : undefined
					}));
			}
		}
		return [];
	}

	function formatElapsed(sec: number): string {
		const total = Math.max(0, Math.floor(sec));
		if (total < 60) {
			return `${sec < 10 ? sec.toFixed(1) : total} s`;
		}
		const mins = Math.floor(total / 60);
		const rem = total % 60;
		return `${mins} min ${rem} s`;
	}

	function resolveGroupTools(msg: DevMessage, toolIds: string[]): ToolCallItem[] {
		const byId = new Map((msg.tools || []).map((t) => [t.id, t]));
		return toolIds.map((id) => byId.get(id)).filter((t): t is ToolCallItem => Boolean(t));
	}

	function pushRecentDir(path: string) {
		const trimmed = (path || '').trim();
		if (!trimmed) return;
		const next = [trimmed, ...recentDirs.filter((d) => d !== trimmed)].slice(0, 6);
		recentDirs = next;
		if (typeof localStorage !== 'undefined') {
			localStorage.setItem(RECENT_DIRS_STORAGE_KEY, JSON.stringify(next));
		}
	}

	async function pickNativeDirectory(mode: 'cwd' | 'extra' = 'cwd') {
		if (pickingDir) return;
		pickingDir = true;
		try {
			const res = await pickDevDirectory(localStorage.token || '', {
				start_dir: cwd || undefined,
				title:
					mode === 'extra'
						? 'Selecionar pasta adicional para Minerva Dev'
						: 'Selecionar pasta do projeto para Minerva Dev'
			});
			if (!res.cancelled && res.path) {
				await applyDirectoryChoice(res.path, mode);
			}
		} catch (err: any) {
			toast.error(err?.message || 'Não foi possível abrir o seletor de pastas do dispositivo.');
		} finally {
			pickingDir = false;
		}
	}

	async function applyDirectoryChoice(path: string, mode: 'cwd' | 'extra' = 'cwd') {
		const cleanPath = (path || '').trim();
		if (!cleanPath) return;
		if (mode === 'extra') {
			if (cleanPath !== cwd && !extraDirs.includes(cleanPath)) {
				extraDirs = [...extraDirs, cleanPath];
				toast.success(`Pasta extra adicionada: ${cleanPath.split('/').pop() || cleanPath}`);
			}
			return;
		}
		cwd = cleanPath;
		pushRecentDir(cleanPath);
		if (typeof localStorage !== 'undefined') {
			localStorage.setItem(CWD_STORAGE_KEY, cwd);
		}
		sessionId = null;
		selectedDiffFile = '';
		selectedDiffText = '';
		previewFile = null;
		attachedFiles = [];
		toast.success(`Projeto ativo: ${cleanPath}`);
		await Promise.all([refreshGit(), refreshProjectContext()]);
	}

	async function clearCwd() {
		cwd = '';
		if (typeof localStorage !== 'undefined') {
			localStorage.setItem(CWD_STORAGE_KEY, '');
		}
		sessionId = null;
		selectedDiffFile = '';
		selectedDiffText = '';
		previewFile = null;
		attachedFiles = [];
		toast.success('Pasta removida (Sem pasta).');
		await Promise.all([refreshGit(), refreshProjectContext()]);
	}

	async function openSessionsPicker() {
		try {
			const res = await listDevSessions(localStorage.token || '', cwd);
			recentSessions = res.sessions;
			showSessionsModal = true;
		} catch {
			toast.error('Erro ao buscar sessões recentes.');
		}
	}

	function resumeSession(id: string) {
		sessionId = id;
		showSessionsModal = false;
		toast.success(`Sessão ${id.slice(0, 8)} retomada.`);
	}

	function startNewSession() {
		const hadRunning = isStreaming;
		devActiveHistoryId.set(null);
		openBlankSessionView();
		toast.success(
			hadRunning
				? 'Nova conversa aberta (a sessão anterior segue trabalhando em paralelo).'
				: 'Nova sessão iniciada.'
		);
	}

	function pushSystemCard(card: NonNullable<DevMessage['card']>) {
		const cardMsg: DevMessage = {
			id: crypto.randomUUID(),
			role: 'system_card',
			content: '',
			tools: [],
			phase: '',
			streaming: false,
			card
		};
		messages = [...messages, cardMsg];
		if (currentConvId) {
			updateDevLiveSession(currentConvId, (s) => ({
				...s,
				messages: [...s.messages, cardMsg]
			}));
		}
		scrollToBottom(true);
	}

	function exportMarkdown() {
		const lines = [`# Sessão Minerva Dev — ${folderName}`, '', `Workspace: \`${cwd}\``, ''];
		for (const m of messages) {
			if (m.role === 'user') {
				lines.push(`## Usuário`, '', m.content, '');
			} else if (m.role === 'assistant') {
				lines.push(`## Minerva Dev`, '', m.content, '');
			}
		}
		const blob = new Blob([lines.join('\n')], { type: 'text/markdown;charset=utf-8' });
		const url = URL.createObjectURL(blob);
		const a = document.createElement('a');
		a.href = url;
		a.download = `minerva-dev-${folderName.replace(/[^a-z0-9_-]/gi, '-')}.md`;
		a.click();
		URL.revokeObjectURL(url);
		toast.success('Conversa exportada em Markdown.');
	}

	async function handleSlashCommand(name: string, raw: string) {
		const arg = raw.slice(raw.indexOf(' ') + 1).trim();
		const hasArg = raw.includes(' ') && arg.length > 0;

		if (name === '/nova') {
			startNewSession();
			return;
		}
		if (name === '/exportar') {
			if (messages.length === 0) {
				toast.info('Nenhuma mensagem para exportar ainda.');
				return;
			}
			exportMarkdown();
			return;
		}
		if (name === '/pasta' || name === '/sem-pasta' || name === '/pc' || name === '/cwd') {
			const low = arg.toLowerCase();
			if (
				name === '/sem-pasta' ||
				name === '/pc' ||
				low === 'nenhuma' ||
				low === 'limpar' ||
				low === 'pc' ||
				low === 'sem-pasta' ||
				low === 'none'
			) {
				await clearCwd();
			} else if (!hasArg || low === 'escolher') {
				await pickNativeDirectory('cwd');
			} else {
				await applyDirectoryChoice(arg, 'cwd');
			}
			return;
		}
		if (name === '/add-dir') {
			await pickNativeDirectory('extra');
			return;
		}
		if (name === '/status') {
			const permLabels: Record<PermissionMode, string> = {
				plan: 'Planejar (somente leitura)',
				acceptEdits: 'Auto-edição',
				bypassPermissions: 'Acesso total (controle total do PC)'
			};
			pushSystemCard({
				kind: 'status',
				title: 'Diagnóstico da Minerva Dev',
				subtitle: cwd || 'Sem pasta',
				meta: {
					'Motor FCC': fccOnline ? 'Online (127.0.0.1:8082)' : 'Offline',
					'Modelo ativo': activeModelName || '—',
					'Perfil': activeModeObj?.label || 'Manual',
					'Permissão': permLabels[permissionMode],
					'Escopo': cwd || 'Sem pasta',
					'Provedores': `${providers.length} ativos`,
					'Git Branch': gitIsRepo ? `${gitBranch} (${gitFiles.length} alt.)` : 'Sem Git'
				}
			});
			return;
		}
		if (name === '/memoria') {
			const mfiles = projectInfo?.memory_files || [];
			if (mfiles.length === 0) {
				pushSystemCard({
					kind: 'memory',
					title: cwd ? 'Memória do Projeto' : 'Memória do Sistema',
					subtitle: cwd || 'Sem pasta',
					body: 'Nenhum arquivo `MINERVA.md`, `CLAUDE.md`, `AGENTS.md` ou perfil do sistema encontrado.'
				});
			} else {
				const md = mfiles
					.map((f) => `### \`${f.name}\` (${f.lines} linhas)\n\n${f.preview.slice(0, 420)}${f.preview.length > 420 ? '\n…' : ''}`)
					.join('\n\n---\n\n');
				pushSystemCard({
					kind: 'memory',
					title: `${cwd ? 'Memória do Projeto' : 'Memória do Sistema'} (${mfiles.length} ${mfiles.length === 1 ? 'arquivo' : 'arquivos'})`,
					subtitle: cwd || 'Sem pasta',
					body: md
				});
			}
			return;
		}
		if (name === '/ajuda') {
			const md = SLASH_COMMANDS.map((c) => `- \`${c.name}${c.args ? ' ' + c.args : ''}\` — ${c.description}`).join('\n');
			pushSystemCard({
				kind: 'help',
				title: 'Comandos e Atalhos da Minerva Dev',
				subtitle: 'Shift+Tab troca permissão · @ anexa arquivo · Ctrl+\\ alterna painel · Esc interrompe',
				body: md
			});
			return;
		}
		if (name === '/perfil') {
			if (hasArg) {
				const normalized = arg.toLowerCase().replace('á', 'a').replace('í', 'i');
				await selectMode(normalized);
			} else {
				const order = ['harmonia', 'sabia', 'impeto'];
				const next = order[(order.indexOf(activeMode || 'sabia') + 1) % order.length];
				await selectMode(next);
			}
			return;
		}
		if (name === '/modo') {
			const low = arg.toLowerCase();
			if (low.includes('plan')) permissionMode = 'plan';
			else if (low.includes('edit') || low.includes('auto')) permissionMode = 'acceptEdits';
			else if (low.includes('livr') || low.includes('total') || low.includes('bypass'))
				permissionMode = 'bypassPermissions';
			else {
				cyclePermissionMode();
				return;
			}
			const labels: Record<PermissionMode, string> = {
				plan: 'Planejar (somente leitura)',
				acceptEdits: 'Auto-edição',
				bypassPermissions: 'Acesso total (controle total do PC)'
			};
			toast.success(`Modo de permissão alterado para: ${labels[permissionMode]}`);
			return;
		}
		if (name === '/esforco') {
			const low = arg.toLowerCase();
			if (!hasArg) {
				const order: EffortLevel[] = ['', 'low', 'medium', 'high'];
				effort = order[(order.indexOf(effort) + 1) % order.length];
			} else if (low.startsWith('b') || low === 'low') effort = 'low';
			else if (low.startsWith('m')) effort = 'medium';
			else if (low.startsWith('a') || low === 'high') effort = 'high';
			else effort = '';
			const labels: Record<EffortLevel, string> = {
				'': 'Padrão',
				low: 'Baixo',
				medium: 'Médio',
				high: 'Alto'
			};
			toast.success(`Esforço ajustado: ${labels[effort]}`);
			return;
		}
		if (name === '/paralela') {
			if (!hasArg) {
				toast.info('Uso: /paralela <sua pergunta rápida>');
				return;
			}
			const toastId = toast.loading('Consultando pergunta paralela…');
			try {
				const res = await askDevSideQuestion(localStorage.token || '', {
					question: arg,
					model: activeModel || null
				});
				toast.dismiss(toastId);
				pushSystemCard({
					kind: 'side_question',
					title: `Pergunta paralela: ${arg}`,
					subtitle: `Respondida fora do contexto principal via ${res.model_name}`,
					body: res.answer
				});
			} catch (err: any) {
				toast.dismiss(toastId);
				toast.error(err?.message || 'Erro na pergunta paralela.');
			}
			return;
		}
		if (name === '/planejar') {
			permissionMode = 'plan';
			if (hasArg) {
				await sendPrompt(arg);
			} else {
				toast.success('Modo Planejar (somente leitura) ativado.');
			}
			return;
		}
		if (name === '/revisar') {
			const prompt = hasArg
				? `Revise cuidadosamente as alterações e o código em \`${arg}\`, apontando bugs, riscos de regressão e melhorias concretas.`
				: gitIsRepo
					? 'Execute git status e git diff e faça uma revisão crítica detalhada das alterações locais, destacando bugs, riscos e pontos de melhoria.'
					: 'Peça ao Mestre qual arquivo ou pasta deseja revisar ou inspecione o contexto recente para apontar bugs, riscos e melhorias.';
			await sendPrompt(prompt);
			return;
		}
		if (name === '/compactar') {
			if (messages.filter((m) => m.role !== 'system_card').length === 0) {
				toast.info('Ainda não há mensagens nesta sessão para compactar.');
				return;
			}
			await sendPrompt(
				'Faça um resumo técnico conciso de tudo que foi descoberto, alterado e decidido até aqui nesta sessão para compactarmos o contexto e seguir de forma enxuta.'
			);
		}
	}

	function toggleToolExpand(msgId: string, toolId: string) {
		const mapFn = (m: DevMessage) =>
			m.id !== msgId
				? m
				: {
						...m,
						tools: m.tools.map((t) => (t.id === toolId ? { ...t, expanded: !t.expanded } : t))
					};
		messages = messages.map(mapFn);
		if (currentConvId) {
			updateDevLiveSession(currentConvId, (s) => ({
				...s,
				messages: s.messages.map(mapFn)
			}));
		}
	}

	function toggleThinkingExpand(msgId: string) {
		const mapFn = (m: DevMessage) =>
			m.id !== msgId ? m : { ...m, thinkingExpanded: !m.thinkingExpanded };
		messages = messages.map(mapFn);
		if (currentConvId) {
			updateDevLiveSession(currentConvId, (s) => ({
				...s,
				messages: s.messages.map(mapFn)
			}));
		}
	}

	async function copyText(txt: string, label = 'Copiado!') {
		try {
			await navigator.clipboard.writeText(txt);
			toast.success(label);
		} catch {
			toast.error('Não foi possível copiar.');
		}
	}

	function setSessionQueue(val: string | null) {
		queuedPrompt = val;
		if (currentConvId) {
			updateDevLiveSession(currentConvId, (s) => ({ ...s, queuedPrompt: val }));
		}
	}

	async function stopGeneration() {
		const targetId = currentConvId;
		setSessionQueue(null);
		if (abortController) {
			abortController.abort();
		}
		if (activeRunId) {
			await stopDevRun(localStorage.token || '', activeRunId).catch(() => {});
		}
		if (targetId) {
			updateDevLiveSession(targetId, (s) => ({
				...s,
				queuedPrompt: null
			}));
		}
	}

	async function sendPrompt(overrideText?: string, targetConvIdOverride?: string) {
		const isForegroundCall = !targetConvIdOverride || targetConvIdOverride === currentConvId;
		const existingSession = targetConvIdOverride
			? get(devLiveSessions)[targetConvIdOverride]
			: currentConvId
				? get(devLiveSessions)[currentConvId]
				: undefined;

		if (existingSession?.isStreaming) return;

		const rawText = (overrideText ?? promptText).trim();
		const filesSnapshot = isForegroundCall ? [...attachedFiles] : [];
		const mediaSnapshot = isForegroundCall ? [...attachedMedia] : [];
		const snippetsSnapshot = isForegroundCall ? [...pastedSnippets] : [];
		if (
			!rawText &&
			filesSnapshot.length === 0 &&
			mediaSnapshot.length === 0 &&
			snippetsSnapshot.length === 0
		) {
			return;
		}

		if (!overrideText && isForegroundCall) promptText = '';
		if (isForegroundCall) {
			attachedFiles = [];
			attachedMedia = [];
			pastedSnippets = [];
		}

		let targetConvId = targetConvIdOverride || currentConvId;
		if (!targetConvId) {
			targetConvId = crypto.randomUUID().replace(/-/g, '').slice(0, 12);
			currentConvId = targetConvId;
			lastLoadedConvId = targetConvId;
			devActiveHistoryId.set(targetConvId);
		}

		const snippetBlocks = snippetsSnapshot
			.map((s) => `\`\`\`${s.language && s.language !== 'text' ? s.language : ''}\n${s.content.trimEnd()}\n\`\`\``)
			.join('\n\n');
		const baseBody = [snippetBlocks, rawText].filter(Boolean).join('\n\n');

		const promptForModel =
			filesSnapshot.length > 0
				? `Arquivos em foco: ${filesSnapshot.map((f) => `@${f}`).join(', ')}\n\n${baseBody || 'Analise os arquivos citados acima.'}`
				: baseBody;

		const defaultUserText =
			snippetsSnapshot.length > 0
				? ''
				: mediaSnapshot.length > 0
					? 'Analise as mídias anexadas.'
					: 'Analise os arquivos anexados.';

		const userMsg: DevMessage = {
			id: crypto.randomUUID(),
			role: 'user',
			content: rawText || defaultUserText,
			attachments: filesSnapshot,
			media: mediaSnapshot,
			pastedSnippets: snippetsSnapshot,
			tools: [],
			phase: '',
			streaming: false,
			createdAt: Date.now()
		};

		const assistantId = crypto.randomUUID();
		const sessionModel = activeModel || existingSession?.model || '';
		const sessionModelName = activeModelName || existingSession?.modelName || '';
		const assistantMsg: DevMessage = {
			id: assistantId,
			role: 'assistant',
			content: '',
			thinking: '',
			thinkingExpanded: false,
			blocks: [],
			tools: [],
			phase: 'Minerva está analisando…',
			streaming: true,
			modelName: sessionModelName,
			createdAt: Date.now()
		};

		const sessionAbort = new AbortController();
		const startedAt = Date.now();
		if (isForegroundCall) {
			userScrolledUp = false;
		}
		const baseMessages = existingSession ? existingSession.messages : messages;
		const isFirstUserMessage = baseMessages.filter((m) => m.role === 'user').length === 0;
		const nextMessages = [...baseMessages, userMsg, assistantMsg];
		const firstUserText =
			nextMessages.find((m) => m.role === 'user')?.content || 'Sessão Minerva Dev';
		const computedTitle =
			existingSession?.title ||
			synthesizeDevTitle(firstUserText) ||
			'Sessão Minerva Dev';

		const sessionSnapshot: DevLiveSession = {
			convId: targetConvId,
			title: computedTitle,
			cwd: existingSession ? existingSession.cwd : cwd,
			extraDirs: existingSession ? [...existingSession.extraDirs] : [...extraDirs],
			sessionId: existingSession ? existingSession.sessionId : sessionId,
			permissionMode: existingSession ? existingSession.permissionMode : permissionMode,
			effort: existingSession ? existingSession.effort : effort,
			model: sessionModel,
			modelName: sessionModelName,
			messages: nextMessages,
			isStreaming: true,
			activeRunId: null,
			abortController: sessionAbort,
			queuedPrompt: existingSession?.queuedPrompt ?? null,
			turnStartedAt: startedAt,
			updatedAt: Date.now() / 1000
		};

		devLiveSessions.update((map) => ({
			...map,
			[targetConvId!]: sessionSnapshot
		}));

		// Salva IMEDIATAMENTE ao enviar a primeira mensagem para já aparecer na barra lateral
		const token = localStorage.token || '';
		void persistDevLiveSession(token, targetConvId, true);
		if (isFirstUserMessage) {
			void refreshDynamicDevTitle(
				token,
				targetConvId,
				firstUserText,
				sessionSnapshot.model || null
			);
		}

		if (currentConvId === targetConvId) {
			await scrollToBottom(true);
		}

		const updateAssistant = (updater: (m: DevMessage) => DevMessage) => {
			updateDevLiveSession(targetConvId!, (s) => ({
				...s,
				updatedAt: Date.now() / 1000,
				messages: s.messages.map((m) => (m.id === assistantId ? updater(m) : m))
			}));
		};

		let hadError = false;
		let wasAborted = false;

		try {
			await streamDevChat(
				token,
				{
					prompt: promptForModel,
					cwd: sessionSnapshot.cwd,
					session_id: sessionSnapshot.sessionId,
					permission_mode: sessionSnapshot.permissionMode,
					model: sessionSnapshot.model || null,
					effort: sessionSnapshot.effort || null,
					extra_dirs: sessionSnapshot.extraDirs,
					media: mediaSnapshot
				},
				{
					onRun: ({ run_id }) => {
						updateDevLiveSession(targetConvId!, (s) => ({
							...s,
							activeRunId: run_id
						}));
					},
					onInit: ({ session_id }) => {
						if (session_id) {
							updateDevLiveSession(targetConvId!, (s) => ({
								...s,
								sessionId: session_id
							}));
							void persistDevLiveSession(token, targetConvId!, false);
						}
					},
					onThinking: ({ text }) => {
						updateAssistant((m) => ({
							...m,
							thinking: (m.thinking || '') + (text || ''),
							phase: 'Raciocinando…'
						}));
						notifyFeedUpdated(targetConvId);
					},
					onText: ({ text: delta }) => {
						updateAssistant((m) => {
							const blocks: DevAssistantBlock[] = [...(m.blocks || [])];
							const last = blocks[blocks.length - 1];
							if (last && last.type === 'text') {
								blocks[blocks.length - 1] = { type: 'text', text: last.text + delta };
							} else {
								blocks.push({ type: 'text', text: delta });
							}
							return {
								...m,
								content: m.content + delta,
								blocks,
								phase: 'Respondendo…'
							};
						});
						notifyFeedUpdated(targetConvId);
					},
					onToolUse: ({ name, label, icon, summary, input }) => {
						updateAssistant((m) => {
							let nextContent = m.content;
							if (nextContent && !nextContent.endsWith('\n\n')) {
								nextContent += nextContent.endsWith('\n') ? '\n' : '\n\n';
							}
							const newToolId = crypto.randomUUID();
							const newTool: ToolCallItem = {
								id: newToolId,
								name,
								label,
								icon,
								summary,
								input,
								done: false,
								expanded: name === 'TodoWrite',
								startedAt: Date.now()
							};
							const blocks: DevAssistantBlock[] = [...(m.blocks || [])];
							const last = blocks[blocks.length - 1];
							if (last && last.type === 'tool_group') {
								blocks[blocks.length - 1] = {
									type: 'tool_group',
									toolIds: [...last.toolIds, newToolId]
								};
							} else {
								blocks.push({ type: 'tool_group', toolIds: [newToolId] });
							}
							return {
								...m,
								content: nextContent,
								blocks,
								phase: `${label}${summary ? ` · ${summary.slice(0, 42)}` : '…'}`,
								tools: [...m.tools, newTool]
							};
						});
						notifyFeedUpdated(targetConvId);
					},
					onToolResult: ({ text: resText, is_error, images }) => {
						updateAssistant((m) => {
							const tools = [...m.tools];
							if (tools.length > 0) {
								const last = { ...tools[tools.length - 1] };
								last.done = true;
								last.isError = is_error;
								last.result = resText;
								if (images && images.length > 0) {
									last.images = images;
								}
								last.finishedAt = Date.now();
								if (is_error) last.expanded = true;
								tools[tools.length - 1] = last;
							}
							return { ...m, tools, phase: 'Avaliando resultado…' };
						});
						void persistDevLiveSession(token, targetConvId!, false);
						notifyFeedUpdated(targetConvId);
					},
					onResult: ({ session_id, text: finalText, is_error, duration_ms }) => {
						if (session_id) {
							updateDevLiveSession(targetConvId!, (s) => ({
								...s,
								sessionId: session_id
							}));
						}
						if (is_error) hadError = true;
						updateAssistant((m) => {
							const mergedContent = (m.content || finalText || '').trim();
							const blocks: DevAssistantBlock[] = [...(m.blocks || [])];
							if (mergedContent && !blocks.some((b) => b.type === 'text' && b.text.trim())) {
								blocks.push({ type: 'text', text: mergedContent });
							}
							return {
								...m,
								content: mergedContent,
								blocks,
								durationMs: duration_ms ?? Date.now() - startedAt,
								isError: is_error,
								streaming: false,
								phase: ''
							};
						});
					},
					onError: ({ message }) => {
						hadError = true;
						updateAssistant((m) => {
							const nextContent = m.content || `**Erro:** ${message}`;
							const blocks: DevAssistantBlock[] = [...(m.blocks || [])];
							if (!m.content) {
								blocks.push({ type: 'text', text: nextContent });
							}
							return {
								...m,
								content: nextContent,
								blocks,
								isError: true,
								streaming: false,
								phase: ''
							};
						});
					},
					onDone: () => {
						updateAssistant((m) => ({
							...m,
							durationMs: m.durationMs ?? Date.now() - startedAt,
							streaming: false,
							phase: ''
						}));
						if (currentConvId === targetConvId) {
							void refreshGit();
						}
					}
				},
				sessionAbort.signal
			);
		} catch (err: any) {
			wasAborted = err?.name === 'AbortError';
			if (!wasAborted) hadError = true;
			updateAssistant((m) => {
				const fallbackText =
					m.content ||
					(wasAborted
						? 'Execução interrompida pelo usuário.'
						: `**Erro:** ${err?.message || 'Falha na requisição.'}`);
				const blocks: DevAssistantBlock[] = [...(m.blocks || [])];
				if (!m.content) {
					blocks.push({ type: 'text', text: fallbackText });
				}
				return {
					...m,
					content: fallbackText,
					blocks,
					isError: !wasAborted,
					streaming: false,
					phase: ''
				};
			});
		} finally {
			const finished = updateDevLiveSession(targetConvId!, (s) => ({
				...s,
				isStreaming: false,
				activeRunId: null,
				abortController: null,
				updatedAt: Date.now() / 1000
			}));
			await persistDevLiveSession(token, targetConvId!, true);

			if (currentConvId === targetConvId) {
				pulseMascotMood(hadError ? 'idle' : 'happy');
				await scrollToBottom(false);
			} else if (finished && !wasAborted) {
				toast.success(`Sessão "${finished.title}" concluiu a tarefa em segundo plano.`);
			}

			const nextQueued = finished?.queuedPrompt;
			if (nextQueued && !wasAborted) {
				updateDevLiveSession(targetConvId!, (s) => ({
					...s,
					queuedPrompt: null
				}));
				await sendPrompt(nextQueued, targetConvId!);
			}
		}
	}
</script>

<svelte:head>
	<title>Minerva Dev · {folderName}</title>
</svelte:head>

<div
	class="flex h-screen max-h-[100dvh] w-full flex-1 min-w-0 flex-col {$showSidebar
		? 'md:max-w-[calc(100%-var(--sidebar-width))]'
		: ''} bg-white dark:bg-[#080d17] text-gray-900 dark:text-gray-100"
>
	<!-- Barra superior limpa integrada ao fundo do Chat Minerva (#080d17) sem linha divisória -->
	<header
		class="flex h-11 shrink-0 items-center justify-between gap-2 bg-white/90 dark:bg-[#080d17]/95 backdrop-blur-sm px-3"
	>
		<div class="flex items-center gap-2 min-w-0">
			{#if !$showSidebar}
				<button
					type="button"
					class="flex size-7 items-center justify-center rounded-lg text-gray-500 hover:bg-gray-100 dark:hover:bg-slate-800 hover:text-gray-900 dark:hover:text-slate-100 transition"
					aria-label="Abrir barra lateral"
					on:click={() => showSidebar.set(true)}
				>
					<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" class="size-4">
						<path fill-rule="evenodd" d="M2 4.75A.75.75 0 0 1 2.75 4h14.5a.75.75 0 0 1 0 1.5H2.75A.75.75 0 0 1 2 4.75Zm0 10.5a.75.75 0 0 1 .75-.75h14.5a.75.75 0 0 1 0 1.5H2.75a.75.75 0 0 1-.75-.75ZM2 10a.75.75 0 0 1 .75-.75h7.5a.75.75 0 0 1 0 1.5h-7.5A.75.75 0 0 1 2 10Z" clip-rule="evenodd" />
					</svg>
				</button>
			{/if}

			<div class="flex items-center gap-2 shrink-0">
				<span class="font-semibold text-[13px] tracking-tight text-gray-800 dark:text-slate-100">Minerva Dev</span>
			</div>

			{#if messages.length > 0}
				<span class="text-gray-300 dark:text-slate-700">/</span>
				<button
					type="button"
					class="inline-flex items-center gap-1.5 rounded-lg px-2 py-0.5 text-xs text-gray-500 dark:text-slate-400 hover:bg-gray-100 dark:hover:bg-slate-800/80 hover:text-gray-900 dark:hover:text-slate-100 transition max-w-[220px]"
					title={cwd || 'Sem pasta'}
					on:click={() => pickNativeDirectory('cwd')}
				>
					<DevToolIcon
						name={cwd ? 'folder' : 'folder-off'}
						className="size-3.5 {cwd ? 'text-sky-400/90' : 'text-gray-400 dark:text-slate-400'} shrink-0"
					/>
					<span class="truncate">{folderName}</span>
				</button>
			{/if}
		</div>

		<!-- Ícones de ação minimalistas à direita (estilo topbar do Claude Code Desktop) -->
		<div class="flex items-center gap-1 shrink-0">
			{#if backgroundRunningSessions.length > 0}
				<button
					type="button"
					class="inline-flex items-center gap-1.5 rounded-lg bg-sky-500/12 px-2.5 py-1 text-xs font-medium text-sky-600 dark:text-sky-300 hover:bg-sky-500/20 transition"
					title={`Alternar para: ${backgroundRunningSessions[0].title}`}
					on:click={() => {
						devActiveHistoryId.set(backgroundRunningSessions[0].convId);
					}}
				>
					<span class="size-2 rounded-full bg-sky-400 animate-pulse"></span>
					<span>
						{backgroundRunningSessions.length}
						{backgroundRunningSessions.length === 1 ? 'em paralelo' : 'em paralelo'}
					</span>
				</button>
			{/if}

			<button
				type="button"
				class="inline-flex items-center gap-1.5 rounded-lg px-2 py-1 text-xs text-gray-500 dark:text-slate-400 hover:bg-gray-100 dark:hover:bg-slate-800/80 hover:text-gray-900 dark:hover:text-slate-100 transition"
				title="Retomar sessão recente do CLI"
				on:click={openSessionsPicker}
			>
				<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" class="size-3.5">
					<circle cx="10" cy="10" r="6.75" />
					<path stroke-linecap="round" stroke-linejoin="round" d="M10 6.5V10l2.5 1.5" />
				</svg>
				<span class="hidden sm:inline">Sessões</span>
			</button>

			<button
				type="button"
				class="inline-flex items-center gap-1.5 rounded-lg px-2 py-1 text-xs text-gray-500 dark:text-slate-400 hover:bg-gray-100 dark:hover:bg-slate-800/80 hover:text-gray-900 dark:hover:text-slate-100 transition"
				title="Iniciar nova sessão"
				on:click={startNewSession}
			>
				<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" class="size-3.5">
					<path d="M10.75 4.75a.75.75 0 0 0-1.5 0v4.5h-4.5a.75.75 0 0 0 0 1.5h4.5v4.5a.75.75 0 0 0 1.5 0v-4.5h4.5a.75.75 0 0 0 0-1.5h-4.5v-4.5Z" />
				</svg>
				<span class="hidden sm:inline">Nova</span>
			</button>

			<button
				type="button"
				class="inline-flex items-center gap-1.5 rounded-lg px-2 py-1 text-xs font-medium transition {showInspector
					? 'bg-sky-500/12 text-sky-600 dark:text-sky-400'
					: 'text-gray-500 dark:text-slate-400 hover:bg-gray-100 dark:hover:bg-slate-800/80 hover:text-gray-900 dark:hover:text-slate-100'}"
				title="Alternar painel lateral (Ctrl+\)"
				on:click={toggleInspectorPanel}
			>
				<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" class="size-3.5">
					<rect x="2.75" y="3.75" width="14.5" height="12.5" rx="2" />
					<path d="M12.25 3.75v12.5" />
				</svg>
				<span class="hidden sm:inline">Painel</span>
				{#if gitFiles.length > 0}
					<span class="rounded-full bg-sky-500/20 px-1.5 text-[10px] font-semibold tabular-nums">
						{gitFiles.length}
					</span>
				{/if}
			</button>
		</div>
	</header>

	<!-- Corpo dividido: Palco/Conversa + Inspetor Lateral -->
	<div class="relative flex flex-1 min-h-0 overflow-hidden">
		<!-- Coluna Principal -->
		<div class="flex flex-1 min-w-0 flex-col">
			{#if messages.length === 0}
				<!-- START STAGE CENTRALIZADO (calmo e limpo como o epitaxy-start-card do Claude Code Desktop) -->
				<div class="flex flex-1 flex-col items-center justify-center overflow-y-auto px-5 py-8">
					<div class="w-full max-w-[740px]">
						<!-- Cabeçalho editorial minimalista -->
						<div class="mb-6 space-y-1.5 pr-20">
							<h1 class="text-2xl sm:text-[26px] font-medium tracking-tight text-gray-900 dark:text-slate-50">
								{#if cwd}
									{greeting}, o que vamos criar em <span class="text-sky-600 dark:text-sky-400">{folderName}</span>?
								{:else}
									{greeting}, o que vamos fazer no seu <span class="text-sky-600 dark:text-sky-400">PC</span>?
								{/if}
							</h1>
							<div class="flex flex-wrap items-center gap-x-2 gap-y-1 text-[12.5px] leading-5 text-gray-500 dark:text-slate-400">
								{#if !loadingStatus}
									<span class="inline-flex items-center gap-1.5">
										<span class="size-1.5 rounded-full {activeModeObj ? 'bg-sky-400' : 'bg-violet-400'}"></span>
										<span>{activeModeObj ? activeModeObj.label : 'Manual'}</span>
									</span>
									{#if activeModelName}
										<span class="text-gray-300 dark:text-slate-700" aria-hidden="true">·</span>
										<span class="font-medium text-gray-700 dark:text-slate-300">{activeModelName}</span>
									{/if}
									{#if !cwd}
										<span class="text-gray-300 dark:text-slate-700" aria-hidden="true">·</span>
										<span class="text-gray-500 dark:text-slate-400">Sem pasta</span>
									{:else if projectInfo?.stack && projectInfo.stack.length > 0}
										<span class="text-gray-300 dark:text-slate-700" aria-hidden="true">·</span>
										<span>{projectInfo.stack.slice(0, 3).join(', ')}</span>
									{/if}
									{#if projectInfo?.memory_files && projectInfo.memory_files.length > 0}
										<span class="text-gray-300 dark:text-slate-700" aria-hidden="true">·</span>
										<button
											type="button"
											class="inline-flex items-center text-sky-600 dark:text-sky-400 hover:underline underline-offset-2"
											title={projectInfo.memory_files[0].name}
											on:click={() => handleSlashCommand('/memoria', '/memoria')}
										>
											{projectInfo.memory_files[0].name === 'minerva_system_profile.md'
												? 'Perfil do sistema'
												: projectInfo.memory_files[0].name}
										</button>
									{/if}
									{#if !claudeInstalled}
										<span class="text-amber-400 font-medium">· CLI Claude ausente</span>
									{/if}
								{:else}
									<span>Conectando ao motor Minerva Dev…</span>
								{/if}
							</div>
						</div>

						<!-- Composer central com a Coruja da Minerva empoleirada na borda -->
						<DevComposer
							bind:this={composerRef}
							bind:value={promptText}
							isStartStage={true}
							{isStreaming}
							mascotState={resolvedMascotState}
							{modes}
							{models}
							{activeMode}
							{activeModel}
							{activeModelName}
							{permissionMode}
							{effort}
							{estTokens}
							{attachedFiles}
							{attachedMedia}
							{pastedSnippets}
							{uploadingMedia}
							{extraDirs}
							{recentDirs}
							{pickingDir}
							{queuedPrompt}
							{projectFiles}
							{cwd}
							{gitBranch}
							gitDirtyCount={gitFiles.length}
							{fccOnline}
							on:send={(e) => sendPrompt(e.detail)}
							on:copyBranch={() => copyText(gitBranch, 'Branch copiada!')}
							on:queue={(e) => setSessionQueue(e.detail)}
							on:cancelQueue={() => setSessionQueue(null)}
							on:stop={stopGeneration}
							on:selectMode={(e) => selectMode(e.detail)}
							on:selectModel={(e) => selectManualModel(e.detail)}
							on:setPermission={(e) => (permissionMode = e.detail)}
							on:cyclePermission={cyclePermissionMode}
							on:setEffort={(e) => (effort = e.detail)}
							on:pickNativeDir={() => pickNativeDirectory('cwd')}
							on:selectCwd={(e) => applyDirectoryChoice(e.detail, 'cwd')}
							on:clearCwd={clearCwd}
							on:addExtraDir={() => pickNativeDirectory('extra')}
							on:removeExtraDir={(e) => (extraDirs = extraDirs.filter((d) => d !== e.detail))}
							on:addAttachment={(e) => {
								if (!attachedFiles.includes(e.detail)) attachedFiles = [...attachedFiles, e.detail];
							}}
							on:removeAttachment={(e) => (attachedFiles = attachedFiles.filter((f) => f !== e.detail))}
							on:uploadMedia={(e) => handleUploadMedia(e.detail)}
							on:removeMedia={(e) => (attachedMedia = attachedMedia.filter((m) => m.id !== e.detail))}
							on:addPastedSnippet={(e) => (pastedSnippets = [...pastedSnippets, e.detail])}
							on:removePastedSnippet={(e) =>
								(pastedSnippets = pastedSnippets.filter((s) => s.id !== e.detail))}
							on:slashCommand={(e) => handleSlashCommand(e.detail.name, e.detail.raw)}
							on:queryFiles={(e) => handleFileSearch(e.detail)}
							on:compact={() => handleSlashCommand('/compactar', '/compactar')}
						/>

						<!-- Comandos e atalhos interativos (clicáveis e via teclado) -->
						<div class="mt-4 flex flex-wrap items-center justify-between gap-2 px-1 text-[11px] text-gray-400/90 dark:text-slate-500">
							<div class="flex flex-wrap items-center gap-x-2 gap-y-1">
								<button
									type="button"
									class="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 hover:bg-gray-100 dark:hover:bg-slate-800/70 hover:text-gray-800 dark:hover:text-slate-200 transition cursor-pointer"
									title="Abrir menu de comandos slash (/)"
									on:click={() => composerRef?.openSlashMenu()}
								>
									<kbd class="font-mono text-[10.5px] text-gray-500 dark:text-slate-400">/</kbd>
									<span>comandos</span>
								</button>
								<button
									type="button"
									class="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 hover:bg-gray-100 dark:hover:bg-slate-800/70 hover:text-gray-800 dark:hover:text-slate-200 transition cursor-pointer"
									title="Mencionar e anexar arquivo (@)"
									on:click={() => composerRef?.openMentionMenu()}
								>
									<kbd class="font-mono text-[10.5px] text-gray-500 dark:text-slate-400">@</kbd>
									<span>arquivos</span>
								</button>
								<button
									type="button"
									class="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 hover:bg-gray-100 dark:hover:bg-slate-800/70 hover:text-gray-800 dark:hover:text-slate-200 transition cursor-pointer"
									title="Alternar modo de permissão (Shift+Tab)"
									on:click={cyclePermissionMode}
								>
									<kbd class="font-mono text-[10.5px] text-gray-500 dark:text-slate-400">Shift+Tab</kbd>
									<span>permissão</span>
								</button>
								<button
									type="button"
									class="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 hover:bg-gray-100 dark:hover:bg-slate-800/70 hover:text-gray-800 dark:hover:text-slate-200 transition cursor-pointer"
									title="Abrir ou fechar painel lateral (Ctrl+\)"
									on:click={toggleInspectorPanel}
								>
									<kbd class="font-mono text-[10.5px] text-gray-500 dark:text-slate-400">Ctrl+\</kbd>
									<span>painel</span>
								</button>
							</div>
							{#if projectInfo?.recent_commits && projectInfo.recent_commits.length > 0}
								<span class="truncate max-w-xs font-mono text-[10.5px]" title={projectInfo.recent_commits[0].subject}>
									{projectInfo.recent_commits[0].hash} · {projectInfo.recent_commits[0].when}
								</span>
							{/if}
						</div>
					</div>
				</div>
			{:else}
				<!-- TRANSCRIPT ATIVO (estilo Claude Code Desktop) -->
				<div
					bind:this={feedContainer}
					on:scroll={handleFeedScroll}
					on:wheel={handleFeedWheel}
					class="relative flex-1 overflow-y-auto px-4 py-6"
				>
					<div bind:this={feedContentEl} class="mx-auto max-w-3xl space-y-6">
						{#each messages as msg (msg.id)}
							{#if msg.role === 'system_card' && msg.card}
								<DevSystemCard
									id={msg.id}
									card={msg.card}
									on:dismiss={(e) => {
										messages = messages.filter((m) => m.id !== e.detail);
										if (currentConvId) {
											updateDevLiveSession(currentConvId, (s) => ({
												...s,
												messages: s.messages.filter((m) => m.id !== e.detail)
											}));
										}
									}}
									on:copy={(e) => copyText(e.detail)}
								/>
							{:else if msg.role === 'user'}
								{@const hasMarkdownCode = msg.content.includes('```')}
								<div class="group flex flex-col items-end gap-1">
									<div class="max-w-[88%] rounded-2xl border border-gray-200/85 dark:border-white/[0.08] bg-gray-100/90 dark:bg-[#141c2b] px-4 py-2.5 text-[13.5px] leading-relaxed text-gray-900 dark:text-slate-100 shadow-xs">
										{#if msg.attachments && msg.attachments.length > 0}
											<div class="mb-1.5 flex flex-wrap gap-1">
												{#each msg.attachments as af}
													<button
														type="button"
														class="inline-flex items-center gap-1 rounded-md bg-sky-500/15 px-1.5 py-0.5 font-mono text-[10.5px] text-sky-700 dark:text-sky-300 hover:bg-sky-500/25 transition"
														on:click={() => handlePreviewFile(af)}
													>
														@{af}
													</button>
												{/each}
											</div>
										{/if}
										{#if msg.media && msg.media.length > 0}
											<div class="mb-2 flex flex-wrap gap-2">
												{#each msg.media as med (med.id)}
													{#if med.kind === 'image'}
														<button
															type="button"
															class="overflow-hidden rounded-xl border border-white/15 bg-black/20 hover:border-sky-400 transition"
															on:click={() => (lightboxImage = { url: med.url, label: med.name })}
														>
															<img src={med.url} alt={med.name} class="max-h-44 max-w-[240px] object-cover block" />
														</button>
													{:else if med.kind === 'video'}
														<div class="overflow-hidden rounded-xl border border-white/15 bg-black/30 p-1">
															<video controls preload="metadata" src={med.url} class="max-h-56 max-w-xs rounded-lg">
																<track kind="captions" />
															</video>
															<div class="px-1.5 py-0.5 text-[10.5px] text-gray-400 truncate max-w-xs">{med.name}</div>
														</div>
													{:else}
														<div class="flex flex-col gap-1 rounded-xl border border-emerald-500/25 bg-emerald-500/10 px-2.5 py-2">
															<span class="text-[11px] font-medium text-emerald-600 dark:text-emerald-300 truncate max-w-[240px]">♪ {med.name}</span>
															<audio controls preload="metadata" src={med.url} class="h-8 max-w-[260px]"></audio>
														</div>
													{/if}
												{/each}
											</div>
										{/if}
										{#if msg.pastedSnippets && msg.pastedSnippets.length > 0}
											<div class="space-y-2 {msg.content ? 'mb-2.5' : ''}">
												{#each msg.pastedSnippets as snip (snip.id)}
													<DevCodeBlock
														code={snip.content}
														lang={snip.language}
														label={snip.label}
														compact={true}
														initiallyCollapsed={snip.lineCount > 12}
														on:copy={(e) => copyText(e.detail, 'Código copiado!')}
													/>
												{/each}
											</div>
										{/if}
										{#if msg.content}
											{#if hasMarkdownCode}
												<DevMarkdown
													id={`dev-user-${msg.id}`}
													content={msg.content}
													streaming={false}
													on:copy={(e) => copyText(e.detail, 'Código copiado!')}
													on:openImage={(e) => (lightboxImage = e.detail)}
												/>
											{:else}
												<div class="whitespace-pre-wrap">{msg.content}</div>
											{/if}
										{/if}
									</div>
									<div class="flex items-center gap-2 px-1 text-[10.5px] text-gray-400 opacity-0 group-hover:opacity-100 transition">
										<button
											type="button"
											class="hover:text-sky-500"
											on:click={() => copyText(msg.content, 'Prompt copiado!')}
										>
											Copiar
										</button>
										<button
											type="button"
											class="hover:text-sky-500"
											on:click={() => {
												promptText = msg.content;
												composerRef?.focusInput();
											}}
										>
											Reutilizar
										</button>
									</div>
								</div>
							{:else}
								<!-- Turno da Minerva Dev -->
								<div class="space-y-3">
									<!-- Raciocínio minimalista estilo Claude Code Desktop -->
									{#if msg.thinking}
										<div>
											<button
												type="button"
												class="inline-flex items-center gap-1.5 rounded-lg px-1.5 py-0.5 text-xs text-gray-500 dark:text-slate-400 hover:bg-gray-100/70 dark:hover:bg-slate-800/50 hover:text-gray-800 dark:hover:text-slate-200 transition"
												on:click={() => toggleThinkingExpand(msg.id)}
											>
												<svg
													xmlns="http://www.w3.org/2000/svg"
													viewBox="0 0 20 20"
													fill="currentColor"
													class="size-3.5 transition-transform {msg.thinkingExpanded ? 'rotate-90' : ''}"
												>
													<path
														fill-rule="evenodd"
														d="M7.21 14.77a.75.75 0 0 1 .02-1.06L11.168 10 7.23 6.29a.75.75 0 1 1 1.04-1.08l4.5 4.25a.75.75 0 0 1 0 1.08l-4.5 4.25a.75.75 0 0 1-1.06-.02Z"
														clip-rule="evenodd"
													/>
												</svg>
												<span>Raciocínio</span>
												<span class="font-mono text-[10.5px] opacity-60 tabular-nums">
													· {msg.thinking.length.toLocaleString('pt-BR')} chars
												</span>
											</button>
											{#if msg.thinkingExpanded}
												<div class="mt-1.5 ml-2 border-l-2 border-gray-200 dark:border-slate-800 pl-3 py-1 max-h-56 overflow-y-auto whitespace-pre-wrap text-xs leading-relaxed text-gray-500 dark:text-slate-400">
													{msg.thinking}
												</div>
											{/if}
										</div>
									{/if}

									<!-- Blocos cronológicos intercalados (texto → grupo de ferramentas → texto) estilo Claude Code Desktop -->
									{#if msg.blocks && msg.blocks.length > 0}
										{#each msg.blocks as block, bIdx (`${msg.id}-blk-${bIdx}`)}
											{#if block.type === 'tool_group'}
												{@const groupTools = resolveGroupTools(msg, block.toolIds)}
												{#if groupTools.length > 0}
													<DevToolTimeline
														tools={groupTools}
														streaming={msg.streaming}
														on:toggleTool={(e) => toggleToolExpand(msg.id, e.detail)}
														on:previewFile={(e) => handlePreviewFile(e.detail)}
														on:copy={(e) => copyText(e.detail, 'Comando copiado!')}
														on:openImage={(e) => (lightboxImage = e.detail)}
													/>
												{/if}
											{:else if block.text.trim() || msg.streaming}
												<DevMarkdown
													id={`dev-${msg.id}-${bIdx}`}
													content={block.text}
													streaming={msg.streaming}
													on:copy={(e) => copyText(e.detail, 'Código copiado!')}
													on:openImage={(e) => (lightboxImage = e.detail)}
												/>
											{/if}
										{/each}
									{:else}
										<!-- Fallback para conversas antigas salvas sem blocks -->
										{#if msg.tools.length > 0}
											<DevToolTimeline
												tools={msg.tools}
												streaming={msg.streaming}
												on:toggleTool={(e) => toggleToolExpand(msg.id, e.detail)}
												on:previewFile={(e) => handlePreviewFile(e.detail)}
												on:copy={(e) => copyText(e.detail, 'Comando copiado!')}
												on:openImage={(e) => (lightboxImage = e.detail)}
											/>
										{/if}

										{#if msg.content}
											<DevMarkdown
												id={`dev-${msg.id}`}
												content={msg.content}
												streaming={msg.streaming}
												on:copy={(e) => copyText(e.detail, 'Código copiado!')}
												on:openImage={(e) => (lightboxImage = e.detail)}
											/>
										{/if}
									{/if}

									{#if extractMessageTodos(msg).length > 0}
										{@const msgTodos = extractMessageTodos(msg)}
										{@const doneCount = msgTodos.filter((t) => t.status === 'completed').length}
										<div class="my-2 rounded-xl border border-gray-200/80 dark:border-slate-700/70 bg-gray-50/70 dark:bg-slate-900/60 px-3.5 py-2.5 text-xs">
											<div class="flex items-center justify-between gap-2 pb-2 mb-1.5 border-b border-gray-200/60 dark:border-slate-800/80">
												<span class="font-medium text-gray-700 dark:text-slate-200">Tarefas</span>
												<span class="font-mono text-[11px] text-gray-400 dark:text-slate-400 tabular-nums">
													{doneCount}/{msgTodos.length}
												</span>
											</div>
											<div class="space-y-1.5">
												{#each msgTodos as todo}
													<div class="flex items-start gap-2 leading-relaxed">
														{#if todo.status === 'completed'}
															<svg viewBox="0 0 16 16" class="mt-0.5 size-3.5 shrink-0 text-emerald-500" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
																<path d="M3.5 8.5L6.5 11.5L12.5 4.5" />
															</svg>
															<span class="text-gray-400 dark:text-slate-500 line-through">{todo.content}</span>
														{:else if todo.status === 'in_progress'}
															<span class="mt-0.5 size-3.5 shrink-0 rounded-full border-2 border-sky-400/30 border-t-sky-400 animate-spin" aria-hidden="true"></span>
															<span class="text-gray-800 dark:text-slate-100 font-medium">{todo.activeForm || todo.content}</span>
														{:else}
															<span class="mt-0.5 size-3.5 shrink-0 rounded-full border border-dashed border-gray-400/70 dark:border-slate-500/70" aria-hidden="true"></span>
															<span class="text-gray-600 dark:text-slate-300">{todo.content}</span>
														{/if}
													</div>
												{/each}
											</div>
										</div>
									{/if}

									<!-- Linha de Status ao Vivo estilo Claude Desktop (4 pontos + fase + tempo decorrido) -->
									{#if msg.streaming}
										<div class="flex items-center gap-2.5 py-1.5 text-xs text-gray-500 dark:text-slate-400">
											<span class="grid grid-cols-2 gap-0.5 shrink-0" aria-hidden="true">
												<span class="size-1 rounded-full bg-sky-400 animate-pulse"></span>
												<span class="size-1 rounded-full bg-sky-400/75 animate-pulse" style="animation-delay: 120ms"></span>
												<span class="size-1 rounded-full bg-sky-400/50 animate-pulse" style="animation-delay: 240ms"></span>
												<span class="size-1 rounded-full bg-sky-400/85 animate-pulse" style="animation-delay: 360ms"></span>
											</span>
											<span class="truncate text-gray-600 dark:text-slate-300">
												{msg.phase || 'Minerva está pensando…'}
											</span>
											<span class="font-mono text-[11px] text-gray-400 dark:text-slate-400 tabular-nums shrink-0">
												{formatElapsed(turnElapsedSec)}
											</span>
										</div>
									{:else if msg.content || msg.tools.length > 0}
										<!-- Recibo discreto do turno concluído (epitaxy-receipt-at-rest) -->
										<div class="flex flex-wrap items-center justify-between gap-2 pt-1 text-[11px] text-gray-400">
											<div class="flex flex-wrap items-center gap-2.5 font-mono tabular-nums">
												<span class={msg.isError ? 'text-rose-500' : 'text-emerald-500'}>
													{msg.isError ? '✖' : '✓'}
													{#if msg.durationMs != null}
														{(msg.durationMs / 1000).toFixed(1)}s
													{/if}
												</span>
												{#if msg.tools.length > 0}
													<span>· {msg.tools.length} {msg.tools.length === 1 ? 'ferramenta' : 'ferramentas'}</span>
												{/if}
												{#if msg.modelName}
													<span class="hidden sm:inline text-gray-400/80">· {msg.modelName}</span>
												{/if}
											</div>
											<div class="flex items-center gap-2.5">
												{#if gitFiles.length > 0 && msg.tools.some((t) => ['Edit', 'MultiEdit', 'Write'].includes(t.name))}
													<button
														type="button"
														class="text-sky-500 hover:underline"
														on:click={() => {
															showInspector = true;
															inspectorTab = 'changes';
														}}
													>
														Ver diff ({gitFiles.length})
													</button>
												{/if}
												{#if msg.content}
													<button
														type="button"
														class="hover:text-sky-500 transition"
														on:click={() => copyText(msg.content, 'Resposta copiada!')}
													>
														Copiar
													</button>
												{/if}
											</div>
										</div>
									{/if}
								</div>
							{/if}
						{/each}
					</div>
				</div>

				{#if userScrolledUp}
					<div class="pointer-events-none relative z-20 h-0 flex justify-center">
						<button
							type="button"
							aria-label={hasUnreadBelow && isStreaming ? 'Acompanhar novas atualizações' : 'Ir para o final'}
							title={hasUnreadBelow && isStreaming ? 'Novas atualizações abaixo' : 'Ir para o final'}
							class="pointer-events-auto -translate-y-12 inline-flex items-center gap-1.5 rounded-full border border-gray-200/80 dark:border-white/[0.14] bg-white/92 dark:bg-[#141b2b]/92 {hasUnreadBelow && isStreaming ? 'px-3 h-9' : 'size-9 justify-center'} text-gray-700 dark:text-slate-100 shadow-lg shadow-black/20 backdrop-blur-md hover:bg-white dark:hover:bg-[#1b2438] hover:border-sky-400/50 hover:scale-105 active:scale-95 transition-all duration-150"
							on:click={() => scrollToBottom(true, true)}
						>
							{#if hasUnreadBelow && isStreaming}
								<span class="size-1.5 rounded-full bg-sky-400 animate-pulse shrink-0"></span>
								<span class="text-[11.5px] font-medium whitespace-nowrap">Novas atualizações</span>
							{/if}
							<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.8" class="size-4 shrink-0">
								<path stroke-linecap="round" stroke-linejoin="round" d="M10 4.5v10.5m0 0-4-4m4 4 4-4" />
							</svg>
						</button>
					</div>
				{/if}

				<!-- Composer ancorado inferior (rail-composer-dock, sem linha horizontal divisória) -->
				<div class="shrink-0 bg-white/90 dark:bg-[#080d17]/95 backdrop-blur-sm px-4 py-3">
					<div class="mx-auto max-w-3xl">
						<DevComposer
							bind:this={composerRef}
							bind:value={promptText}
							isStartStage={false}
							{isStreaming}
							mascotState={resolvedMascotState}
							{modes}
							{models}
							{activeMode}
							{activeModel}
							{activeModelName}
							{permissionMode}
							{effort}
							{estTokens}
							{attachedFiles}
							{attachedMedia}
							{pastedSnippets}
							{uploadingMedia}
							{extraDirs}
							{recentDirs}
							{pickingDir}
							{queuedPrompt}
							{projectFiles}
							{cwd}
							{gitBranch}
							gitDirtyCount={gitFiles.length}
							{fccOnline}
							on:send={(e) => sendPrompt(e.detail)}
							on:copyBranch={() => copyText(gitBranch, 'Branch copiada!')}
							on:queue={(e) => setSessionQueue(e.detail)}
							on:cancelQueue={() => setSessionQueue(null)}
							on:stop={stopGeneration}
							on:selectMode={(e) => selectMode(e.detail)}
							on:selectModel={(e) => selectManualModel(e.detail)}
							on:setPermission={(e) => (permissionMode = e.detail)}
							on:cyclePermission={cyclePermissionMode}
							on:setEffort={(e) => (effort = e.detail)}
							on:pickNativeDir={() => pickNativeDirectory('cwd')}
							on:selectCwd={(e) => applyDirectoryChoice(e.detail, 'cwd')}
							on:clearCwd={clearCwd}
							on:addExtraDir={() => pickNativeDirectory('extra')}
							on:removeExtraDir={(e) => (extraDirs = extraDirs.filter((d) => d !== e.detail))}
							on:addAttachment={(e) => {
								if (!attachedFiles.includes(e.detail)) attachedFiles = [...attachedFiles, e.detail];
							}}
							on:removeAttachment={(e) => (attachedFiles = attachedFiles.filter((f) => f !== e.detail))}
							on:uploadMedia={(e) => handleUploadMedia(e.detail)}
							on:removeMedia={(e) => (attachedMedia = attachedMedia.filter((m) => m.id !== e.detail))}
							on:addPastedSnippet={(e) => (pastedSnippets = [...pastedSnippets, e.detail])}
							on:removePastedSnippet={(e) =>
								(pastedSnippets = pastedSnippets.filter((s) => s.id !== e.detail))}
							on:slashCommand={(e) => handleSlashCommand(e.detail.name, e.detail.raw)}
							on:queryFiles={(e) => handleFileSearch(e.detail)}
							on:compact={() => handleSlashCommand('/compactar', '/compactar')}
						/>
						<div class="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 px-1 text-[10.5px] text-gray-400/80 dark:text-slate-500">
							<button
								type="button"
								class="inline-flex items-center gap-1 rounded px-1 py-0.5 hover:bg-gray-100 dark:hover:bg-slate-800/70 hover:text-gray-700 dark:hover:text-slate-300 transition cursor-pointer"
								on:click={() => composerRef?.openSlashMenu()}
							>
								<kbd class="font-mono text-[10px]">/</kbd> comandos
							</button>
							<button
								type="button"
								class="inline-flex items-center gap-1 rounded px-1 py-0.5 hover:bg-gray-100 dark:hover:bg-slate-800/70 hover:text-gray-700 dark:hover:text-slate-300 transition cursor-pointer"
								on:click={() => composerRef?.openMentionMenu()}
							>
								<kbd class="font-mono text-[10px]">@</kbd> arquivos
							</button>
							<button
								type="button"
								class="inline-flex items-center gap-1 rounded px-1 py-0.5 hover:bg-gray-100 dark:hover:bg-slate-800/70 hover:text-gray-700 dark:hover:text-slate-300 transition cursor-pointer"
								on:click={cyclePermissionMode}
							>
								<kbd class="font-mono text-[10px]">Shift+Tab</kbd> permissão
							</button>
							<button
								type="button"
								class="inline-flex items-center gap-1 rounded px-1 py-0.5 hover:bg-gray-100 dark:hover:bg-slate-800/70 hover:text-gray-700 dark:hover:text-slate-300 transition cursor-pointer"
								on:click={toggleInspectorPanel}
							>
								<kbd class="font-mono text-[10px]">Ctrl+\</kbd> painel
							</button>
						</div>
					</div>
				</div>
			{/if}
		</div>

		<!-- Painel Inspetor Lateral Direito (desktop fixo + mobile/tablet drawer) -->
		{#if showInspector}
			<div class="hidden lg:block w-[340px] xl:w-[400px] shrink-0 h-full">
				<DevInspector
					bind:tab={inspectorTab}
					{cwd}
					{extraDirs}
					{gitIsRepo}
					{gitBranch}
					{gitFiles}
					{selectedDiffFile}
					{selectedDiffText}
					{loadingDiff}
					{projectFiles}
					{fileSearchQuery}
					{loadingFiles}
					{previewFile}
					{loadingPreview}
					{allTools}
					{activeTodos}
					{estTokens}
					{activeModelName}
					{activeModeObj}
					{providers}
					{projectInfo}
					{sessionId}
					on:close={() => (showInspector = false)}
					on:refreshGit={refreshGit}
					on:openDiff={(e) => openFileDiff(e.detail)}
					on:reviewAll={() => handleSlashCommand('/revisar', '/revisar')}
					on:reviewFile={(e) => handleSlashCommand('/revisar', `/revisar ${e.detail}`)}
					on:searchFiles={(e) => handleFileSearch(e.detail)}
					on:previewFile={(e) => handlePreviewFile(e.detail)}
					on:closePreview={() => (previewFile = null)}
					on:attachFile={(e) => {
						if (!attachedFiles.includes(e.detail)) {
							attachedFiles = [...attachedFiles, e.detail];
							toast.success(`@${e.detail} anexado ao prompt`);
						}
						composerRef?.focusInput();
					}}
					on:addExtraDir={() => pickNativeDirectory('extra')}
					on:removeExtraDir={(e) => (extraDirs = extraDirs.filter((d) => d !== e.detail))}
					on:compact={() => handleSlashCommand('/compactar', '/compactar')}
					on:copy={(e) => copyText(e.detail.text, e.detail.label)}
				/>
			</div>

			<!-- Overlay responsivo para telas menores que lg -->
			<div class="lg:hidden fixed inset-0 z-40 flex justify-end bg-black/40 backdrop-blur-[1px]">
				<button
					type="button"
					class="flex-1 cursor-default"
					aria-label="Fechar painel"
					on:click={() => (showInspector = false)}
				></button>
				<div class="w-[min(90vw,380px)] h-full bg-white dark:bg-gray-900 shadow-2xl">
					<DevInspector
						bind:tab={inspectorTab}
						{cwd}
						{extraDirs}
						{gitIsRepo}
						{gitBranch}
						{gitFiles}
						{selectedDiffFile}
						{selectedDiffText}
						{loadingDiff}
						{projectFiles}
						{fileSearchQuery}
						{loadingFiles}
						{previewFile}
						{loadingPreview}
						{allTools}
						{activeTodos}
						{estTokens}
						{activeModelName}
						{activeModeObj}
						{providers}
						{projectInfo}
						{sessionId}
						on:close={() => (showInspector = false)}
						on:refreshGit={refreshGit}
						on:openDiff={(e) => openFileDiff(e.detail)}
						on:reviewAll={() => {
							showInspector = false;
							handleSlashCommand('/revisar', '/revisar');
						}}
						on:reviewFile={(e) => {
							showInspector = false;
							handleSlashCommand('/revisar', `/revisar ${e.detail}`);
						}}
						on:searchFiles={(e) => handleFileSearch(e.detail)}
						on:previewFile={(e) => handlePreviewFile(e.detail)}
						on:closePreview={() => (previewFile = null)}
						on:attachFile={(e) => {
							if (!attachedFiles.includes(e.detail)) {
								attachedFiles = [...attachedFiles, e.detail];
								toast.success(`@${e.detail} anexado ao prompt`);
							}
							showInspector = false;
							composerRef?.focusInput();
						}}
						on:addExtraDir={() => pickNativeDirectory('extra')}
						on:removeExtraDir={(e) => (extraDirs = extraDirs.filter((d) => d !== e.detail))}
						on:compact={() => handleSlashCommand('/compactar', '/compactar')}
						on:copy={(e) => copyText(e.detail.text, e.detail.label)}
					/>
				</div>
			</div>
		{/if}
	</div>
</div>

<!-- Modal Sessões Recentes do CLI -->
{#if showSessionsModal}
	<div class="fixed inset-0 z-50 flex items-center justify-center bg-black/50 backdrop-blur-[2px] p-4">
		<div class="w-full max-w-lg rounded-2xl border border-gray-200 dark:border-gray-800 bg-white dark:bg-gray-900 p-4 shadow-2xl">
			<div class="flex items-center justify-between">
				<div>
					<h2 class="text-sm font-semibold">Sessões recentes neste projeto</h2>
					<p class="text-[11px] text-gray-400 truncate max-w-sm">{cwd}</p>
				</div>
				<button
					type="button"
					class="rounded-md px-1.5 py-0.5 text-xs text-gray-400 hover:bg-gray-100 dark:hover:bg-gray-800 hover:text-gray-700 dark:hover:text-gray-200"
					on:click={() => (showSessionsModal = false)}
				>
					Fechar
				</button>
			</div>
			<div class="mt-3 max-h-72 overflow-y-auto space-y-1.5">
				{#if recentSessions.length === 0}
					<p class="py-8 text-center text-xs text-gray-400">Nenhuma sessão salva para esta pasta ainda.</p>
				{:else}
					{#each recentSessions as s}
						<button
							type="button"
							class="w-full rounded-xl border border-gray-200/80 dark:border-gray-800 p-2.5 text-left hover:border-sky-500/50 hover:bg-sky-500/[0.04] transition"
							on:click={() => resumeSession(s.id)}
						>
							<div class="flex items-center justify-between gap-2">
								<span class="font-mono text-xs text-sky-600 dark:text-sky-400">{s.id.slice(0, 16)}…</span>
								<span class="text-[10px] text-gray-400">Retomar →</span>
							</div>
							<div class="mt-0.5 text-xs text-gray-600 dark:text-gray-300 truncate">{s.preview}</div>
						</button>
					{/each}
				{/if}
			</div>
		</div>
	</div>
{/if}

<!-- Modal Lightbox de Imagem (capturas durante execução e imagens anexadas) -->
{#if lightboxImage}
	<div
		role="dialog"
		aria-modal="true"
		aria-label={lightboxImage.label || 'Visualização de imagem'}
		class="fixed inset-0 z-50 flex flex-col items-center justify-center bg-black/85 backdrop-blur-sm p-4"
	>
		<button
			type="button"
			class="fixed inset-0 cursor-default"
			aria-label="Fechar visualização"
			on:click={() => (lightboxImage = null)}
		></button>
		<div class="relative z-10 flex max-h-[90vh] max-w-[92vw] flex-col items-center gap-2">
			<div class="flex w-full items-center justify-between gap-4 px-1 text-xs text-gray-300">
				<span class="truncate font-mono">{lightboxImage.label || 'Imagem'}</span>
				<button
					type="button"
					class="rounded-lg bg-white/10 px-2.5 py-1 text-xs text-white hover:bg-white/20 transition"
					on:click={() => (lightboxImage = null)}
				>
					Fechar (Esc)
				</button>
			</div>
			<img
				src={lightboxImage.url}
				alt={lightboxImage.label || 'Imagem ampliada'}
				class="max-h-[82vh] max-w-[90vw] rounded-xl border border-white/15 object-contain shadow-2xl"
			/>
		</div>
	</div>
{/if}

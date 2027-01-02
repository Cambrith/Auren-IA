/* Minerva Remote — PWA Mobile-First Standalone (zero créditos extras, zero conflito). */
(() => {
  'use strict';

  const TOKEN_KEY = 'minerva_remote_token';
  const AUDIO_MODE_KEY = 'minerva_remote_audio_mode';
  const IN_RATE = 16000;
  const OUT_RATE = 24000;

  const $ = (id) => document.getElementById(id);

  // Estado global
  let token = '';
  let audioMode = localStorage.getItem(AUDIO_MODE_KEY) || 'remote'; // 'remote' | 'local'
  let ws = null;
  let wsConnected = false;
  let reconnectTimer = null;
  let reconnectAttempt = 0;
  let pttMode = false;
  let micStreaming = false;
  let voiceState = 'idle';
  let currentLevel = 0;
  let activeChatId = null;
  let selectedWaAccount = 'all';
  let screenAutoTimer = null;
  let screenBlobUrl = null;
  let telemetryTimer = null;
  let deferredInstallPrompt = null;
  let wakeLock = null;
  let lockConfirmUntil = 0;

  // Áudio captura / reprodução
  let captureCtx = null;
  let micStream = null;
  let captureNode = null;
  let captureSource = null;
  let playCtx = null;
  let nextPlayTime = 0;
  let activeSources = [];

  // Transcript streaming
  let liveAssistantEl = null;
  let liveUserEl = null;

  // -- Utilidades ------------------------------------------------------------------------

  function vibrate(ms = 14) {
    try { if (navigator.vibrate) navigator.vibrate(ms); } catch {}
  }

  let toastTimer = null;
  function toast(msg, ms = 2400) {
    const el = $('toast');
    el.textContent = msg;
    el.classList.remove('hidden');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add('hidden'), ms);
  }

  function authHeaders(extra = {}) {
    return { 'X-Minerva-Device-Token': token, ...extra };
  }

  async function apiFetch(url, opts = {}) {
    const headers = authHeaders(opts.headers || {});
    if (opts.body && typeof opts.body === 'object' && !(opts.body instanceof FormData)) {
      headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(opts.body);
    }
    const res = await fetch(url, { ...opts, headers });
    if (res.status === 401) {
      toast('Token inválido ou revogado');
      showPairScreen('Token expirado ou revogado. Gere um novo link no PC.');
      throw new Error('401');
    }
    return res;
  }

  async function pcAction(action, params = {}) {
    const res = await apiFetch('/minerva-remote/api/action', {
      method: 'POST',
      body: { action, params },
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `Erro ${res.status}`);
    return data.result;
  }

  function fmtResult(res) {
    if (res == null) return 'OK';
    return typeof res === 'string' ? res : JSON.stringify(res, null, 2);
  }

  function setConn(state, label) {
    const dot = $('conn-dot');
    dot.className = `status-dot ${state}`;
    $('conn-label').textContent = label;
  }

  // -- Token & Pareamento ----------------------------------------------------------------

  function bootstrapTokenFromUrl() {
    const url = new URL(location.href);
    const paramTok = url.searchParams.get('remote_token');
    if (paramTok && paramTok.trim().length >= 16) {
      token = paramTok.trim();
      localStorage.setItem(TOKEN_KEY, token);
      url.searchParams.delete('remote_token');
      const clean = `/minerva-remote/${url.search}${url.hash}`;
      history.replaceState({}, '', clean);
    } else {
      token = (localStorage.getItem(TOKEN_KEY) || '').trim();
    }
  }

  function showPairScreen(errMsg = '') {
    $('app-shell').classList.add('hidden');
    $('pair-screen').classList.remove('hidden');
    $('pair-screen').setAttribute('aria-hidden', 'false');
    const errEl = $('pair-error');
    if (errMsg) {
      errEl.textContent = errMsg;
      errEl.classList.remove('hidden');
    } else {
      errEl.classList.add('hidden');
    }
    stopMicCapture();
    if (ws) { try { ws.close(); } catch {} ws = null; }
    clearInterval(telemetryTimer);
    clearInterval(screenAutoTimer);
  }

  function showAppShell() {
    $('pair-screen').classList.add('hidden');
    $('pair-screen').setAttribute('aria-hidden', 'true');
    $('app-shell').classList.remove('hidden');
  }

  // -- PWA Service Worker & Instalação ---------------------------------------------------

  function registerSW() {
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/minerva-remote/sw.js', { scope: '/minerva-remote/' })
        .catch(() => {});
    }
  }

  function isStandalone() {
    return window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;
  }

  function updateInstallButtons() {
    const show = !!deferredInstallPrompt && !isStandalone();
    $('install-banner-btn').classList.toggle('hidden', !show);
    $('settings-install-btn').classList.toggle('hidden', !show);
    $('set-standalone').textContent = isStandalone() ? 'Sim (WebAPK)' : 'Navegador';
  }

  window.addEventListener('beforeinstallprompt', (e) => {
    e.preventDefault();
    deferredInstallPrompt = e;
    updateInstallButtons();
  });
  window.addEventListener('appinstalled', () => {
    deferredInstallPrompt = null;
    updateInstallButtons();
    toast('Minerva Remote instalado!');
  });

  async function triggerInstall() {
    if (!deferredInstallPrompt) return;
    deferredInstallPrompt.prompt();
    await deferredInstallPrompt.userChoice.catch(() => {});
    deferredInstallPrompt = null;
    updateInstallButtons();
  }

  // -- Orbe Canvas 60fps -----------------------------------------------------------------

  function startOrbLoop() {
    const canvas = $('orb-canvas');
    const ctx = canvas.getContext('2d');
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const size = 210;
    canvas.width = size * dpr;
    canvas.height = size * dpr;
    ctx.scale(dpr, dpr);

    let smoothLvl = 0;
    let t = 0;
    function frame() {
      t += 0.028;
      smoothLvl += (currentLevel - smoothLvl) * 0.2;
      currentLevel *= 0.92;

      ctx.clearRect(0, 0, size, size);
      const cx = size / 2;
      const cy = size / 2;
      const baseR = 56;
      const activeBoost = (voiceState === 'speaking' ? 12 : voiceState === 'listening' ? 8 : 0) + smoothLvl * 26;
      const r = baseR + Math.sin(t * 2.1) * 2.5 + activeBoost;

      const palette =
        voiceState === 'listening' ? ['#10b981', '#22d3ee']
        : voiceState === 'speaking' ? ['#22d3ee', '#6366f1']
        : voiceState === 'thinking' ? ['#6366f1', '#a855f7']
        : ['#0ea5e9', '#4f46e5'];

      // Outer halo
      const halo = ctx.createRadialGradient(cx, cy, r * 0.3, cx, cy, r * 1.55);
      halo.addColorStop(0, `${palette[0]}55`);
      halo.addColorStop(0.6, `${palette[1]}22`);
      halo.addColorStop(1, 'transparent');
      ctx.fillStyle = halo;
      ctx.beginPath();
      ctx.arc(cx, cy, r * 1.55, 0, Math.PI * 2);
      ctx.fill();

      // Orbital rings
      ctx.save();
      ctx.translate(cx, cy);
      for (let i = 0; i < 2; i++) {
        ctx.save();
        ctx.rotate(t * (i === 0 ? 0.65 : -0.45) + i * 1.1);
        ctx.scale(1, 0.48 + i * 0.14);
        ctx.strokeStyle = i === 0 ? `${palette[0]}aa` : `${palette[1]}99`;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.arc(0, 0, r + 14 + i * 8, 0, Math.PI * 1.45);
        ctx.stroke();
        ctx.restore();
      }
      ctx.restore();

      // Core sphere
      const core = ctx.createRadialGradient(cx - r * 0.28, cy - r * 0.28, r * 0.08, cx, cy, r);
      core.addColorStop(0, '#e0f2fe');
      core.addColorStop(0.28, palette[0]);
      core.addColorStop(0.75, palette[1]);
      core.addColorStop(1, '#090f24');
      ctx.fillStyle = core;
      ctx.beginPath();
      ctx.arc(cx, cy, r * 0.88, 0, Math.PI * 2);
      ctx.fill();

      requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);
  }

  // -- WebSocket Voz Bidirecional --------------------------------------------------------

  function wsUrl() {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    return `${proto}//${location.host}/api/v1/voice/remote`;
  }

  function connectWS() {
    if (!token) return;
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
    clearTimeout(reconnectTimer);
    setConn('warn', 'Conectando...');

    const sock = new WebSocket(wsUrl());
    sock.binaryType = 'arraybuffer';
    ws = sock;

    sock.addEventListener('open', () => {
      reconnectAttempt = 0;
      sock.send(JSON.stringify({
        type: 'auth',
        device_token: token,
        audio_mode: audioMode,
      }));
      wsConnected = true;
      setConn('online', audioMode === 'remote' ? 'Online · Celular' : 'Online · PC');
    });

    sock.addEventListener('message', (ev) => {
      if (ev.data instanceof ArrayBuffer) {
        if (audioMode === 'remote') playPcm24(ev.data);
        return;
      }
      let msg = null;
      try { msg = JSON.parse(ev.data); } catch { return; }
      handleDaemonEvent(msg);
    });

    sock.addEventListener('close', (ev) => {
      if (ws === sock) ws = null;
      wsConnected = false;
      if (ev.code === 4003) {
        setConn('offline', 'Não autorizado');
        showPairScreen('Dispositivo não autorizado ou token revogado.');
        return;
      }
      setConn('offline', 'Reconectando...');
      const delay = Math.min(12000, 1000 * Math.pow(1.6, reconnectAttempt++));
      reconnectTimer = setTimeout(connectWS, delay);
    });

    sock.addEventListener('error', () => {
      setConn('offline', 'Erro de conexão');
    });
  }

  function sendCmd(obj) {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      toast('Sem conexão com o PC');
      return false;
    }
    ws.send(JSON.stringify(obj));
    return true;
  }

  // -- Áudio PCM16 24kHz (Reprodução) & 16kHz (Captura) ----------------------------------

  function ensurePlayCtx() {
    if (!playCtx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      playCtx = new AC({ sampleRate: OUT_RATE });
    }
    if (playCtx.state === 'suspended') playCtx.resume().catch(() => {});
  }

  function stopPlaybackQueue() {
    for (const s of activeSources) {
      try { s.stop(); } catch {}
    }
    activeSources = [];
    if (playCtx) nextPlayTime = playCtx.currentTime;
  }

  function playPcm24(arrayBuf) {
    if (!arrayBuf || arrayBuf.byteLength < 2) return;
    ensurePlayCtx();
    const pcm = new Int16Array(arrayBuf);
    const f32 = new Float32Array(pcm.length);
    let peak = 0;
    for (let i = 0; i < pcm.length; i++) {
      const v = pcm[i] / 32768;
      f32[i] = v;
      const av = Math.abs(v);
      if (av > peak) peak = av;
    }
    currentLevel = Math.max(currentLevel, Math.min(1, peak * 1.8));
    const buf = playCtx.createBuffer(1, f32.length, OUT_RATE);
    buf.getChannelData(0).set(f32);
    const src = playCtx.createBufferSource();
    src.buffer = buf;
    src.connect(playCtx.destination);
    const now = playCtx.currentTime;
    if (nextPlayTime < now) nextPlayTime = now + 0.03;
    src.start(nextPlayTime);
    nextPlayTime += buf.duration;
    activeSources.push(src);
    src.addEventListener('ended', () => {
      activeSources = activeSources.filter((x) => x !== src);
    });
  }

  function floatTo16kPcm(floatBuf, inRate) {
    const ratio = inRate / IN_RATE;
    const outLen = Math.max(1, Math.floor(floatBuf.length / ratio));
    const out = new Int16Array(outLen);
    let peak = 0;
    for (let i = 0; i < outLen; i++) {
      const start = Math.floor(i * ratio);
      const end = Math.min(floatBuf.length, Math.floor((i + 1) * ratio) || start + 1);
      let sum = 0;
      let count = 0;
      for (let j = start; j < end; j++) { sum += floatBuf[j]; count++; }
      const s = Math.max(-1, Math.min(1, count ? sum / count : floatBuf[start] || 0));
      out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
      if (Math.abs(s) > peak) peak = Math.abs(s);
    }
    return { buffer: out.buffer, peak };
  }

  async function acquireWakeLock() {
    try {
      if ('wakeLock' in navigator && !wakeLock) {
        wakeLock = await navigator.wakeLock.request('screen');
        wakeLock.addEventListener('release', () => { wakeLock = null; });
      }
    } catch {}
  }

  function releaseWakeLock() {
    if (wakeLock) { try { wakeLock.release(); } catch {} wakeLock = null; }
  }

  async function startMicCapture() {
    if (micStreaming) return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      toast('Microfone exige HTTPS ou localhost (ADB reverse).');
      return;
    }
    if (!wsConnected) {
      connectWS();
      toast('Conectando ao PC...');
      return;
    }
    ensurePlayCtx();
    try {
      micStream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
      });
    } catch (err) {
      toast('Permissão de microfone negada.');
      return;
    }
    const AC = window.AudioContext || window.webkitAudioContext;
    captureCtx = new AC();
    if (captureCtx.state === 'suspended') await captureCtx.resume().catch(() => {});
    captureSource = captureCtx.createMediaStreamSource(micStream);
    const inRate = captureCtx.sampleRate;

    const sendChunk = (f32) => {
      if (!micStreaming || !ws || ws.readyState !== WebSocket.OPEN) return;
      if (audioMode !== 'remote') return;
      const { buffer, peak } = floatTo16kPcm(f32, inRate);
      currentLevel = Math.max(currentLevel, Math.min(1, peak * 2.2));
      ws.send(buffer);
    };

    try {
      if (captureCtx.audioWorklet) {
        const workletCode = `class PcmCap extends AudioWorkletProcessor {
          process(inputs) {
            const ch = inputs[0] && inputs[0][0];
            if (ch && ch.length) this.port.postMessage(ch);
            return true;
          }
        } registerProcessor('pcm-cap', PcmCap);`;
        const blobUrl = URL.createObjectURL(new Blob([workletCode], { type: 'application/javascript' }));
        await captureCtx.audioWorklet.addModule(blobUrl);
        URL.revokeObjectURL(blobUrl);
        captureNode = new AudioWorkletNode(captureCtx, 'pcm-cap');
        captureNode.port.onmessage = (e) => sendChunk(e.data);
        captureSource.connect(captureNode);
      } else {
        throw new Error('no worklet');
      }
    } catch {
      const sp = captureCtx.createScriptProcessor(4096, 1, 1);
      sp.onaudioprocess = (e) => sendChunk(e.inputBuffer.getChannelData(0));
      captureSource.connect(sp);
      sp.connect(captureCtx.destination);
      captureNode = sp;
    }

    micStreaming = true;
    vibrate(18);
    await acquireWakeLock();
    if (audioMode === 'remote') sendCmd({ cmd: 'remote_start' });
    sendCmd({ cmd: 'listen' });
    updateMicUi();
  }

  function stopMicCapture() {
    micStreaming = false;
    releaseWakeLock();
    if (captureNode) { try { captureNode.disconnect(); } catch {} captureNode = null; }
    if (captureSource) { try { captureSource.disconnect(); } catch {} captureSource = null; }
    if (captureCtx) { try { captureCtx.close(); } catch {} captureCtx = null; }
    if (micStream) { micStream.getTracks().forEach((tr) => tr.stop()); micStream = null; }
    updateMicUi();
  }

  function updateMicUi() {
    const btn = $('mic-main-btn');
    btn.classList.toggle('active', micStreaming);
    $('mic-main-label').textContent = micStreaming
      ? (pttMode ? 'Solte p/ parar' : 'Ouvindo...')
      : (pttMode ? 'Segure' : 'Falar');
    $('interrupt-btn').classList.toggle('hidden', !['speaking', 'thinking'].includes(voiceState) && activeSources.length === 0);
  }

  // -- Eventos do Daemon -----------------------------------------------------------------

  function ensureFeedBubble(role, text, isPartial) {
    const feed = $('transcript-feed');
    const hint = feed.querySelector('.empty-hint');
    if (hint) hint.remove();

    if (role === 'user') {
      if (liveUserEl && isPartial) {
        liveUserEl.textContent = text;
      } else if (liveUserEl && !isPartial) {
        liveUserEl.textContent = text;
        liveUserEl = null;
      } else {
        const el = document.createElement('div');
        el.className = 'msg user';
        el.textContent = text;
        feed.appendChild(el);
        if (isPartial) liveUserEl = el;
      }
    } else if (role === 'assistant') {
      if (!liveAssistantEl) {
        liveAssistantEl = document.createElement('div');
        liveAssistantEl.className = 'msg assistant';
        feed.appendChild(liveAssistantEl);
      }
      liveAssistantEl.textContent = text;
    } else {
      const el = document.createElement('div');
      el.className = 'msg error';
      el.textContent = text;
      feed.appendChild(el);
    }
    feed.scrollTop = feed.scrollHeight;
  }

  function handleDaemonEvent(ev) {
    if (!ev || typeof ev !== 'object') return;
    switch (ev.t) {
      case 'state': {
        voiceState = ev.state || 'idle';
        const labels = {
          starting: 'Iniciando...',
          idle: 'Pronta',
          standby: 'Em espera',
          listening: 'Ouvindo',
          thinking: 'Pensando...',
          speaking: 'Falando',
        };
        $('voice-state-pill').textContent = labels[voiceState] || voiceState;
        if (ev.detail) $('voice-detail').textContent = ev.detail;
        else if (voiceState === 'listening') $('voice-detail').textContent = 'Pode falar, estou ouvindo...';
        else if (voiceState === 'idle' || voiceState === 'standby') $('voice-detail').textContent = 'Toque em Falar ou envie um texto';
        setConn(['listening', 'thinking', 'speaking'].includes(voiceState) ? 'busy' : 'online',
          audioMode === 'remote' ? `Online · ${labels[voiceState] || voiceState}` : 'Online · PC');
        updateMicUi();
        break;
      }
      case 'level':
        if (typeof ev.level === 'number') currentLevel = Math.max(currentLevel, ev.level);
        break;
      case 'transcript':
        if (ev.text) ensureFeedBubble(ev.role === 'user' ? 'user' : 'assistant', ev.text, !!ev.partial);
        break;
      case 'reply':
        if (ev.text) {
          const prev = liveAssistantEl ? liveAssistantEl.textContent : '';
          ensureFeedBubble('assistant', ev.replace ? ev.text : (prev + ev.text), true);
        }
        break;
      case 'reply_done':
        liveAssistantEl = null;
        break;
      case 'log': {
        const label = ev.tool || ev.name || ev.label;
        if (label) {
          const pills = $('tool-pills');
          const pill = document.createElement('span');
          pill.className = 'tool-pill';
          pill.textContent = label;
          pills.appendChild(pill);
          while (pills.children.length > 5) pills.firstChild.remove();
        }
        break;
      }
      case 'error':
        ensureFeedBubble('error', ev.msg || 'A Minerva está com problemas.', false);
        break;
      case 'chat_synced':
        if (ev.chat_id) activeChatId = ev.chat_id;
        break;
      case 'snapshot':
        if (ev.state) handleDaemonEvent({ t: 'state', state: ev.state });
        if (ev.chat_id) activeChatId = ev.chat_id;
        break;
      case 'bye':
        stopPlaybackQueue();
        break;
    }
  }

  // -- Aba PC ----------------------------------------------------------------------------

  async function refreshTelemetry() {
    try {
      const res = await apiFetch('/minerva-remote/api/telemetry');
      const d = await res.json();
      if (!d.ok) return;
      $('stat-cpu').textContent = `${d.cpu_percent ?? '--'}%`;
      $('stat-ram').textContent = d.memory ? `${d.memory.percent}%` : '--';
      $('stat-bat').textContent = d.battery ? `${d.battery.percent}%${d.battery.charging ? '⚡' : ''}` : 'AC';
      $('stat-pipe').textContent = d.pipeline?.running ? 'Ativo' : 'Parado';
      if (d.volume) {
        $('vol-slider').value = String(Math.min(100, d.volume.percent));
        $('vol-value').textContent = `${d.volume.percent}%`;
        $('vol-mute-btn').textContent = d.volume.muted ? 'Com som' : 'Mudo';
      }
      if (d.media && d.media.title) {
        $('media-now').textContent = `${d.media.status === 'Playing' ? '▶' : '⏸'} ${d.media.title}${d.media.artist ? ' — ' + d.media.artist : ''}`;
      } else {
        $('media-now').textContent = 'Nada tocando agora';
      }
      if (d.tailscale) {
        $('set-tailscale').textContent = d.tailscale.url || d.tailscale.state || 'Desconectado';
      }
    } catch {}
  }

  async function refreshScreen() {
    const img = $('screen-img');
    const ph = $('screen-placeholder');
    try {
      const res = await apiFetch('/minerva-remote/api/screen');
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        ph.textContent = err.detail || 'Tela indisponível agora.';
        ph.classList.remove('hidden');
        img.classList.add('hidden');
        return;
      }
      const blob = await res.blob();
      if (screenBlobUrl) URL.revokeObjectURL(screenBlobUrl);
      screenBlobUrl = URL.createObjectURL(blob);
      img.src = screenBlobUrl;
      img.classList.remove('hidden');
      ph.classList.add('hidden');
      if (!$('screen-modal').classList.contains('hidden')) {
        $('screen-modal-img').src = screenBlobUrl;
      }
    } catch {
      ph.textContent = 'Erro ao buscar tela do PC.';
      ph.classList.remove('hidden');
    }
  }

  async function loadCatalog(q = '') {
    try {
      const items = await pcAction('apps_catalog', { query: q });
      const list = $('app-catalog-list');
      list.innerHTML = '';
      (Array.isArray(items) ? items : []).forEach((item) => {
        const row = document.createElement('div');
        row.className = 'list-item';
        const main = document.createElement('div');
        main.className = 'list-item-main';
        const title = document.createElement('div');
        title.className = 'list-item-title';
        title.textContent = item.name;
        const sub = document.createElement('div');
        sub.className = 'list-item-sub';
        sub.textContent = [item.kind, item.category].filter(Boolean).join(' · ') || 'Aplicativo';
        main.append(title, sub);
        const btn = document.createElement('button');
        btn.className = 'chip-btn chip-accent';
        btn.type = 'button';
        btn.textContent = 'Abrir';
        btn.addEventListener('click', async () => {
          vibrate();
          try {
            const out = await pcAction('app_open', { name: item.name });
            toast(typeof out === 'string' ? out.slice(0, 80) : `Abrindo ${item.name}`);
          } catch (e) { toast(e.message); }
        });
        row.append(main, btn);
        list.appendChild(row);
      });
    } catch (e) { toast(e.message); }
  }

  // -- Aba Memória & Conversas -----------------------------------------------------------

  async function loadSessions() {
    try {
      const res = await apiFetch('/api/v1/voice/sessions?limit=25');
      const data = await res.json();
      const list = $('sessions-list');
      list.innerHTML = '';
      const sessions = data.sessions || [];
      if (!sessions.length) {
        list.innerHTML = '<div class="muted">Nenhuma conversa sincronizada ainda.</div>';
        return;
      }
      sessions.forEach((s) => {
        const row = document.createElement('div');
        row.className = 'list-item';
        const main = document.createElement('div');
        main.className = 'list-item-main';
        const title = document.createElement('div');
        title.className = 'list-item-title';
        title.textContent = s.title || s.id;
        const sub = document.createElement('div');
        sub.className = 'list-item-sub';
        sub.textContent = s.updated_at ? new Date(s.updated_at * 1000).toLocaleString('pt-BR') : '';
        main.append(title, sub);
        const openBtn = document.createElement('button');
        openBtn.className = 'chip-btn';
        openBtn.type = 'button';
        openBtn.textContent = 'Ver';
        openBtn.addEventListener('click', () => openSessionDetail(s.id, s.title || s.id));
        row.append(main, openBtn);
        list.appendChild(row);
      });
    } catch {}
  }

  async function openSessionDetail(chatId, title) {
    activeChatId = chatId;
    try {
      const res = await apiFetch(`/api/v1/voice/sessions/${encodeURIComponent(chatId)}`);
      const data = await res.json();
      $('session-detail-title').textContent = title;
      const box = $('session-turns');
      box.innerHTML = '';
      (data.turns || []).forEach((turn) => {
        const div = document.createElement('div');
        div.className = `msg ${turn.role === 'user' ? 'user' : 'assistant'}`;
        div.textContent = turn.content || turn.text || '';
        box.appendChild(div);
      });
      $('session-detail-card').classList.remove('hidden');
    } catch {}
  }

  async function loadMemory(q = '') {
    try {
      const res = await apiFetch(`/api/v1/voice/memory?q=${encodeURIComponent(q)}`);
      const data = await res.json();
      const st = data.stats || {};
      $('mem-stats').textContent = `Fatos: ${st.facts ?? 0} · Episódios: ${st.episodes ?? 0} · Notas Obsidian: ${st.vault_notes ?? 0}`;
      const list = $('mem-facts-list');
      list.innerHTML = '';
      (data.facts || []).forEach((f) => {
        const row = document.createElement('div');
        row.className = 'list-item';
        const main = document.createElement('div');
        main.className = 'list-item-main';
        const title = document.createElement('div');
        title.className = 'list-item-sub';
        title.style.color = '#e2e8f0';
        title.textContent = f.content || f.text || JSON.stringify(f);
        const sub = document.createElement('div');
        sub.className = 'list-item-sub';
        sub.textContent = `[${f.scope || 'geral'}] ${f.category || ''}`;
        main.append(title, sub);
        if (f.id != null) {
          const del = document.createElement('button');
          del.className = 'chip-btn';
          del.type = 'button';
          del.textContent = 'Remover';
          del.addEventListener('click', async () => {
            await apiFetch(`/api/v1/voice/memory/${f.id}`, { method: 'DELETE' });
            loadMemory($('mem-search-input').value.trim());
          });
          row.append(main, del);
        } else {
          row.append(main);
        }
        list.appendChild(row);
      });
    } catch {}
  }

  // -- Aba Ajustes -----------------------------------------------------------------------

  async function loadSettings() {
    $('set-origin').textContent = location.origin;
    updateInstallButtons();
    try {
      const wRes = await apiFetch('/minerva-remote/api/whoami');
      const w = await wRes.json();
      $('set-device').textContent = w.device_name || '--';
      $('set-host').textContent = w.hostname || '--';
      $('set-tailscale').textContent = w.tailscale_url || w.tailscale?.state || 'Pendente login';
    } catch {}
    try {
      const cRes = await apiFetch('/api/v1/voice/config');
      const c = await cRes.json();
      $('cfg-voice').value = c.voice || 'Kore';
      $('cfg-barge').checked = !!c.barge_in;
      $('cfg-wake-iso').checked = !!c.wake_isolated_only;
      $('cfg-speaker').checked = !!c.wake_speaker_gate;
    } catch {}
  }

  // -- Navegação & Bindings --------------------------------------------------------------

  function switchTab(tab) {
    vibrate(8);
    document.querySelectorAll('.tab-panel').forEach((el) => el.classList.toggle('active', el.id === `tab-${tab}`));
    document.querySelectorAll('.nav-btn').forEach((btn) => btn.classList.toggle('active', btn.dataset.tab === tab));
    if (tab === 'pc') {
      refreshTelemetry();
      loadCatalog($('app-search-input').value.trim());
    } else if (tab === 'memory') {
      loadSessions();
      loadMemory('');
    } else if (tab === 'settings') {
      loadSettings();
    }
  }

  function bindEvents() {
    // Pareamento manual
    $('pair-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const val = $('pair-token-input').value.trim();
      if (val.length < 16) {
        showPairScreen('Token inválido (deve começar com mr_).');
        return;
      }
      token = val;
      try {
        const res = await apiFetch('/minerva-remote/api/whoami');
        if (!res.ok) throw new Error('Token recusado');
        localStorage.setItem(TOKEN_KEY, token);
        initAuthedApp();
      } catch {
        showPairScreen('Token inválido ou sem conexão com o servidor.');
      }
    });

    // Navegação inferior
    document.querySelectorAll('.nav-btn').forEach((btn) => {
      btn.addEventListener('click', () => switchTab(btn.dataset.tab));
    });

    // Instalar PWA
    $('install-banner-btn').addEventListener('click', triggerInstall);
    $('settings-install-btn').addEventListener('click', triggerInstall);

    // Toggle áudio Celular vs PC
    $('mode-toggle-btn').addEventListener('click', () => {
      vibrate();
      audioMode = audioMode === 'remote' ? 'local' : 'remote';
      localStorage.setItem(AUDIO_MODE_KEY, audioMode);
      $('mode-toggle-label').textContent = audioMode === 'remote' ? 'Áudio: Celular' : 'Áudio: PC';
      if (audioMode === 'remote') {
        sendCmd({ cmd: 'remote_start' });
        toast('Áudio redirecionado para o celular (PC silencioso).');
      } else {
        stopMicCapture();
        stopPlaybackQueue();
        sendCmd({ cmd: 'remote_stop' });
        toast('Áudio devolvido para o PC.');
      }
      setConn(wsConnected ? 'online' : 'offline', audioMode === 'remote' ? 'Online · Celular' : 'Online · PC');
    });

    // Microfone principal (Contínuo / PTT)
    const micBtn = $('mic-main-btn');
    micBtn.addEventListener('click', () => {
      if (pttMode) return;
      if (audioMode === 'local') {
        vibrate();
        sendCmd({ cmd: 'toggle' });
        return;
      }
      if (micStreaming) stopMicCapture(); else startMicCapture();
    });
    micBtn.addEventListener('pointerdown', () => { if (pttMode && audioMode === 'remote') startMicCapture(); });
    ['pointerup', 'pointercancel', 'pointerleave'].forEach((evName) => {
      micBtn.addEventListener(evName, () => { if (pttMode && micStreaming) stopMicCapture(); });
    });

    $('ptt-toggle-btn').addEventListener('click', () => {
      pttMode = !pttMode;
      if (pttMode && micStreaming) stopMicCapture();
      $('ptt-toggle-btn').setAttribute('aria-pressed', String(pttMode));
      $('ptt-toggle-btn').textContent = pttMode ? 'Modo: Segurar (PTT)' : 'Modo: Contínuo';
      updateMicUi();
    });

    $('interrupt-btn').addEventListener('click', () => {
      vibrate(20);
      stopPlaybackQueue();
      sendCmd({ cmd: 'interrupt' });
    });

    // Chips rápidos & envio de texto
    document.querySelectorAll('.quick-chip').forEach((chip) => {
      chip.addEventListener('click', () => {
        const p = chip.dataset.prompt;
        if (!p) return;
        vibrate();
        ensureFeedBubble('user', p, false);
        if (audioMode === 'remote') sendCmd({ cmd: 'remote_start' });
        sendCmd({ cmd: 'text', text: p });
      });
    });

    $('text-cmd-form').addEventListener('submit', (e) => {
      e.preventDefault();
      const input = $('text-cmd-input');
      const txt = input.value.trim();
      if (!txt) return;
      input.value = '';
      ensureFeedBubble('user', txt, false);
      sendCmd({ cmd: 'text', text: txt });
    });

    // Aba PC — Tela
    $('screen-refresh-btn').addEventListener('click', () => { vibrate(); refreshScreen(); });
    $('screen-auto-btn').addEventListener('click', () => {
      const btn = $('screen-auto-btn');
      const on = btn.getAttribute('aria-pressed') !== 'true';
      btn.setAttribute('aria-pressed', String(on));
      clearInterval(screenAutoTimer);
      if (on) {
        refreshScreen();
        screenAutoTimer = setInterval(refreshScreen, 3000);
      }
    });
    $('screen-img').addEventListener('click', () => {
      if (!screenBlobUrl) return;
      $('screen-modal-img').src = screenBlobUrl;
      $('screen-modal').classList.remove('hidden');
    });
    $('screen-modal-close').addEventListener('click', () => $('screen-modal').classList.add('hidden'));

    // Volume & Mídia
    let volTimer = null;
    $('vol-slider').addEventListener('input', (e) => {
      const val = Number(e.target.value);
      $('vol-value').textContent = `${val}%`;
      clearTimeout(volTimer);
      volTimer = setTimeout(() => {
        pcAction('volume', { action: 'set', value: val }).catch((err) => toast(err.message));
      }, 160);
    });
    $('vol-mute-btn').addEventListener('click', async () => {
      vibrate();
      await pcAction('volume', { action: 'toggle' }).catch(() => {});
      refreshTelemetry();
    });
    document.querySelectorAll('[data-media]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        vibrate();
        try {
          await pcAction('media', { action: btn.dataset.media });
          setTimeout(refreshTelemetry, 300);
        } catch (e) { toast(e.message); }
      });
    });
    document.querySelectorAll('[data-wmusic]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        vibrate();
        const box = $('media-output');
        try {
          const out = await pcAction('wallpaper_music', { action: btn.dataset.wmusic });
          box.textContent = fmtResult(out);
          box.classList.remove('hidden');
        } catch (e) { toast(e.message); }
      });
    });

    // Ações rápidas
    const showQuick = (txt) => {
      const box = $('quick-output');
      box.textContent = fmtResult(txt);
      box.classList.remove('hidden');
    };
    document.querySelectorAll('[data-routine]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        vibrate();
        try { showQuick(await pcAction('routine', { action: 'apply', name: btn.dataset.routine })); }
        catch (e) { toast(e.message); }
      });
    });
    document.querySelector('[data-routine-undo]').addEventListener('click', async () => {
      vibrate();
      try { showQuick(await pcAction('routine', { action: 'undo' })); }
      catch (e) { toast(e.message); }
    });
    $('btn-dnd').addEventListener('click', async () => {
      vibrate();
      try { showQuick(await pcAction('dnd', { action: 'toggle' })); }
      catch (e) { toast(e.message); }
    });
    $('btn-wake-orb').addEventListener('click', async () => {
      vibrate();
      try { showQuick(await pcAction('wake_pc_orb')); }
      catch (e) { toast(e.message); }
    });
    $('btn-weather').addEventListener('click', async () => {
      vibrate();
      try { showQuick(await pcAction('weather')); }
      catch (e) { toast(e.message); }
    });
    $('btn-lock-pc').addEventListener('click', async () => {
      const now = Date.now();
      if (now > lockConfirmUntil) {
        lockConfirmUntil = now + 4000;
        toast('Toque novamente em Bloquear PC para confirmar.');
        return;
      }
      lockConfirmUntil = 0;
      vibrate(30);
      try { showQuick(await pcAction('lock_screen', { confirm: true })); }
      catch (e) { toast(e.message); }
    });

    // Apps & Agentes
    $('apps-refresh-btn').addEventListener('click', async () => {
      vibrate();
      try { $('open-apps-out').textContent = fmtResult(await pcAction('apps_open')); }
      catch (e) { toast(e.message); }
    });
    $('app-search-btn').addEventListener('click', () => loadCatalog($('app-search-input').value.trim()));
    $('app-search-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); loadCatalog(e.target.value.trim()); }
    });
    $('agents-refresh-btn').addEventListener('click', async () => {
      vibrate();
      try { $('agents-output').textContent = fmtResult(await pcAction('agents_status', { include_recent: true })); }
      catch (e) { toast(e.message); }
    });

    // WhatsApp
    document.querySelectorAll('[data-wa-acc]').forEach((btn) => {
      btn.addEventListener('click', () => {
        selectedWaAccount = btn.dataset.waAcc;
        document.querySelectorAll('[data-wa-acc]').forEach((b) => b.classList.toggle('active', b === btn));
      });
    });
    $('wa-peek-btn').addEventListener('click', async () => {
      vibrate();
      $('wa-peek-out').textContent = 'Espiando sem visualizar...';
      try {
        $('wa-peek-out').textContent = fmtResult(await pcAction('whatsapp_peek', { account: selectedWaAccount, limit: 25 }));
      } catch (e) { $('wa-peek-out').textContent = e.message; }
    });
    $('wa-contacts-btn').addEventListener('click', async () => {
      vibrate();
      const box = $('wa-contacts-out');
      box.classList.remove('hidden');
      box.textContent = 'Carregando contatos...';
      try {
        box.textContent = fmtResult(await pcAction('whatsapp_contacts', { query: $('wa-target-input').value.trim() }));
      } catch (e) { box.textContent = e.message; }
    });
    $('wa-send-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const target = $('wa-target-input').value.trim();
      const kind = $('wa-target-type').value;
      const msg = $('wa-msg-input').value.trim();
      if (!target || !msg) { toast('Informe destinatário e mensagem.'); return; }
      const params = { message: msg, account: selectedWaAccount === 'all' ? '' : selectedWaAccount };
      params[kind] = target;
      const outBox = $('wa-send-out');
      outBox.classList.remove('hidden');
      outBox.textContent = 'Enviando...';
      try {
        outBox.textContent = fmtResult(await pcAction('whatsapp_send', params));
        $('wa-msg-input').value = '';
        toast('Mensagem enviada!');
      } catch (err) { outBox.textContent = err.message; }
    });

    // Memória & Sessões
    document.querySelectorAll('[data-mem-sub]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const sub = btn.dataset.memSub;
        document.querySelectorAll('[data-mem-sub]').forEach((b) => b.classList.toggle('active', b === btn));
        $('sub-sessions').classList.toggle('hidden', sub !== 'sessions');
        $('sub-facts').classList.toggle('hidden', sub !== 'facts');
      });
    });
    $('sessions-refresh-btn').addEventListener('click', loadSessions);
    $('new-chat-btn').addEventListener('click', async () => {
      await apiFetch('/api/v1/voice/sessions/new', { method: 'POST' });
      toast('Nova conversa iniciada!');
      loadSessions();
    });
    $('session-resume-btn').addEventListener('click', () => {
      if (!activeChatId) return;
      sendCmd({ cmd: 'set_chat', chat_id: activeChatId });
      toast('Conversa retomada na Minerva Voz!');
      switchTab('voice');
    });
    $('mem-search-btn').addEventListener('click', () => loadMemory($('mem-search-input').value.trim()));
    $('mem-reindex-btn').addEventListener('click', async () => {
      toast('Reindexando Obsidian Vault...');
      await apiFetch('/api/v1/voice/memory/reindex', { method: 'POST' });
      loadMemory($('mem-search-input').value.trim());
    });
    $('mem-add-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const content = $('mem-add-input').value.trim();
      if (!content) return;
      await apiFetch('/api/v1/voice/memory', {
        method: 'POST',
        body: { content, scope: $('mem-scope-select').value },
      });
      $('mem-add-input').value = '';
      toast('Fato salvo na memória!');
      loadMemory($('mem-search-input').value.trim());
    });

    // Ajustes
    $('cfg-save-btn').addEventListener('click', async () => {
      try {
        await apiFetch('/api/v1/voice/config', {
          method: 'POST',
          body: {
            voice: $('cfg-voice').value,
            barge_in: $('cfg-barge').checked,
            wake_isolated_only: $('cfg-wake-iso').checked,
            wake_speaker_gate: $('cfg-speaker').checked,
          },
        });
        $('cfg-status').textContent = 'Preferências aplicadas!';
        toast('Configuração salva.');
      } catch (e) { $('cfg-status').textContent = e.message; }
    });
    $('settings-logout-btn').addEventListener('click', () => {
      localStorage.removeItem(TOKEN_KEY);
      token = '';
      showPairScreen('Dispositivo desconectado.');
    });
  }

  function initAuthedApp() {
    showAppShell();
    $('mode-toggle-label').textContent = audioMode === 'remote' ? 'Áudio: Celular' : 'Áudio: PC';
    updateInstallButtons();
    connectWS();
    refreshTelemetry();
    clearInterval(telemetryTimer);
    telemetryTimer = setInterval(refreshTelemetry, 8000);
    const hashTab = (location.hash || '').replace('#', '');
    if (['voice', 'pc', 'whatsapp', 'memory', 'settings'].includes(hashTab)) {
      switchTab(hashTab);
    }
  }

  // Boot
  registerSW();
  bootstrapTokenFromUrl();
  bindEvents();
  startOrbLoop();
  if (token) initAuthedApp();
  else showPairScreen();
})();

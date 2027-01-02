/* Minerva (/minerva-remote/) — cliente PWA fiel a /voice + Minerva Resonance Core WebGL. */
import { MinervaOrb } from '/minerva-remote/orb.js';
import { MinervaSound } from '/minerva-remote/sound.js';

const TOKEN_KEY = 'minerva_remote_token';
const AUDIO_MODE_KEY = 'minerva_remote_audio_mode';
const PTT_KEY = 'minerva_remote_ptt';
const SFX_KEY = 'minerva_remote_sfx';
const IN_RATE = 16000;
const OUT_RATE = 24000;

const $ = (id) => document.getElementById(id);

const STATE_LABELS = {
  off: 'Desligado',
  starting: 'Iniciando…',
  idle: 'Pausado',
  standby: 'Em espera',
  listening: 'Ouvindo',
  thinking: 'Pensando…',
  tool_call: 'Agindo…',
  speaking: 'Falando',
};

// Estado
let token = '';
let audioMode = localStorage.getItem(AUDIO_MODE_KEY) || 'remote';
let pttMode = localStorage.getItem(PTT_KEY) === '1';
let sfxEnabled = localStorage.getItem(SFX_KEY) !== '0';
const sfx = new MinervaSound(sfxEnabled);
let currentTab = 'orb';
let ws = null;
let wsConnected = false;
let reconnectTimer = null;
let reconnectAttempt = 0;
let voiceState = 'off';
let micOpen = false;
let micStreaming = false;
let transcript = [];
let partialText = '';
let toolSteps = [];
let agentLogs = [];
let activeChatId = '';
let sessionKind = 'all';
let sessionsCache = [];
let selectedWaAcc = 'all';
let screenVisible = false;
let screenAutoTimer = null;
let screenBlobUrl = null;
let telemetryTimer = null;
let deferredInstallPrompt = null;
let wakeLock = null;
let pendingConfirm = { key: '', until: 0 };

// Áudio
let captureCtx = null;
let micStream = null;
let captureSource = null;
let captureNode = null;
let analyser = null;
let analyserBuf = null;
let playCtx = null;
let nextPlayTime = 0;
let activeSources = [];

// Orbe real da Minerva
const orb = new MinervaOrb($('orb-canvas'), { particles: 900 });

// -- Helpers -----------------------------------------------------------------------------

function vibrate(ms = 12) {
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

function needConfirm(key, promptText) {
  const now = Date.now();
  if (pendingConfirm.key === key && now < pendingConfirm.until) {
    pendingConfirm = { key: '', until: 0 };
    return true;
  }
  pendingConfirm = { key, until: now + 4500 };
  toast(promptText, 3500);
  return false;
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
    showPairScreen('Token inválido ou revogado. Gere um novo link no computador.');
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
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
  return data.result;
}

function fmtDate(ts) {
  if (!ts) return '';
  return new Date(ts * 1000).toLocaleString('pt-BR', {
    day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit',
  });
}

function fmtTime(ts) {
  if (!ts) return '';
  return new Date(ts * 1000).toLocaleTimeString('pt-BR', {
    hour: '2-digit', minute: '2-digit', second: '2-digit',
  });
}

function fmtRaw(val) {
  if (val == null) return '';
  return typeof val === 'string' ? val : JSON.stringify(val, null, 2);
}

// -- Token & Telas -----------------------------------------------------------------------

function bootstrapToken() {
  const url = new URL(location.href);
  const urlTok = url.searchParams.get('remote_token');
  if (urlTok && urlTok.trim().length >= 16) {
    token = urlTok.trim();
    localStorage.setItem(TOKEN_KEY, token);
    url.searchParams.delete('remote_token');
    history.replaceState({}, '', `/minerva-remote/${url.search}${url.hash}`);
  } else {
    token = (localStorage.getItem(TOKEN_KEY) || '').trim();
  }
}

function showPairScreen(err = '') {
  $('app-shell').classList.add('hidden');
  $('pair-screen').classList.remove('hidden');
  $('pair-screen').setAttribute('aria-hidden', 'false');
  const errEl = $('pair-error');
  errEl.textContent = err;
  errEl.classList.toggle('hidden', !err);
  stopMicCapture();
  if (ws) { try { ws.close(); } catch {} ws = null; }
  clearInterval(telemetryTimer);
  clearInterval(screenAutoTimer);
}

function showApp() {
  $('pair-screen').classList.add('hidden');
  $('pair-screen').setAttribute('aria-hidden', 'true');
  $('app-shell').classList.remove('hidden');
}

// -- PWA ---------------------------------------------------------------------------------

function registerSW() {
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/minerva-remote/sw.js', { scope: '/minerva-remote/' }).catch(() => {});
  }
}

function isStandalone() {
  return window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;
}

function updateInstallUi() {
  const canInstall = !!deferredInstallPrompt && !isStandalone();
  $('install-top-btn').classList.toggle('hidden', !canInstall);
  $('settings-install-btn').classList.toggle('hidden', !canInstall);
  $('set-standalone').textContent = isStandalone() ? 'Aplicativo instalado' : 'Navegador';
}

window.addEventListener('beforeinstallprompt', (e) => {
  e.preventDefault();
  deferredInstallPrompt = e;
  updateInstallUi();
});
window.addEventListener('appinstalled', () => {
  deferredInstallPrompt = null;
  updateInstallUi();
  toast('Minerva instalada.');
});

async function promptInstall() {
  if (!deferredInstallPrompt) return;
  deferredInstallPrompt.prompt();
  await deferredInstallPrompt.userChoice.catch(() => {});
  deferredInstallPrompt = null;
  updateInstallUi();
}

// -- UI de Estado, Transcrição e Logs ----------------------------------------------------

function renderState(detail = '') {
  const badge = $('state-badge');
  badge.className = `state-badge ${voiceState}`;
  let label = STATE_LABELS[voiceState] || voiceState;
  if (voiceState === 'tool_call' && detail) label = detail;
  else if (voiceState === 'thinking' && detail) label = detail;
  else if (!wsConnected && voiceState === 'off') label = 'Reconectando…';
  $('state-label').textContent = label;
  $('state-dot').classList.toggle('on', micOpen || micStreaming || voiceState === 'listening' || voiceState === 'speaking');
  $('mic-btn').classList.toggle('active', micStreaming || (audioMode === 'local' && micOpen));
  $('interrupt-btn').classList.toggle('hidden', !['speaking', 'thinking'].includes(voiceState) && activeSources.length === 0);
}

function setError(msg) {
  const el = $('error-banner');
  if (!msg) {
    el.classList.add('hidden');
    el.textContent = '';
    return;
  }
  el.textContent = msg;
  el.classList.remove('hidden');
}

function renderSteps() {
  const row = $('steps-row');
  row.innerHTML = '';
  if (!toolSteps.length) {
    row.classList.add('hidden');
    return;
  }
  toolSteps.forEach((step) => {
    const s = document.createElement('span');
    s.className = 'step-pill';
    s.textContent = step;
    row.appendChild(s);
  });
  row.classList.remove('hidden');
}

function renderTranscript() {
  const card = $('transcript-card');
  const hasContent = transcript.length > 0 || !!partialText;
  card.classList.toggle('hidden', !hasContent || currentTab !== 'orb');
  if (!hasContent) return;
  card.innerHTML = '';

  const appendMsg = (role, text) => {
    const wrap = document.createElement('div');
    wrap.className = `msg ${role === 'user' ? 'msg-user' : 'msg-assistant'}`;
    const sp = document.createElement('span');
    sp.className = `speaker${role === 'assistant' ? ' accent' : ''}`;
    sp.textContent = role === 'user' ? 'Você' : 'Minerva';
    const p = document.createElement('p');
    p.className = 'msg-text';
    p.textContent = text;
    wrap.append(sp, p);
    card.appendChild(wrap);
  };

  transcript.forEach((line) => appendMsg(line.role, line.text));
  if (partialText) appendMsg('assistant', partialText);
  card.scrollTop = card.scrollHeight;
}

function renderLogs() {
  const box = $('agent-log-list');
  if (!agentLogs.length) {
    box.innerHTML = '<p class="meta-line">Sem registros recentes.</p>';
    return;
  }
  box.innerHTML = '';
  agentLogs.slice(-40).reverse().forEach((entry) => {
    const row = document.createElement('div');
    row.className = `log-row${entry.level === 'error' ? ' error' : ''}`;
    const ts = document.createElement('span');
    ts.className = 'log-ts';
    ts.textContent = fmtTime(entry.ts);
    const msg = document.createElement('span');
    msg.textContent = entry.msg || '';
    row.append(ts, msg);
    box.appendChild(row);
  });
}

// -- WebSocket (paridade total com src/lib/stores/voice.ts) ------------------------------

function wsUrl() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${location.host}/api/v1/voice/remote`;
}

function connectWS() {
  if (!token) return;
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
  clearTimeout(reconnectTimer);

  const sock = new WebSocket(wsUrl());
  sock.binaryType = 'arraybuffer';
  ws = sock;

  sock.addEventListener('open', () => {
    reconnectAttempt = 0;
    wsConnected = true;
    sock.send(JSON.stringify({
      type: 'auth',
      device_token: token,
      audio_mode: audioMode,
    }));
    setError('');
    renderState();
  });

  sock.addEventListener('message', (ev) => {
    if (ev.data instanceof ArrayBuffer) {
      if (audioMode === 'remote') playPcm24(ev.data);
      return;
    }
    for (const line of String(ev.data).split('\n')) {
      if (!line.trim()) continue;
      let parsed = null;
      try { parsed = JSON.parse(line); } catch { continue; }
      handleEvent(parsed);
    }
  });

  sock.addEventListener('close', (ev) => {
    if (ws === sock) ws = null;
    wsConnected = false;
    if (ev.code === 4003) {
      showPairScreen('Dispositivo não autorizado ou token revogado.');
      return;
    }
    voiceState = 'off';
    orb.setState('off');
    renderState();
    const delay = Math.min(12000, 900 * Math.pow(1.6, reconnectAttempt++));
    reconnectTimer = setTimeout(connectWS, delay);
  });
}

function sendCmd(obj) {
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    toast('Sem conexão com o computador.');
    return false;
  }
  ws.send(JSON.stringify(obj));
  return true;
}

function handleEvent(ev) {
  if (!ev || typeof ev !== 'object') return;
  switch (ev.t) {
    case 'snapshot':
      voiceState = ev.state || 'idle';
      micOpen = !!ev.mic;
      transcript = (ev.transcript || []).map((x) => ({ role: x.role, text: x.text }));
      partialText = '';
      agentLogs = ev.logs || [];
      if (ev.chat_id) activeChatId = ev.chat_id;
      if (typeof ev.voice === 'string') $('cfg-voice').value = ev.voice;
      if (typeof ev.barge_in === 'boolean') $('cfg-barge').checked = ev.barge_in;
      if (typeof ev.wake_isolated_only === 'boolean') $('cfg-wake-iso').checked = ev.wake_isolated_only;
      if (typeof ev.wake_speaker_gate === 'boolean') $('cfg-speaker').checked = ev.wake_speaker_gate;
      orb.setState(voiceState);
      renderState(ev.detail || '');
      renderTranscript();
      renderLogs();
      break;
    case 'state': {
      const prevState = voiceState;
      voiceState = ev.state || 'idle';
      micOpen = !!ev.mic;
      if (voiceState === 'tool_call' && ev.detail) {
        toolSteps = [...toolSteps.filter((x) => x !== ev.detail), ev.detail].slice(-6);
        if (prevState !== 'tool_call') sfx.playTool();
      } else if (voiceState === 'listening' || voiceState === 'standby') {
        toolSteps = [];
      }
      if (voiceState === 'listening') {
        setError('');
        stopPlayback();
      }
      orb.setState(voiceState);
      renderState(ev.detail || '');
      renderSteps();
      break;
    }
    case 'wake':
      partialText = '';
      toolSteps = [];
      setError('');
      voiceState = 'listening';
      orb.setState('listening');
      orb.pulse(0.95);
      sfx.playWake();
      renderState();
      renderSteps();
      renderTranscript();
      break;
    case 'bye':
      stopPlayback();
      partialText = '';
      toolSteps = [];
      voiceState = 'standby';
      orb.setState('standby');
      sfx.playSleep();
      renderState();
      renderSteps();
      renderTranscript();
      break;
    case 'mic':
      micOpen = !!ev.ok;
      if (!ev.ok) setError('Microfone desconectado no computador.');
      renderState();
      break;
    case 'level':
      orb.pushLevel(ev.level || 0, ev.bins || []);
      break;
    case 'transcript': {
      const line = { role: ev.role, text: ev.text || '', partial: !!ev.partial };
      if (
        (ev.update || ev.partial) &&
        transcript.length > 0 &&
        transcript[transcript.length - 1].role === 'user' &&
        (ev.update || transcript[transcript.length - 1].partial)
      ) {
        transcript[transcript.length - 1] = line;
      } else if (line.text.trim()) {
        transcript.push(line);
      }
      transcript = transcript.slice(-60);
      partialText = '';
      renderTranscript();
      break;
    }
    case 'reply_start':
      partialText = '';
      renderTranscript();
      break;
    case 'reply':
      // Protocolo real de minerva_voice: ev.delta
      partialText += typeof ev.delta === 'string' ? ev.delta : (ev.text || '');
      renderTranscript();
      break;
    case 'reply_done': {
      const finalTxt = (ev.text || '').trim();
      if (finalTxt) {
        if (transcript.length > 0 && transcript[transcript.length - 1].role === 'assistant' && transcript[transcript.length - 1].partial) {
          transcript[transcript.length - 1] = { role: 'assistant', text: finalTxt };
        } else {
          transcript.push({ role: 'assistant', text: finalTxt });
        }
        transcript = transcript.slice(-60);
      }
      partialText = '';
      renderTranscript();
      break;
    }
    case 'chat_synced':
      if (ev.chat_id) activeChatId = ev.chat_id;
      break;
    case 'log':
      agentLogs = [...agentLogs, { ts: ev.ts, level: ev.level, msg: ev.msg }].slice(-120);
      if (currentTab === 'settings') renderLogs();
      break;
    case 'action_error':
    case 'error':
      setError(ev.msg || 'A Minerva encontrou um problema.');
      break;
  }
}

// -- Áudio PCM16 (16 kHz captura ↔ 24 kHz reprodução) ------------------------------------

function ensurePlayCtx() {
  if (!playCtx) {
    const AC = window.AudioContext || window.webkitAudioContext;
    playCtx = new AC({ sampleRate: OUT_RATE });
  }
  if (playCtx.state === 'suspended') playCtx.resume().catch(() => {});
}

function stopPlayback() {
  for (const s of activeSources) { try { s.stop(); } catch {} }
  activeSources = [];
  if (playCtx) nextPlayTime = playCtx.currentTime;
}

function playPcm24(buf) {
  if (!buf || buf.byteLength < 2) return;
  ensurePlayCtx();
  const pcm = new Int16Array(buf);
  const f32 = new Float32Array(pcm.length);
  let sumSq = 0;
  for (let i = 0; i < pcm.length; i++) {
    const v = pcm[i] / 32768;
    f32[i] = v;
    sumSq += v * v;
  }
  const rms = Math.sqrt(sumSq / f32.length);
  orb.pushLevel(Math.min(1, rms * 3.2), []);

  const audioBuf = playCtx.createBuffer(1, f32.length, OUT_RATE);
  audioBuf.getChannelData(0).set(f32);
  const src = playCtx.createBufferSource();
  src.buffer = audioBuf;
  src.connect(playCtx.destination);
  const now = playCtx.currentTime;
  if (nextPlayTime < now) nextPlayTime = now + 0.03;
  src.start(nextPlayTime);
  nextPlayTime += audioBuf.duration;
  activeSources.push(src);
  src.addEventListener('ended', () => {
    activeSources = activeSources.filter((x) => x !== src);
    renderState();
  });
}

function floatTo16kPcm(floatBuf, inRate) {
  const ratio = inRate / IN_RATE;
  const outLen = Math.max(1, Math.floor(floatBuf.length / ratio));
  const out = new Int16Array(outLen);
  let sumSq = 0;
  for (let i = 0; i < outLen; i++) {
    const start = Math.floor(i * ratio);
    const end = Math.min(floatBuf.length, Math.floor((i + 1) * ratio) || start + 1);
    let acc = 0;
    let cnt = 0;
    for (let j = start; j < end; j++) { acc += floatBuf[j]; cnt++; }
    const s = Math.max(-1, Math.min(1, cnt ? acc / cnt : floatBuf[start] || 0));
    out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
    sumSq += s * s;
  }
  return { buffer: out.buffer, rms: Math.sqrt(sumSq / outLen) };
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
    setError('Microfone exige HTTPS (Tailscale).');
    return;
  }
  if (!wsConnected) {
    connectWS();
    toast('Reconectando ao computador…');
    return;
  }
  ensurePlayCtx();
  try {
    micStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
  } catch {
    setError('Permissão de microfone negada.');
    return;
  }

  const AC = window.AudioContext || window.webkitAudioContext;
  captureCtx = new AC();
  if (captureCtx.state === 'suspended') await captureCtx.resume().catch(() => {});
  captureSource = captureCtx.createMediaStreamSource(micStream);
  analyser = captureCtx.createAnalyser();
  analyser.fftSize = 64;
  analyserBuf = new Uint8Array(analyser.frequencyBinCount);
  captureSource.connect(analyser);

  const inRate = captureCtx.sampleRate;
  const onChunk = (f32) => {
    if (!micStreaming || !ws || ws.readyState !== WebSocket.OPEN || audioMode !== 'remote') return;
    const { buffer, rms } = floatTo16kPcm(f32, inRate);
    const bins = [];
    if (analyser && analyserBuf) {
      analyser.getByteFrequencyData(analyserBuf);
      for (let i = 0; i < analyserBuf.length; i++) bins.push(analyserBuf[i] / 255);
    }
    orb.pushLevel(Math.min(1, rms * 4.5), bins);
    ws.send(buffer);
  };

  try {
    if (captureCtx.audioWorklet) {
      const code = `class PcmCap extends AudioWorkletProcessor {
        process(inputs) {
          const ch = inputs[0] && inputs[0][0];
          if (ch && ch.length) this.port.postMessage(ch);
          return true;
        }
      } registerProcessor('pcm-cap', PcmCap);`;
      const blobUrl = URL.createObjectURL(new Blob([code], { type: 'application/javascript' }));
      await captureCtx.audioWorklet.addModule(blobUrl);
      URL.revokeObjectURL(blobUrl);
      captureNode = new AudioWorkletNode(captureCtx, 'pcm-cap');
      captureNode.port.onmessage = (e) => onChunk(e.data);
      captureSource.connect(captureNode);
    } else {
      throw new Error('fallback');
    }
  } catch {
    const sp = captureCtx.createScriptProcessor(4096, 1, 1);
    sp.onaudioprocess = (e) => onChunk(e.inputBuffer.getChannelData(0));
    captureSource.connect(sp);
    sp.connect(captureCtx.destination);
    captureNode = sp;
  }

  micStreaming = true;
  vibrate();
  await acquireWakeLock();
  sendCmd({ cmd: 'remote_start' });
  sendCmd({ cmd: 'listen' });
  renderState();
}

function stopMicCapture() {
  micStreaming = false;
  releaseWakeLock();
  if (captureNode) { try { captureNode.disconnect(); } catch {} captureNode = null; }
  if (captureSource) { try { captureSource.disconnect(); } catch {} captureSource = null; }
  if (analyser) { try { analyser.disconnect(); } catch {} analyser = null; }
  if (captureCtx) { try { captureCtx.close(); } catch {} captureCtx = null; }
  if (micStream) { micStream.getTracks().forEach((tr) => tr.stop()); micStream = null; }
  renderState();
}

// -- Controle & Telemetria ---------------------------------------------------------------

function setSvcBadge(elId, state) {
  const el = $(elId);
  if (!el) return;
  const active = state === 'active';
  el.textContent = active ? 'ativo' : (state === 'inactive' ? 'parado' : state || '—');
  el.className = `svc-state ${active ? 'ok' : 'bad'}`;
}

async function refreshTelemetry() {
  try {
    const res = await apiFetch('/minerva-remote/api/telemetry');
    const d = await res.json();
    if (!d.ok) return;
    $('t-cpu').textContent = `${Math.round(d.cpu_percent ?? 0)}%`;
    $('t-ram').textContent = d.memory ? `${Math.round(d.memory.percent)}%` : '—';
    $('t-bat').textContent = d.battery ? `${d.battery.percent}%` : 'AC';
    $('t-net').textContent = d.tailscale?.state === 'Running' ? 'Tailscale' : 'Local';

    if (d.services) {
      setSvcBadge('svc-pipeline', d.services.pipeline);
      setSvcBadge('svc-orbe', d.services.orbe);
      setSvcBadge('svc-backend', d.services.backend);
      setSvcBadge('svc-jarvis', d.services.jarvis);
      $('set-linger').textContent = d.services.linger ? 'Ativo (always-on)' : 'Desativado';
    }
    if (d.tailscale) {
      $('set-tailscale').textContent = d.tailscale.url ? 'Ativo' : (d.tailscale.state || 'Inativo');
    }
    if (d.volume) {
      $('vol-slider').value = String(Math.min(100, d.volume.percent));
      $('vol-value').textContent = `${d.volume.percent}%`;
      $('vol-mute-btn').textContent = d.volume.muted ? 'Com som' : 'Mudo';
    }
    if (d.media?.title) {
      const prefix = d.media.status === 'Playing' ? 'Tocando: ' : 'Pausado: ';
      $('media-track').textContent = `${prefix}${d.media.title}${d.media.artist ? ' — ' + d.media.artist : ''}`;
    } else {
      $('media-track').textContent = 'Nada reproduzindo';
    }
  } catch {}
}

async function refreshScreen() {
  const box = $('screen-box');
  const img = $('screen-img');
  const msg = $('screen-msg');
  try {
    const res = await apiFetch('/minerva-remote/api/screen');
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      msg.textContent = err.detail || 'Tela indisponível.';
      msg.classList.remove('hidden');
      box.classList.add('hidden');
      return;
    }
    const blob = await res.blob();
    if (screenBlobUrl) URL.revokeObjectURL(screenBlobUrl);
    screenBlobUrl = URL.createObjectURL(blob);
    img.src = screenBlobUrl;
    msg.classList.add('hidden');
    box.classList.remove('hidden');
    if (!$('screen-modal').classList.contains('hidden')) $('screen-modal-img').src = screenBlobUrl;
  } catch {
    msg.textContent = 'Não foi possível capturar a tela.';
    msg.classList.remove('hidden');
  }
}

function renderPlaylists(result) {
  const list = $('playlists-list');
  const raw = $('playlists-raw');
  list.innerHTML = '';
  const text = fmtRaw(result).trim();
  // Tenta extrair nomes de playlists por linha; se não parecer lista limpa, mostra raw
  const lines = text.split('\n').map((l) => l.replace(/^[-*•\d.)\s]+/, '').trim()).filter(Boolean);
  if (lines.length && lines.length <= 20 && lines.every((l) => l.length < 70)) {
    raw.classList.add('hidden');
    lines.forEach((line) => {
      const name = line.split(/\s+\(|\s+—|\s+-/)[0].trim();
      const row = document.createElement('div');
      row.className = 'list-row';
      const title = document.createElement('span');
      title.className = 'list-title';
      title.textContent = line;
      const btn = document.createElement('button');
      btn.className = 'btn-ghost';
      btn.type = 'button';
      btn.textContent = 'Tocar';
      btn.addEventListener('click', async () => {
        vibrate();
        try {
          await pcAction('wallpaper_music', { action: 'play_playlist', playlist: name });
          toast(`Playlist: ${name}`);
          setTimeout(refreshTelemetry, 400);
        } catch (e) { toast(e.message); }
      });
      row.append(title, btn);
      list.appendChild(row);
    });
  } else {
    raw.textContent = text || 'Nenhuma playlist encontrada.';
    raw.classList.remove('hidden');
  }
}

function renderWaPeek(result) {
  const list = $('wa-messages-list');
  const raw = $('wa-raw');
  list.innerHTML = '';
  const text = fmtRaw(result).trim();
  if (!text) {
    raw.textContent = 'Nenhuma notificação nova.';
    raw.classList.remove('hidden');
    return;
  }
  const lines = text.split('\n').map((l) => l.trim()).filter(Boolean);
  const parsed = lines.filter((l) => l.startsWith('-') || l.startsWith('•') || l.includes(':'));
  if (parsed.length && parsed.length <= 30) {
    raw.classList.add('hidden');
    parsed.forEach((line) => {
      const clean = line.replace(/^[-•*]\s*/, '');
      const idx = clean.indexOf(':');
      const row = document.createElement('div');
      row.className = 'list-row';
      const main = document.createElement('div');
      main.className = 'list-main';
      if (idx > 0 && idx < 40) {
        const who = document.createElement('span');
        who.className = 'list-title';
        who.textContent = clean.slice(0, idx).trim();
        const body = document.createElement('span');
        body.className = 'list-meta';
        body.textContent = clean.slice(idx + 1).trim();
        main.append(who, body);
      } else {
        const body = document.createElement('span');
        body.className = 'list-title';
        body.textContent = clean;
        main.append(body);
      }
      row.appendChild(main);
      list.appendChild(row);
    });
  } else {
    raw.textContent = text;
    raw.classList.remove('hidden');
  }
}

async function loadCatalog(q = '') {
  try {
    const items = await pcAction('apps_catalog', { query: q });
    const list = $('app-catalog-list');
    list.innerHTML = '';
    (Array.isArray(items) ? items : []).forEach((item) => {
      const row = document.createElement('div');
      row.className = 'list-row';
      const main = document.createElement('div');
      main.className = 'list-main';
      const title = document.createElement('span');
      title.className = 'list-title';
      title.textContent = item.name;
      const meta = document.createElement('span');
      meta.className = 'list-meta';
      meta.textContent = [item.kind, item.category].filter(Boolean).join(' · ') || 'aplicativo';
      main.append(title, meta);
      const btn = document.createElement('button');
      btn.className = 'btn-ghost';
      btn.type = 'button';
      btn.textContent = 'Abrir';
      btn.addEventListener('click', async () => {
        vibrate();
        try {
          await pcAction('app_open', { name: item.name });
          toast(`Abrindo ${item.name}`);
        } catch (e) { toast(e.message); }
      });
      row.append(main, btn);
      list.appendChild(row);
    });
  } catch (e) { toast(e.message); }
}

// -- Conversas (estilo ChatGPT: agrupamento temporal + filtro Todas | Voz | Chat) -------

function groupSessionsByDate(items) {
  const now = new Date();
  const startToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime() / 1000;
  const startYesterday = startToday - 86400;
  const start7d = startToday - 6 * 86400;
  const startMonth = new Date(now.getFullYear(), now.getMonth(), 1).getTime() / 1000;
  const buckets = [
    ['Hoje', []],
    ['Ontem', []],
    ['Últimos 7 dias', []],
    ['Este mês', []],
    ['Anteriores', []],
  ];
  for (const s of items) {
    const ts = s.updated_at || 0;
    if (ts >= startToday) buckets[0][1].push(s);
    else if (ts >= startYesterday) buckets[1][1].push(s);
    else if (ts >= start7d) buckets[2][1].push(s);
    else if (ts >= startMonth) buckets[3][1].push(s);
    else buckets[4][1].push(s);
  }
  return buckets.filter(([, arr]) => arr.length > 0);
}

function renderSessionsList() {
  const list = $('sessions-list');
  const q = ($('sessions-search-input')?.value || '').trim().toLowerCase();
  const filtered = q
    ? sessionsCache.filter((s) => (s.title || '').toLowerCase().includes(q))
    : sessionsCache;

  list.innerHTML = '';
  const groups = groupSessionsByDate(filtered);
  if (!groups.length) {
    const msg = q
      ? 'Nenhuma conversa encontrada.'
      : sessionKind === 'voice'
        ? 'Nenhuma conversa da Minerva Voz.'
        : sessionKind === 'chat'
          ? 'Nenhuma conversa do Minerva Chat.'
          : 'Nenhuma conversa salva ainda.';
    list.innerHTML = `<p class="meta-line" style="padding: 16px 12px;">${msg}</p>`;
    return;
  }

  for (const [label, items] of groups) {
    const groupEl = document.createElement('div');
    groupEl.className = 'session-group';
    const head = document.createElement('div');
    head.className = 'group-label';
    head.textContent = label;
    groupEl.appendChild(head);

    for (const s of items) {
      const btn = document.createElement('button');
      btn.className = `session-row${s.id === activeChatId ? ' active' : ''}`;
      btn.type = 'button';
      if (s.is_voice && sessionKind !== 'voice') {
        const ic = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        ic.setAttribute('viewBox', '0 0 16 16');
        ic.setAttribute('fill', 'none');
        ic.setAttribute('stroke', 'currentColor');
        ic.setAttribute('stroke-width', '1.6');
        ic.setAttribute('stroke-linecap', 'round');
        ic.setAttribute('stroke-linejoin', 'round');
        ic.setAttribute('class', 'session-ic');
        ic.innerHTML = '<rect x="5.75" y="2" width="4.5" height="7.5" rx="2.25"/><path d="M3.5 7.75a4.5 4.5 0 0 0 9 0M8 12.25V14"/>';
        btn.appendChild(ic);
      }
      const title = document.createElement('span');
      title.className = 'session-title';
      title.textContent = s.title || 'Sem título';
      btn.appendChild(title);
      btn.addEventListener('click', () => openSession(s));
      groupEl.appendChild(btn);
    }
    list.appendChild(groupEl);
  }
}

async function loadSessions(kind = sessionKind) {
  sessionKind = kind;
  document.querySelectorAll('[data-sess-kind]').forEach((b) => {
    b.classList.toggle('active', b.dataset.sessKind === sessionKind);
  });
  try {
    const res = await apiFetch(`/api/v1/voice/sessions?limit=80&kind=${encodeURIComponent(sessionKind)}`);
    const data = await res.json();
    sessionsCache = data.sessions || [];
    renderSessionsList();
  } catch {
    $('sessions-list').innerHTML = '<p class="meta-line" style="padding: 16px 12px;">Não foi possível carregar as conversas.</p>';
  }
}

async function openSession(sess) {
  activeChatId = sess.id;
  try {
    const res = await apiFetch(`/api/v1/voice/sessions/${encodeURIComponent(sess.id)}`);
    const data = await res.json();
    $('session-detail-title').textContent = sess.title || 'Sem título';
    const srcLabel = sess.is_voice ? 'Minerva Voz' : 'Minerva Chat';
    $('session-detail-meta').textContent = `${srcLabel} · ${sess.msg_count ?? 0} falas · ${fmtDate(sess.updated_at)}`;
    const box = $('session-turns');
    box.innerHTML = '';
    (data.turns || []).forEach((turn) => {
      const div = document.createElement('div');
      div.className = `msg ${turn.role === 'user' ? 'msg-user' : 'msg-assistant'}`;
      const sp = document.createElement('span');
      sp.className = `speaker${turn.role === 'assistant' ? ' accent' : ''}`;
      sp.textContent = turn.role === 'user' ? 'Você' : 'Minerva';
      const p = document.createElement('p');
      p.className = 'msg-text';
      p.textContent = turn.content || turn.text || '';
      div.append(sp, p);
      box.appendChild(div);
    });
    $('sessions-list-view').classList.add('hidden');
    $('session-detail').classList.remove('hidden');
  } catch {}
}

async function loadMemory(q = '') {
  try {
    const res = await apiFetch(`/api/v1/voice/memory?q=${encodeURIComponent(q)}`);
    const data = await res.json();
    const st = data.stats || {};
    $('mem-stats').textContent = `${st.facts ?? 0} fatos · ${st.episodes ?? 0} episódios · ${st.vault_notes ?? 0} notas Obsidian`;
    const factsList = $('mem-facts-list');
    factsList.innerHTML = '';
    (data.facts || []).forEach((f) => {
      const row = document.createElement('div');
      row.className = 'list-row';
      const main = document.createElement('div');
      main.className = 'list-main';
      const title = document.createElement('span');
      title.className = 'list-title';
      const tag = document.createElement('span');
      tag.className = 'tag';
      tag.textContent = f.scope || 'geral';
      title.append(tag, document.createTextNode(f.content || f.text || ''));
      main.appendChild(title);
      row.appendChild(main);
      if (f.id != null) {
        const del = document.createElement('button');
        del.className = 'danger-link';
        del.type = 'button';
        del.textContent = 'Apagar';
        del.addEventListener('click', async () => {
          await apiFetch(`/api/v1/voice/memory/${f.id}`, { method: 'DELETE' });
          loadMemory($('mem-search-input').value.trim());
        });
        row.appendChild(del);
      }
      factsList.appendChild(row);
    });

    const eps = data.episodes || [];
    $('mem-episodes-wrap').classList.toggle('hidden', !eps.length);
    const epList = $('mem-episodes-list');
    epList.innerHTML = '';
    eps.forEach((ep) => {
      const row = document.createElement('div');
      row.className = 'list-row';
      const main = document.createElement('div');
      main.className = 'list-main';
      const title = document.createElement('span');
      title.className = 'list-title';
      title.textContent = ep.title || 'Episódio';
      const meta = document.createElement('span');
      meta.className = 'list-meta';
      meta.textContent = `${fmtDate(ep.updated_at)} — ${ep.summary || ''}`;
      main.append(title, meta);
      row.appendChild(main);
      epList.appendChild(row);
    });
  } catch {}
}

async function loadSettings() {
  updateInstallUi();
  $('cfg-ptt').checked = pttMode;
  $('cfg-sfx').checked = sfxEnabled;
  try {
    const wRes = await apiFetch('/minerva-remote/api/whoami');
    const w = await wRes.json();
    $('set-device').textContent = w.device_name || '—';
    $('set-host').textContent = w.hostname || '—';
    $('set-tailscale').textContent = w.tailscale_url ? 'Ativo' : (w.tailscale?.state || 'Inativo');
  } catch {}
  try {
    const cRes = await apiFetch('/api/v1/voice/config');
    const c = await cRes.json();
    if (c.voice) $('cfg-voice').value = c.voice;
    $('cfg-barge').checked = !!c.barge_in;
    $('cfg-wake-iso').checked = !!c.wake_isolated_only;
    $('cfg-speaker').checked = !!c.wake_speaker_gate;
  } catch {}
  renderLogs();
  refreshTelemetry();
}

// -- Navegação ---------------------------------------------------------------------------

function switchTab(tab) {
  currentTab = tab;
  vibrate(8);
  const isOrb = tab === 'orb';
  orb.setDim(!isOrb);
  $('orb-hit-area').classList.toggle('hidden', !isOrb);
  $('orb-dock').classList.toggle('hidden', !isOrb);
  $('panel-stage').classList.toggle('hidden', isOrb);

  ['sessions', 'memory', 'control', 'settings'].forEach((id) => {
    $(`panel-${id}`).classList.toggle('hidden', tab !== id);
  });
  document.querySelectorAll('.nav-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.tab === tab);
  });

  if (isOrb) renderTranscript();
  else if (tab === 'sessions') loadSessions();
  else if (tab === 'memory') loadMemory($('mem-search-input').value.trim());
  else if (tab === 'control') refreshTelemetry();
  else if (tab === 'settings') loadSettings();
}

// -- Eventos -----------------------------------------------------------------------------

function bindEvents() {
  // Pareamento manual
  $('pair-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const val = $('pair-token-input').value.trim();
    if (val.length < 16) {
      showPairScreen('Token inválido.');
      return;
    }
    token = val;
    try {
      const res = await apiFetch('/minerva-remote/api/whoami');
      if (!res.ok) throw new Error('401');
      localStorage.setItem(TOKEN_KEY, token);
      initAuthed();
    } catch {
      showPairScreen('Token inválido ou servidor inacessível.');
    }
  });

  // Navegação
  document.querySelectorAll('.nav-btn').forEach((btn) => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  });

  // Instalação PWA
  $('install-top-btn').addEventListener('click', promptInstall);
  $('settings-install-btn').addEventListener('click', promptInstall);

  // Alternar áudio Celular / PC
  $('audio-mode-btn').addEventListener('click', () => {
    vibrate();
    audioMode = audioMode === 'remote' ? 'local' : 'remote';
    localStorage.setItem(AUDIO_MODE_KEY, audioMode);
    $('audio-mode-btn').textContent = audioMode === 'remote' ? 'Celular' : 'PC';
    $('audio-mode-btn').classList.toggle('active', audioMode === 'remote');
    if (audioMode === 'remote') {
      sendCmd({ cmd: 'remote_start' });
      toast('Áudio no celular.');
    } else {
      stopMicCapture();
      stopPlayback();
      sendCmd({ cmd: 'remote_stop' });
      toast('Áudio no computador.');
    }
  });

  // Orbe / Microfone + parallax interativo
  const toggleMic = () => {
    orb.pulse(1.0);
    if (audioMode === 'local') {
      vibrate();
      sfx.playTap();
      sendCmd({ cmd: 'toggle' });
      return;
    }
    if (micStreaming) {
      sfx.playSleep();
      stopMicCapture();
    } else {
      sfx.playWake();
      startMicCapture();
    }
  };
  const hitArea = $('orb-hit-area');
  hitArea.addEventListener('click', () => { if (!pttMode) toggleMic(); });
  hitArea.addEventListener('pointermove', (e) => {
    const r = hitArea.getBoundingClientRect();
    if (!r.width || !r.height) return;
    const nx = ((e.clientX - r.left) / r.width) * 2 - 1;
    const ny = ((e.clientY - r.top) / r.height) * 2 - 1;
    orb.setPointer(nx, ny);
  });
  hitArea.addEventListener('pointerleave', () => orb.setPointer(0, 0));
  window.addEventListener('pointermove', (e) => {
    if (currentTab !== 'orb') return;
    const nx = (e.clientX / Math.max(1, window.innerWidth)) * 2 - 1;
    const ny = (e.clientY / Math.max(1, window.innerHeight)) * 2 - 1;
    orb.setPointer(nx * 0.7, ny * 0.7);
  }, { passive: true });
  const micBtn = $('mic-btn');
  micBtn.addEventListener('click', () => { if (!pttMode) toggleMic(); });
  micBtn.addEventListener('pointerdown', () => { if (pttMode && audioMode === 'remote') startMicCapture(); });
  ['pointerup', 'pointercancel', 'pointerleave'].forEach((evName) => {
    micBtn.addEventListener(evName, () => { if (pttMode && micStreaming) stopMicCapture(); });
  });

  $('interrupt-btn').addEventListener('click', () => {
    vibrate(18);
    stopPlayback();
    sendCmd({ cmd: 'interrupt' });
  });

  $('new-chat-btn').addEventListener('click', () => {
    sendCmd({ cmd: 'new_chat' });
    transcript = [];
    partialText = '';
    renderTranscript();
    toast('Nova conversa.');
  });

  // Campo de texto
  $('typed-input').addEventListener('input', (e) => {
    $('send-btn').classList.toggle('hidden', !e.target.value.trim());
  });
  $('typed-form').addEventListener('submit', (e) => {
    e.preventDefault();
    const input = $('typed-input');
    const text = input.value.trim();
    if (!text) return;
    input.value = '';
    $('send-btn').classList.add('hidden');
    sendCmd({ cmd: 'text', text });
  });

  // Conversas
  document.querySelectorAll('[data-sess-kind]').forEach((btn) => {
    btn.addEventListener('click', () => {
      vibrate(8);
      loadSessions(btn.dataset.sessKind);
    });
  });
  $('sessions-search-input').addEventListener('input', renderSessionsList);
  $('sessions-new-btn').addEventListener('click', async () => {
    await apiFetch('/api/v1/voice/sessions/new', { method: 'POST' });
    transcript = [];
    partialText = '';
    toast('Nova conversa iniciada.');
    switchTab('orb');
  });
  $('session-back-btn').addEventListener('click', () => {
    $('session-detail').classList.add('hidden');
    $('sessions-list-view').classList.remove('hidden');
    renderSessionsList();
  });
  $('session-resume-btn').addEventListener('click', () => {
    if (!activeChatId) return;
    sendCmd({ cmd: 'set_chat', chat_id: activeChatId });
    toast('Conversa retomada.');
    switchTab('orb');
  });

  // Memória
  $('mem-reindex-btn').addEventListener('click', async () => {
    toast('Reindexando Obsidian…');
    await apiFetch('/api/v1/voice/memory/reindex', { method: 'POST' });
    loadMemory($('mem-search-input').value.trim());
  });
  $('mem-search-btn').addEventListener('click', () => loadMemory($('mem-search-input').value.trim()));
  $('mem-search-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); loadMemory(e.target.value.trim()); }
  });
  $('mem-add-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const content = $('mem-add-input').value.trim();
    if (!content) return;
    await apiFetch('/api/v1/voice/memory', {
      method: 'POST',
      body: { content, scope: $('mem-scope-select').value, category: 'preferencia' },
    });
    $('mem-add-input').value = '';
    loadMemory($('mem-search-input').value.trim());
    toast('Salvo na memória.');
  });

  // Controle — Serviços Minerva
  $('ctrl-refresh-btn').addEventListener('click', () => { vibrate(); refreshTelemetry(); });
  document.querySelectorAll('[data-svc]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const sub = btn.dataset.svc;
      const needsConfirm = btn.dataset.confirm === '1';
      if (needsConfirm && !needConfirm(`svc:${sub}`, 'Toque novamente para confirmar.')) return;
      vibrate();
      try {
        const res = await pcAction('minerva_service', { action: sub, confirm: needsConfirm });
        toast(typeof res === 'string' ? res : 'Comando executado.');
        setTimeout(refreshTelemetry, 700);
      } catch (e) { toast(e.message); }
    });
  });

  // Controle — Tela
  $('screen-toggle-btn').addEventListener('click', () => {
    screenVisible = true;
    vibrate();
    refreshScreen();
  });
  $('screen-refresh-btn').addEventListener('click', refreshScreen);
  $('screen-hide-btn').addEventListener('click', () => {
    screenVisible = false;
    clearInterval(screenAutoTimer);
    $('screen-auto-btn').setAttribute('aria-pressed', 'false');
    $('screen-box').classList.add('hidden');
  });
  $('screen-auto-btn').addEventListener('click', () => {
    const btn = $('screen-auto-btn');
    const on = btn.getAttribute('aria-pressed') !== 'true';
    btn.setAttribute('aria-pressed', String(on));
    clearInterval(screenAutoTimer);
    if (on) {
      screenVisible = true;
      refreshScreen();
      screenAutoTimer = setInterval(refreshScreen, 3000);
    }
  });
  $('screen-zoom-btn').addEventListener('click', () => {
    if (!screenBlobUrl) return;
    $('screen-modal-img').src = screenBlobUrl;
    $('screen-modal').classList.remove('hidden');
  });
  $('screen-modal-close').addEventListener('click', () => $('screen-modal').classList.add('hidden'));

  // Controle — Áudio & Mídia
  let volTimer = null;
  $('vol-slider').addEventListener('input', (e) => {
    const v = Number(e.target.value);
    $('vol-value').textContent = `${v}%`;
    clearTimeout(volTimer);
    volTimer = setTimeout(() => {
      pcAction('volume', { action: 'set', value: v }).catch((err) => toast(err.message));
    }, 160);
  });
  $('vol-mute-btn').addEventListener('click', async () => {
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
  $('playlists-details').addEventListener('toggle', async (e) => {
    if (!e.target.open) return;
    try {
      const res = await pcAction('wallpaper_music', { action: 'list_playlists' });
      renderPlaylists(res);
    } catch (err) { toast(err.message); }
  });

  // Controle — WhatsApp
  document.querySelectorAll('[data-wa-acc]').forEach((btn) => {
    btn.addEventListener('click', () => {
      selectedWaAcc = btn.dataset.waAcc;
      document.querySelectorAll('[data-wa-acc]').forEach((b) => b.classList.toggle('active', b === btn));
    });
  });
  $('wa-peek-btn').addEventListener('click', async () => {
    vibrate();
    try {
      const res = await pcAction('whatsapp_peek', { account: selectedWaAcc, limit: 25 });
      renderWaPeek(res);
    } catch (e) { toast(e.message); }
  });
  $('wa-contacts-btn').addEventListener('click', async () => {
    const out = $('wa-send-out');
    out.classList.remove('hidden');
    out.textContent = 'Carregando…';
    try {
      out.textContent = fmtRaw(await pcAction('whatsapp_contacts', { query: $('wa-target-input').value.trim() }));
    } catch (e) { out.textContent = e.message; }
  });
  $('wa-send-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const target = $('wa-target-input').value.trim();
    const kind = $('wa-target-type').value;
    const message = $('wa-msg-input').value.trim();
    if (!target || !message) { toast('Informe destinatário e mensagem.'); return; }
    const params = { message, account: selectedWaAcc === 'all' ? '' : selectedWaAcc };
    params[kind] = target;
    const out = $('wa-send-out');
    out.classList.remove('hidden');
    out.textContent = 'Enviando…';
    try {
      out.textContent = fmtRaw(await pcAction('whatsapp_send', params));
      $('wa-msg-input').value = '';
      toast('Mensagem enviada.');
    } catch (err) { out.textContent = err.message; }
  });

  // Controle — Sistema & Apps
  const showSys = (res) => {
    const box = $('sys-output');
    box.textContent = fmtRaw(res);
    box.classList.remove('hidden');
  };
  document.querySelectorAll('[data-routine]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      vibrate();
      try { showSys(await pcAction('routine', { action: 'apply', name: btn.dataset.routine })); }
      catch (e) { toast(e.message); }
    });
  });
  $('btn-routine-undo').addEventListener('click', async () => {
    try { showSys(await pcAction('routine', { action: 'undo' })); }
    catch (e) { toast(e.message); }
  });
  $('btn-dnd').addEventListener('click', async () => {
    try { showSys(await pcAction('dnd', { action: 'toggle' })); }
    catch (e) { toast(e.message); }
  });
  $('btn-weather').addEventListener('click', async () => {
    try { showSys(await pcAction('weather')); }
    catch (e) { toast(e.message); }
  });
  $('btn-agents').addEventListener('click', async () => {
    try { showSys(await pcAction('agents_status', { include_recent: true })); }
    catch (e) { toast(e.message); }
  });
  $('btn-lock-pc').addEventListener('click', async () => {
    if (!needConfirm('lock_pc', 'Toque novamente para bloquear o PC.')) return;
    vibrate(20);
    try { showSys(await pcAction('lock_screen', { confirm: true })); }
    catch (e) { toast(e.message); }
  });
  $('open-apps-btn').addEventListener('click', async () => {
    const box = $('open-apps-out');
    box.classList.remove('hidden');
    try { box.textContent = fmtRaw(await pcAction('apps_open')); }
    catch (e) { box.textContent = e.message; }
  });
  $('app-search-btn').addEventListener('click', () => loadCatalog($('app-search-input').value.trim()));
  $('app-search-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); loadCatalog(e.target.value.trim()); }
  });
  $('apps-details').addEventListener('toggle', (e) => {
    if (e.target.open && !$('app-catalog-list').children.length) loadCatalog('');
  });

  // Config
  $('cfg-ptt').addEventListener('change', (e) => {
    pttMode = e.target.checked;
    localStorage.setItem(PTT_KEY, pttMode ? '1' : '0');
    if (pttMode && micStreaming) stopMicCapture();
  });
  $('cfg-sfx').addEventListener('change', (e) => {
    sfxEnabled = e.target.checked;
    localStorage.setItem(SFX_KEY, sfxEnabled ? '1' : '0');
    sfx.setEnabled(sfxEnabled);
    if (sfxEnabled) sfx.playTap();
  });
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
      $('cfg-status').textContent = 'Preferências salvas.';
      toast('Preferências aplicadas.');
    } catch (e) { $('cfg-status').textContent = e.message; }
  });
  $('settings-logout-btn').addEventListener('click', () => {
    if (!needConfirm('logout', 'Toque novamente para desconectar.')) return;
    localStorage.removeItem(TOKEN_KEY);
    token = '';
    showPairScreen();
  });
}

function initAuthed() {
  showApp();
  $('audio-mode-btn').textContent = audioMode === 'remote' ? 'Celular' : 'PC';
  $('audio-mode-btn').classList.toggle('active', audioMode === 'remote');
  updateInstallUi();
  connectWS();
  refreshTelemetry();
  clearInterval(telemetryTimer);
  telemetryTimer = setInterval(() => { if (!document.hidden) refreshTelemetry(); }, 10000);

  const hash = (location.hash || '').replace('#', '');
  const map = { voice: 'orb', orb: 'orb', pc: 'control', control: 'control', whatsapp: 'control', sessions: 'sessions', memory: 'memory', settings: 'settings' };
  switchTab(map[hash] || 'orb');
}

// Boot
registerSW();
bootstrapToken();
bindEvents();
if (token) initAuthed();
else showPairScreen();

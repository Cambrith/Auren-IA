/* Porte fiel 1:1 de JarvisOrb.svelte para o app standalone Minerva (/minerva-remote/). */

const VOICE_BINS = 32;
const STARS = 120;
const MAX_RIPPLES = 6;

const LOOKS = {
  listening: { hue: 214, sat: 90, light: 66, spin: 0.16, wave: 0.04, swirl: 0, radius: 1, energy: 0.85 },
  thinking: { hue: 252, sat: 88, light: 70, spin: 0.55, wave: 0.03, swirl: 1, radius: 0.9, energy: 1 },
  speaking: { hue: 192, sat: 92, light: 68, spin: 0.24, wave: 0.03, swirl: 0, radius: 1.02, energy: 1.1 },
  muted: { hue: 218, sat: 18, light: 55, spin: 0.05, wave: 0.01, swirl: 0, radius: 0.96, energy: 0.35 },
  idle: { hue: 218, sat: 30, light: 58, spin: 0.06, wave: 0.015, swirl: 0, radius: 0.96, energy: 0.45 },
  tool_call: { hue: 38, sat: 90, light: 62, spin: 0.4, wave: 0.03, swirl: 0.6, radius: 0.94, energy: 1 },
};

const ORB_FPS = {
  idle: 12,
  standby: 15,
  listening: 30,
  thinking: 30,
  tool_call: 30,
  speaking: 45,
};

const STATE_MAP = {
  off: 'idle',
  starting: 'thinking',
  idle: 'idle',
  standby: 'idle',
  listening: 'listening',
  thinking: 'thinking',
  tool_call: 'tool_call',
  speaking: 'speaking',
  muted: 'muted',
};

export class MinervaOrb {
  /**
   * @param {HTMLCanvasElement} canvas
   * @param {{ particles?: number }} [opts]
   */
  constructor(canvas, opts = {}) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.N = opts.particles || 900;
    this.rawState = 'idle';
    this.orbState = 'idle';
    this.wantLevel = 0;
    this.wantBass = 0;
    this.wantHigh = 0;
    this.bins = new Float32Array(VOICE_BINS);
    this.smooth = new Float32Array(VOICE_BINS);
    this.real = true;
    this.stopped = false;
    this.dim = false;

    if (!this.ctx) return;

    // Pontos em espiral de Fibonacci (idênticos ao JarvisOrb.svelte)
    const N = this.N;
    this.px = new Float32Array(N);
    this.py = new Float32Array(N);
    this.pz = new Float32Array(N);
    this.pr = new Float32Array(N);
    const golden = Math.PI * (3 - Math.sqrt(5));
    for (let i = 0; i < N; i++) {
      const y = 1 - (i / (N - 1)) * 2;
      const r = Math.sqrt(1 - y * y);
      const t = golden * i;
      this.px[i] = Math.cos(t) * r;
      this.py[i] = y;
      this.pz[i] = Math.sin(t) * r;
      this.pr[i] = Math.random();
    }

    this.sx = new Float32Array(STARS);
    this.sy = new Float32Array(STARS);
    this.ss = new Float32Array(STARS);
    for (let i = 0; i < STARS; i++) {
      this.sx[i] = Math.random();
      this.sy[i] = Math.random();
      this.ss[i] = Math.random();
    }

    this.w = 0;
    this.h = 0;
    this.dpr = 1;
    this.resize();
    this.ro = new ResizeObserver(() => this.resize());
    this.ro.observe(canvas);

    this.reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    this.cur = { ...LOOKS.idle };
    this.level = 0;
    this.bass = 0;
    this.high = 0;
    this.prevWant = 0;
    this.lastRipple = 0;
    this.ripples = [];
    this.angle = 0;
    this.last = performance.now();

    const lerp = (a, b, k) => a + (b - a) * k;
    const follow = (from, to, dt) => from + (to - from) * (1 - Math.exp(-dt * (to > from ? 32 : 7)));

    const frame = (now) => {
      if (this.stopped) return;
      this.raf = requestAnimationFrame(frame);
      const cap = ORB_FPS[this.rawState] ?? ORB_FPS[this.orbState] ?? 30;
      if (cap > 0 && now - this.last < 1000 / cap - 2) return;
      const dt = Math.min(0.05, (now - this.last) / 1000);
      this.last = now;
      const time = now / 1000;

      const state = this.orbState;
      const target = LOOKS[state] ?? LOOKS.listening;
      const k = 1 - Math.exp(-dt * 3.2);
      for (const key of Object.keys(target)) {
        this.cur[key] = lerp(this.cur[key], target[key], k);
      }

      let wantLevel = this.wantLevel;
      let wantBass = this.wantBass;
      let wantHigh = this.wantHigh;
      this.wantLevel *= 0.9;
      this.wantBass *= 0.9;
      this.wantHigh *= 0.9;

      if (state === 'thinking') {
        wantLevel = 0.18 + 0.08 * Math.sin(time * 4);
        wantBass = wantLevel;
        wantHigh = 0.1;
        this.bins.fill(0);
      } else if (state === 'muted' || state === 'idle') {
        wantLevel = 0;
        wantBass = 0;
        wantHigh = 0;
      }

      this.level = follow(this.level, wantLevel, dt);
      this.bass = follow(this.bass, wantBass, dt);
      this.high = follow(this.high, wantHigh, dt);
      for (let i = 0; i < VOICE_BINS; i++) {
        this.smooth[i] = follow(this.smooth[i], this.bins[i], dt);
        if (state === 'muted' || state === 'idle') this.bins[i] *= 0.85;
      }

      if (wantLevel - this.prevWant > 0.1 && time - this.lastRipple > 0.12 && state !== 'muted' && state !== 'idle') {
        this.ripples.push({ born: time, strength: Math.min(1, wantLevel + 0.25) });
        if (this.ripples.length > MAX_RIPPLES) this.ripples.shift();
        this.lastRipple = time;
      }
      this.prevWant = wantLevel;

      this.angle += dt * this.cur.spin * (this.reduced ? 0.3 : 1) * (1 + this.level * 1.2);
      this._draw(time);
    };

    this.raf = requestAnimationFrame(frame);
  }

  resize() {
    this.dpr = Math.min(window.devicePixelRatio || 1, 2);
    this.w = this.canvas.clientWidth || window.innerWidth;
    this.h = this.canvas.clientHeight || window.innerHeight;
    this.canvas.width = Math.max(1, Math.round(this.w * this.dpr));
    this.canvas.height = Math.max(1, Math.round(this.h * this.dpr));
  }

  setState(voiceState) {
    this.rawState = voiceState || 'idle';
    this.orbState = STATE_MAP[this.rawState] || 'idle';
  }

  setDim(dim) {
    this.dim = !!dim;
    this.canvas.classList.toggle('dim', this.dim);
  }

  pushLevel(level = 0, bins = []) {
    const lv = Math.max(0, Math.min(1, Number(level) || 0));
    if (Array.isArray(bins) && bins.length > 0) {
      for (let k = 0; k < VOICE_BINS; k++) {
        const pos = (k / (VOICE_BINS - 1)) * (bins.length - 1);
        const i = Math.floor(pos);
        const f = pos - i;
        const a = Number(bins[i] ?? 0);
        const b = Number(bins[i + 1] ?? bins[i] ?? 0);
        this.bins[k] = a * (1 - f) + b * f;
      }
    } else if (bins instanceof Float32Array && bins.length > 0) {
      for (let k = 0; k < VOICE_BINS; k++) {
        const pos = (k / (VOICE_BINS - 1)) * (bins.length - 1);
        const i = Math.floor(pos);
        const f = pos - i;
        this.bins[k] = (bins[i] ?? 0) * (1 - f) + (bins[i + 1] ?? bins[i] ?? 0) * f;
      }
    } else {
      for (let k = 0; k < VOICE_BINS; k++) {
        this.bins[k] = lv * (0.5 + 0.5 * Math.sin(k * 0.45));
      }
    }

    const mean = (a, b) => {
      let s = 0;
      for (let i = a; i < b; i++) s += this.bins[i];
      return s / Math.max(1, b - a);
    };
    this.wantLevel = Math.max(this.wantLevel, lv);
    this.wantBass = Math.max(this.wantBass, Math.min(1, mean(0, 8) * 1.6));
    this.wantHigh = Math.max(this.wantHigh, Math.min(1, mean(22, VOICE_BINS) * 2.2));
  }

  _draw(time) {
    const { ctx, w, h, dpr, cur, level, bass, high, angle, smooth, ripples } = this;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    ctx.globalCompositeOperation = 'lighter';

    const cx = w / 2;
    const cy = h * 0.42;
    const R = Math.min(w * 0.88, h * 0.96) * 0.21 * cur.radius * (1 + bass * 0.13 + level * 0.05);
    const hue = cur.hue + high * 14;
    const col = (a, dl = 0) =>
      `hsla(${hue}, ${cur.sat}%, ${Math.min(96, cur.light + dl)}%, ${Math.max(0, Math.min(1, a))})`;

    // Estrelas de fundo
    for (let i = 0; i < STARS; i++) {
      const x = ((this.sx[i] + time * 0.002 * (0.4 + this.ss[i])) % 1) * w;
      const y = this.sy[i] * h;
      const tw = 0.35 + 0.65 * Math.abs(Math.sin(time * (0.4 + this.ss[i]) + i));
      ctx.fillStyle = `hsla(214, 60%, 80%, ${0.05 + 0.2 * tw * this.ss[i]})`;
      ctx.fillRect(x, y, 1 + this.ss[i], 1 + this.ss[i]);
    }

    // Halo respiratório
    const glow = ctx.createRadialGradient(cx, cy, R * 0.2, cx, cy, R * (2.4 + level * 1.4));
    glow.addColorStop(0, col(0.2 * cur.energy + level * 0.28, -8));
    glow.addColorStop(1, col(0));
    ctx.fillStyle = glow;
    ctx.fillRect(0, 0, w, h);

    // Ondas de pico de voz
    ctx.lineWidth = 1.5;
    for (let i = ripples.length - 1; i >= 0; i--) {
      const age = time - ripples[i].born;
      if (age > 1.3) {
        ripples.splice(i, 1);
        continue;
      }
      const p = age / 1.3;
      const rr = R * (1.25 + p * 1.25);
      ctx.strokeStyle = col((1 - p) * (1 - p) * 0.5 * ripples[i].strength, 6);
      ctx.beginPath();
      ctx.arc(cx, cy, rr, 0, Math.PI * 2);
      ctx.stroke();
    }

    // 3 anéis HUD
    ctx.lineWidth = 1;
    for (let r = 0; r < 3; r++) {
      const rad = R * (1.3 + r * 0.32) * (1 + level * 0.03 * (r + 1));
      const pulse = 0.5 + 0.5 * Math.sin(time * (0.9 - r * 0.15) + r * 1.7);
      ctx.strokeStyle = col((0.13 - r * 0.03) * (0.6 + pulse * 0.6) * cur.energy);
      ctx.beginPath();
      ctx.arc(cx, cy, rad, 0, Math.PI * 2);
      ctx.stroke();
    }

    // 72 marcações de relógio
    const tickR = R * 1.9;
    ctx.strokeStyle = col(0.2 * cur.energy);
    ctx.beginPath();
    for (let i = 0; i < 72; i++) {
      const a = (i / 72) * Math.PI * 2 + angle * 0.35;
      const len = i % 6 === 0 ? 9 : 4;
      ctx.moveTo(cx + Math.cos(a) * tickR, cy + Math.sin(a) * tickR);
      ctx.lineTo(cx + Math.cos(a) * (tickR + len), cy + Math.sin(a) * (tickR + len));
    }
    ctx.stroke();

    // Espectro espelhado: 64 barras
    const barR = R * 1.22;
    const barMax = R * 0.55;
    ctx.lineCap = 'round';
    ctx.lineWidth = Math.max(1.5, R * 0.022);
    const total = VOICE_BINS * 2;
    for (let i = 0; i < total; i++) {
      const idx = i < VOICE_BINS ? i : total - 1 - i;
      const a = (i / total) * Math.PI * 2 + Math.PI / 2 + angle * 0.12;
      const m = Math.min(1, smooth[idx]);
      const len = 2 + m * barMax;
      const c = Math.cos(a);
      const s = Math.sin(a);
      ctx.strokeStyle = col(0.2 + m * 0.75, 4 + m * 14);
      ctx.beginPath();
      ctx.moveTo(cx + c * barR, cy + s * barR);
      ctx.lineTo(cx + c * (barR + len), cy + s * (barR + len));
      ctx.stroke();
    }
    ctx.lineCap = 'butt';

    // Arco giratório
    ctx.lineWidth = 2;
    ctx.strokeStyle = col(0.3 + cur.swirl * 0.35, 8);
    ctx.beginPath();
    const arcStart = time * (1 + cur.swirl * 2.6);
    ctx.arc(cx, cy, R * 1.56, arcStart, arcStart + 0.9 + cur.swirl * 0.8);
    ctx.stroke();

    // Esfera 3D de partículas Fibonacci
    const cosA = Math.cos(angle);
    const sinA = Math.sin(angle);
    const tilt = 0.28;
    const cosT = Math.cos(tilt);
    const sinT = Math.sin(tilt);
    const focal = 3.2;
    const amp = cur.wave + level * 0.13;
    const bandSpeed = 4 + level * 7;
    const { px, py, pz, pr, N } = this;
    for (let i = 0; i < N; i++) {
      const x0 = px[i];
      const y0 = py[i];
      const z0 = pz[i];
      const n =
        Math.sin(x0 * 3.1 + time * 1.3) * Math.sin(y0 * 2.7 - time * 0.9) +
        Math.sin(z0 * 3.7 + time * 1.7 + pr[i] * 0.4) * 0.6;
      const band = Math.sin(y0 * 6.5 - time * bandSpeed) * level * 0.07;
      const swirl = cur.swirl * Math.sin(y0 * 5 + time * 3) * 0.12;
      const rad = 1 + n * amp + band + (pr[i] - 0.5) * (0.02 + high * 0.05) + swirl;
      const x = x0 * rad;
      const y = y0 * rad;
      const z = z0 * rad;
      const xr = x * cosA + z * sinA;
      const zr = -x * sinA + z * cosA;
      const yr = y * cosT - zr * sinT;
      const zt = y * sinT + zr * cosT;
      const depth = focal / (focal + zt);
      const sxp = cx + xr * R * depth;
      const syp = cy + yr * R * depth;
      const front = (zt + 1) / 2;
      const spark = 1 + high * 1.8 * (pr[i] > 0.82 ? Math.abs(Math.sin(time * 18 + pr[i] * 60)) : 0);
      const a = (0.2 + 0.8 * front) * cur.energy * (0.85 + 0.7 * level) * spark;
      const size = (0.9 + 1.6 * front + pr[i] * 0.6) * depth * (1 + (spark - 1) * 0.4);
      ctx.fillStyle = col(a, front * 10);
      ctx.fillRect(sxp - size / 2, syp - size / 2, size, size);
    }

    // Núcleo luminoso
    const core = ctx.createRadialGradient(cx, cy, 0, cx, cy, R * 0.6);
    core.addColorStop(0, col(0.18 * cur.energy + level * 0.4, 14));
    core.addColorStop(1, col(0));
    ctx.fillStyle = core;
    ctx.beginPath();
    ctx.arc(cx, cy, R * 0.6, 0, Math.PI * 2);
    ctx.fill();
  }

  destroy() {
    this.stopped = true;
    cancelAnimationFrame(this.raf);
    if (this.ro) this.ro.disconnect();
  }
}

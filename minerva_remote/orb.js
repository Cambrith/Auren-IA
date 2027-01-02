/* Minerva Liquid-Glass Singularity — Esfera óptica fluida WebGL 1.0 (GLSL ES 1.00 estrito).
 * Sem geometria complexa, sem linhas aleatórias, zero dependências externas.
 * Fallback automático para Canvas 2D multi-camada caso WebGL não esteja disponível.
 */

const VOICE_BINS = 32;
const MAX_RIPPLES = 4;

const PALETTES = {
  idle: {
    deep: [0.035, 0.176, 0.361],
    mid: [0.008, 0.518, 0.780],
    bright: [0.220, 0.741, 0.973],
    spec: [0.878, 0.949, 1.000],
    ring: 'rgba(125, 211, 252, ',
    speed: 0.28,
    energy: 0.88,
    scale: 0.96,
    swirl: 0.18,
    amber: 0.0,
    muted: 0.0,
  },
  standby: {
    deep: [0.035, 0.176, 0.361],
    mid: [0.008, 0.518, 0.780],
    bright: [0.220, 0.741, 0.973],
    spec: [0.910, 0.965, 1.000],
    ring: 'rgba(125, 211, 252, ',
    speed: 0.34,
    energy: 0.94,
    scale: 0.98,
    swirl: 0.22,
    amber: 0.0,
    muted: 0.0,
  },
  listening: {
    deep: [0.008, 0.282, 0.510],
    mid: [0.055, 0.647, 0.914],
    bright: [0.320, 0.800, 0.988],
    spec: [0.941, 0.980, 1.000],
    ring: 'rgba(56, 189, 248, ',
    speed: 0.56,
    energy: 1.08,
    scale: 1.03,
    swirl: 0.36,
    amber: 0.0,
    muted: 0.0,
  },
  speaking: {
    deep: [0.012, 0.380, 0.560],
    mid: [0.024, 0.714, 0.831],
    bright: [0.133, 0.827, 0.933],
    spec: [0.961, 0.992, 1.000],
    ring: 'rgba(34, 211, 238, ',
    speed: 0.72,
    energy: 1.22,
    scale: 1.06,
    swirl: 0.52,
    amber: 0.0,
    muted: 0.0,
  },
  thinking: {
    deep: [0.075, 0.196, 0.510],
    mid: [0.173, 0.427, 0.898],
    bright: [0.431, 0.647, 0.988],
    spec: [0.902, 0.937, 1.000],
    ring: 'rgba(129, 140, 248, ',
    speed: 0.95,
    energy: 1.12,
    scale: 0.97,
    swirl: 0.88,
    amber: 0.0,
    muted: 0.0,
  },
  tool_call: {
    deep: [0.035, 0.255, 0.478],
    mid: [0.055, 0.565, 0.820],
    bright: [0.220, 0.741, 0.973],
    spec: [0.996, 0.953, 0.780],
    ring: 'rgba(251, 191, 36, ',
    speed: 0.78,
    energy: 1.12,
    scale: 1.00,
    swirl: 0.58,
    amber: 1.0,
    muted: 0.0,
  },
  muted: {
    deep: [0.102, 0.137, 0.196],
    mid: [0.200, 0.255, 0.333],
    bright: [0.380, 0.455, 0.545],
    spec: [0.640, 0.700, 0.780],
    ring: 'rgba(148, 163, 184, ',
    speed: 0.12,
    energy: 0.58,
    scale: 0.92,
    swirl: 0.05,
    amber: 0.0,
    muted: 1.0,
  },
};

const STATE_MAP = {
  off: 'muted',
  starting: 'thinking',
  idle: 'idle',
  standby: 'standby',
  listening: 'listening',
  thinking: 'thinking',
  tool_call: 'tool_call',
  speaking: 'speaking',
  muted: 'muted',
};

const ORB_FPS = {
  off: 18,
  idle: 24,
  standby: 30,
  listening: 60,
  thinking: 60,
  tool_call: 60,
  speaking: 60,
  muted: 18,
};

// -- Shaders GLSL ES 1.00 estrito (quad fullscreen infalível) ----------------------------

const VERT_SRC = `
attribute vec2 aPos;
varying vec2 vUv;
void main() {
  vUv = aPos * 0.5 + 0.5;
  gl_Position = vec4(aPos, 0.0, 1.0);
}
`;

const FRAG_SRC = `
precision mediump float;

varying vec2 vUv;

uniform vec2 uRes;
uniform float uTime;
uniform vec2 uCenter;
uniform float uRadius;
uniform float uLevel;
uniform float uBass;
uniform float uMid;
uniform float uHigh;
uniform float uPulse;
uniform float uSpeed;
uniform float uEnergy;
uniform float uSwirl;
uniform float uAmber;
uniform float uMuted;
uniform vec2 uPointer;
uniform vec3 uDeep;
uniform vec3 uMidCol;
uniform vec3 uBright;
uniform vec3 uSpec;

float hash21(vec2 p) {
  p = fract(p * vec2(123.34, 456.21));
  p += dot(p, p + 45.32);
  return fract(p.x * p.y);
}

float vnoise(vec2 p) {
  vec2 i = floor(p);
  vec2 f = fract(p);
  vec2 u = f * f * (3.0 - 2.0 * f);
  float a = hash21(i);
  float b = hash21(i + vec2(1.0, 0.0));
  float c = hash21(i + vec2(0.0, 1.0));
  float d = hash21(i + vec2(1.0, 1.0));
  return mix(mix(a, b, u.x), mix(c, d, u.x), u.y);
}

float fbm(vec2 p) {
  float v = 0.0;
  float a = 0.52;
  mat2 rot = mat2(0.80, -0.60, 0.60, 0.80);
  for (int i = 0; i < 4; i++) {
    v += a * vnoise(p);
    p = rot * p * 2.03 + vec2(1.7, 9.2);
    a *= 0.5;
  }
  return v;
}

void main() {
  vec2 px = vUv * uRes;
  vec2 c = uCenter * uRes;
  vec2 d = (px - c) / max(uRadius, 1.0);
  // Inverte Y para manter a luz principal no canto superior esquerdo
  d.y = -d.y;

  float r = length(d);
  float ang = atan(d.y, d.x);

  // Deformação harmônica orgânica muito sutil na silhueta (reage à voz)
  float wob = 0.0;
  wob += sin(ang * 2.0 + uTime * 1.35) * (0.008 + uBass * 0.036);
  wob += cos(ang * 3.0 - uTime * 1.05) * (0.006 + uMid * 0.028);
  wob += sin(ang * 5.0 + uTime * 2.10) * (uHigh * 0.018);
  float rad = 1.0 + uBass * 0.042 + uLevel * 0.022 + uPulse * 0.035 + wob;
  float nr = r / max(rad, 0.2);

  // Halo atmosférico exponencial fora da esfera
  float haloFall = exp(-max(nr - 0.82, 0.0) * 2.55);
  float haloMask = smoothstep(2.6, 0.55, nr);
  vec3 haloCol = mix(uMidCol, uBright, 0.45) * haloFall * haloMask * (0.28 + uLevel * 0.30 + uPulse * 0.22) * uEnergy;
  float haloAlpha = clamp(haloFall * haloMask * (0.38 + uLevel * 0.28 + uPulse * 0.20) * uEnergy, 0.0, 0.72);

  // Máscara suave da esfera (anti-aliasing perfeito)
  float sphereMask = 1.0 - smoothstep(0.985, 1.018, nr);
  if (sphereMask <= 0.001) {
    gl_FragColor = vec4(haloCol, haloAlpha);
    return;
  }

  // Coordenada na hemisfera 3D com parallax suave do ponteiro
  vec2 sp = d / max(rad, 0.2);
  float z2 = max(0.0, 1.0 - dot(sp, sp));
  float nz = sqrt(z2);
  vec3 N = normalize(vec3(sp.x, sp.y, nz + 0.001));

  // Domain-warping fluido mapeado na esfera (simetria tripla sutil)
  float t = uTime * (0.32 + uSpeed * 0.55);
  float twist = nr * (0.75 + uSwirl * 1.45) + uPulse * 0.5;
  float ct = cos(twist + t * 0.22);
  float st = sin(twist + t * 0.22);
  vec2 fp = vec2(sp.x * ct - sp.y * st, sp.x * st + sp.y * ct) * (1.72 + uSwirl * 0.35);
  fp += uPointer * 0.22;

  // Fluxo triplo orgânico sutil (eco visual discreto da Minerva)
  float lobe = 0.5 + 0.5 * cos(ang * 3.0 - t * 0.9 + nr * 2.2);
  vec2 q = vec2(
    fbm(fp + vec2(t * 0.42, -t * 0.28)),
    fbm(fp + vec2(-t * 0.31 + 3.4, t * 0.39 + 1.2))
  );
  vec2 rWarp = vec2(
    fbm(fp + 2.3 * q + vec2(1.7 - t * 0.24, 9.2 + t * 0.18)),
    fbm(fp + 2.3 * q + vec2(8.3 + t * 0.21, 2.8 - t * 0.27))
  );
  float f = fbm(fp + 2.0 * rWarp + vec2(lobe * 0.35, -t * 0.15));

  // Ondas internas luminosas e profundidade óptica
  float silk = smoothstep(0.18, 0.88, f);
  float ridge = pow(max(1.0 - abs(f * 2.0 - 1.0), 0.0001), 2.8);
  float coreGlow = exp(-nr * nr * 2.1) * (0.48 + uLevel * 0.55 + uPulse * 0.35);

  // Cor base fluida (safira profundo -> cobalto -> azul-céu -> ciano)
  vec3 fluid = mix(uDeep, uMidCol, silk * 0.88 + 0.12 * lobe);
  fluid = mix(fluid, uBright, clamp(ridge * 0.72 + coreGlow * 0.52 + q.x * 0.16, 0.0, 1.0));

  // Corrente dourada-âmbar suave quando executando ferramenta no PC
  vec3 amber = vec3(0.984, 0.749, 0.141);
  float amberBand = smoothstep(0.45, 0.92, rWarp.x) * (0.5 + 0.5 * sin(ang * 2.0 - t * 2.2));
  fluid = mix(fluid, amber, clamp(uAmber * amberBand * 0.62, 0.0, 0.75));

  // Pulso óptico concêntrico disparado no toque
  float pulseWave = exp(-pow((nr - (0.15 + (1.0 - uPulse) * 0.9)) * 7.5, 2.0)) * uPulse;
  fluid += mix(uBright, uSpec, 0.5) * pulseWave * 0.42;

  // Iluminação de vidro óptico real (Fresnel + 2 luzes de estúdio)
  vec3 V = vec3(0.0, 0.0, 1.0);
  float fresnel = pow(max(1.0 - nz, 0.0001), 2.85);
  float innerRim = pow(max(1.0 - nz, 0.0001), 1.35);

  vec3 L1 = normalize(vec3(-0.48 + uPointer.x * 0.38, 0.64 - uPointer.y * 0.38, 0.82));
  vec3 H1 = normalize(L1 + V);
  float spec1 = pow(max(dot(N, H1), 0.0001), 36.0);
  float sheen1 = pow(max(dot(N, H1), 0.0001), 6.0);

  vec3 L2 = normalize(vec3(0.62 - uPointer.x * 0.25, -0.52 + uPointer.y * 0.25, 0.58));
  vec3 H2 = normalize(L2 + V);
  float spec2 = pow(max(dot(N, H2), 0.0001), 18.0);

  vec3 col = fluid * (0.64 + 0.42 * nz + 0.24 * uLevel) * uEnergy;
  col += mix(uBright, uSpec, 0.62) * fresnel * (0.78 + uLevel * 0.42 + uHigh * 0.25);
  col += uBright * innerRim * 0.16 * (1.0 - uMuted * 0.6);
  col += uSpec * (spec1 * 0.72 + sheen1 * 0.13) * (0.75 + uHigh * 0.35);
  col += mix(uBright, uSpec, 0.45) * spec2 * 0.32;

  // Suave escurecimento na borda extrema para peso de esfera de cristal
  col *= 0.86 + 0.22 * nz;

  // Composição com halo externo (alpha pré-multiplicado suave sem costura)
  float sphAlpha = sphereMask * clamp(0.84 + fresnel * 0.16, 0.0, 1.0);
  vec3 outCol = mix(haloCol, col, sphereMask);
  float outAlpha = max(haloAlpha, sphAlpha);
  gl_FragColor = vec4(outCol, clamp(outAlpha, 0.0, 1.0));
}
`;

function compileShader(gl, type, src) {
  const sh = gl.createShader(type);
  if (!sh) return null;
  gl.shaderSource(sh, src);
  gl.compileShader(sh);
  if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
    try { console.error('[MinervaOrb] Shader error:', gl.getShaderInfoLog(sh)); } catch {}
    gl.deleteShader(sh);
    return null;
  }
  return sh;
}

function createProgram(gl, vsSrc, fsSrc) {
  const vs = compileShader(gl, gl.VERTEX_SHADER, vsSrc);
  const fs = compileShader(gl, gl.FRAGMENT_SHADER, fsSrc);
  if (!vs || !fs) return null;
  const prog = gl.createProgram();
  gl.attachShader(prog, vs);
  gl.attachShader(prog, fs);
  gl.linkProgram(prog);
  gl.deleteShader(vs);
  gl.deleteShader(fs);
  if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
    try { console.error('[MinervaOrb] Link error:', gl.getProgramInfoLog(prog)); } catch {}
    gl.deleteProgram(prog);
    return null;
  }
  return prog;
}

// -- Classe Principal --------------------------------------------------------------------

export class MinervaOrb {
  /**
   * @param {HTMLCanvasElement} canvas
   * @param {{ particles?: number, centerY?: number }} [opts]
   */
  constructor(canvas, opts = {}) {
    this.canvas = canvas;
    this.centerY = typeof opts.centerY === 'number' ? opts.centerY : 0.42;
    this.rawState = 'idle';
    this.palKey = 'idle';
    this.stopped = false;
    this.dim = false;

    this.wantLevel = 0;
    this.wantBass = 0;
    this.wantMid = 0;
    this.wantHigh = 0;
    this.bins = new Float32Array(VOICE_BINS);

    this.level = 0;
    this.bass = 0;
    this.mid = 0;
    this.high = 0;
    this.prevWant = 0;
    this.lastRippleTime = 0;
    this.ripples = [];
    this.touchPulse = 0;

    this.targetPtrX = 0;
    this.targetPtrY = 0;
    this.ptrX = 0;
    this.ptrY = 0;

    // Overlay 2D minimalista (ondas etéreas em picos + arco âmbar em tool_call + fallback 2D)
    this.overlay = document.createElement('canvas');
    this.overlay.className = 'orb-overlay-canvas';
    this.overlay.setAttribute('aria-hidden', 'true');
    this.overlay.style.cssText =
      'position:absolute;inset:0;width:100%;height:100%;pointer-events:none;display:block;';
    if (canvas.parentElement) {
      canvas.parentElement.insertBefore(this.overlay, canvas.nextSibling);
    }
    this.oCtx = this.overlay.getContext('2d');

    this.cur = this._clonePal(PALETTES.idle);
    this.time = 0;
    this.last = performance.now();

    this.gl = null;
    this.glLost = false;
    this._initWebGL();

    this._onLost = (e) => { e.preventDefault(); this.glLost = true; };
    this._onRestored = () => { this.glLost = false; this._initWebGL(); };
    this.canvas.addEventListener('webglcontextlost', this._onLost, false);
    this.canvas.addEventListener('webglcontextrestored', this._onRestored, false);

    this.w = 0;
    this.h = 0;
    this.dpr = 1;
    this.resize();
    this.ro = new ResizeObserver(() => this.resize());
    this.ro.observe(canvas);

    this.reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    this.raf = requestAnimationFrame((now) => this._frame(now));
  }

  _clonePal(p) {
    return {
      deep: [...p.deep],
      mid: [...p.mid],
      bright: [...p.bright],
      spec: [...p.spec],
      ring: p.ring,
      speed: p.speed,
      energy: p.energy,
      scale: p.scale,
      swirl: p.swirl,
      amber: p.amber,
      muted: p.muted,
    };
  }

  _initWebGL() {
    const attrs = { alpha: true, antialias: true, premultipliedAlpha: false };
    const gl = this.canvas.getContext('webgl', attrs)
      || this.canvas.getContext('webgl2', attrs)
      || this.canvas.getContext('experimental-webgl', attrs);
    if (!gl) {
      this.gl = null;
      return;
    }

    const prog = createProgram(gl, VERT_SRC, FRAG_SRC);
    if (!prog) {
      this.gl = null;
      return;
    }

    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);

    this.gl = gl;
    this.prog = prog;
    this.quadBuf = buf;
    const u = (n) => gl.getUniformLocation(prog, n);
    this.locs = {
      aPos: gl.getAttribLocation(prog, 'aPos'),
      uRes: u('uRes'),
      uTime: u('uTime'),
      uCenter: u('uCenter'),
      uRadius: u('uRadius'),
      uLevel: u('uLevel'),
      uBass: u('uBass'),
      uMid: u('uMid'),
      uHigh: u('uHigh'),
      uPulse: u('uPulse'),
      uSpeed: u('uSpeed'),
      uEnergy: u('uEnergy'),
      uSwirl: u('uSwirl'),
      uAmber: u('uAmber'),
      uMuted: u('uMuted'),
      uPointer: u('uPointer'),
      uDeep: u('uDeep'),
      uMidCol: u('uMidCol'),
      uBright: u('uBright'),
      uSpec: u('uSpec'),
    };
  }

  resize() {
    this.dpr = Math.min(window.devicePixelRatio || 1, 2);
    this.w = this.canvas.clientWidth || window.innerWidth;
    this.h = this.canvas.clientHeight || window.innerHeight;
    const pw = Math.max(1, Math.round(this.w * this.dpr));
    const ph = Math.max(1, Math.round(this.h * this.dpr));
    this.canvas.width = pw;
    this.canvas.height = ph;
    this.overlay.width = pw;
    this.overlay.height = ph;
    if (this.gl) this.gl.viewport(0, 0, pw, ph);
  }

  setState(voiceState) {
    this.rawState = voiceState || 'idle';
    this.palKey = STATE_MAP[this.rawState] || 'idle';
  }

  setDim(dim) {
    this.dim = !!dim;
    const stage = this.canvas.parentElement;
    if (stage && stage.classList.contains('orb-layer')) {
      stage.classList.toggle('dim', this.dim);
    } else {
      this.canvas.classList.toggle('dim', this.dim);
      this.overlay.classList.toggle('dim', this.dim);
    }
  }

  setPointer(nx, ny) {
    this.targetPtrX = Math.max(-1, Math.min(1, Number(nx) || 0));
    this.targetPtrY = Math.max(-1, Math.min(1, Number(ny) || 0));
  }

  pulse(strength = 1.0) {
    const s = Math.max(0.2, Math.min(1.4, Number(strength) || 1.0));
    this.touchPulse = Math.max(this.touchPulse, s);
    this.ripples.push({ born: this.time, strength: s });
    if (this.ripples.length > MAX_RIPPLES) this.ripples.shift();
  }

  pushLevel(level = 0, bins = []) {
    const lv = Math.max(0, Math.min(1, Number(level) || 0));
    const srcLen = bins && bins.length ? bins.length : 0;
    if (srcLen > 0) {
      for (let k = 0; k < VOICE_BINS; k++) {
        const pos = (k / (VOICE_BINS - 1)) * (srcLen - 1);
        const i = Math.floor(pos);
        const f = pos - i;
        this.bins[k] = Math.max(0, Math.min(1, Number(bins[i] ?? 0) * (1 - f) + Number(bins[i + 1] ?? bins[i] ?? 0) * f));
      }
    } else {
      for (let k = 0; k < VOICE_BINS; k++) {
        this.bins[k] = lv * (0.5 + 0.5 * Math.sin(k * 0.4 + this.time * 2.0));
      }
    }
    const mean = (a, b) => {
      let s = 0;
      for (let i = a; i < b; i++) s += this.bins[i];
      return s / Math.max(1, b - a);
    };
    this.wantLevel = Math.max(this.wantLevel, lv);
    this.wantBass = Math.max(this.wantBass, Math.min(1, mean(0, 8) * 1.6));
    this.wantMid = Math.max(this.wantMid, Math.min(1, mean(8, 22) * 1.8));
    this.wantHigh = Math.max(this.wantHigh, Math.min(1, mean(22, VOICE_BINS) * 2.2));
  }

  _frame(now) {
    if (this.stopped) return;
    this.raf = requestAnimationFrame((t) => this._frame(t));
    const cap = ORB_FPS[this.rawState] ?? 30;
    if (cap > 0 && now - this.last < 1000 / cap - 2) return;
    const dt = Math.min(0.05, (now - this.last) / 1000);
    this.last = now;
    this.time += dt * (this.reduced ? 0.35 : 1.0);

    const target = PALETTES[this.palKey] || PALETTES.idle;
    const k = 1 - Math.exp(-dt * 3.4);
    for (let i = 0; i < 3; i++) {
      this.cur.deep[i] += (target.deep[i] - this.cur.deep[i]) * k;
      this.cur.mid[i] += (target.mid[i] - this.cur.mid[i]) * k;
      this.cur.bright[i] += (target.bright[i] - this.cur.bright[i]) * k;
      this.cur.spec[i] += (target.spec[i] - this.cur.spec[i]) * k;
    }
    this.cur.ring = target.ring;
    for (const key of ['speed', 'energy', 'scale', 'swirl', 'amber', 'muted']) {
      this.cur[key] += (target[key] - this.cur[key]) * k;
    }

    let wLv = this.wantLevel, wBs = this.wantBass, wMd = this.wantMid, wHi = this.wantHigh;
    this.wantLevel *= 0.87;
    this.wantBass *= 0.87;
    this.wantMid *= 0.87;
    this.wantHigh *= 0.87;

    if (this.palKey === 'thinking') {
      wLv = 0.16 + 0.08 * Math.sin(this.time * 3.4);
      wBs = wLv * 0.8;
      wMd = wLv;
      wHi = 0.18;
    } else if (this.palKey === 'muted') {
      wLv = wBs = wMd = wHi = 0;
    }

    const follow = (a, b) => a + (b - a) * (1 - Math.exp(-dt * (b > a ? 26 : 6.5)));
    this.level = follow(this.level, wLv);
    this.bass = follow(this.bass, wBs);
    this.mid = follow(this.mid, wMd);
    this.high = follow(this.high, wHi);
    this.touchPulse *= Math.exp(-dt * 2.1);

    if (wLv - this.prevWant > 0.14 && this.time - this.lastRippleTime > 0.28 && this.palKey !== 'muted') {
      this.ripples.push({ born: this.time, strength: Math.min(1, wLv + 0.18) });
      if (this.ripples.length > MAX_RIPPLES) this.ripples.shift();
      this.lastRippleTime = this.time;
    }
    this.prevWant = wLv;

    const pk = 1 - Math.exp(-dt * 4.8);
    this.ptrX += (this.targetPtrX - this.ptrX) * pk;
    this.ptrY += (this.targetPtrY - this.ptrY) * pk;
    this.targetPtrX *= Math.exp(-dt * 0.8);
    this.targetPtrY *= Math.exp(-dt * 0.8);

    const sphereR = Math.min(this.w, this.h * 0.78) * 0.255 * this.cur.scale;

    if (this.gl && !this.glLost) {
      this._drawWebGL(sphereR);
      this._drawOverlay(sphereR, false);
    } else {
      this._drawOverlay(sphereR, true);
    }
  }

  _drawWebGL(sphereR) {
    const gl = this.gl;
    const l = this.locs;
    const c = this.cur;

    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.useProgram(this.prog);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.quadBuf);
    gl.enableVertexAttribArray(l.aPos);
    gl.vertexAttribPointer(l.aPos, 2, gl.FLOAT, false, 0, 0);

    gl.uniform2f(l.uRes, this.w * this.dpr, this.h * this.dpr);
    gl.uniform1f(l.uTime, this.time);
    // WebGL UV Y sobe de baixo para cima
    gl.uniform2f(l.uCenter, 0.5, 1.0 - this.centerY);
    gl.uniform1f(l.uRadius, sphereR * this.dpr);
    gl.uniform1f(l.uLevel, this.level);
    gl.uniform1f(l.uBass, this.bass);
    gl.uniform1f(l.uMid, this.mid);
    gl.uniform1f(l.uHigh, this.high);
    gl.uniform1f(l.uPulse, this.touchPulse);
    gl.uniform1f(l.uSpeed, c.speed);
    gl.uniform1f(l.uEnergy, c.energy);
    gl.uniform1f(l.uSwirl, c.swirl);
    gl.uniform1f(l.uAmber, c.amber);
    gl.uniform1f(l.uMuted, c.muted);
    gl.uniform2f(l.uPointer, this.ptrX, this.ptrY);
    gl.uniform3fv(l.uDeep, c.deep);
    gl.uniform3fv(l.uMidCol, c.mid);
    gl.uniform3fv(l.uBright, c.bright);
    gl.uniform3fv(l.uSpec, c.spec);

    gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
  }

  _drawOverlay(sphereR, fallback2D) {
    const ctx = this.oCtx;
    if (!ctx) return;
    const { w, h, dpr, cur, level, time } = this;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const cx = w / 2;
    const cy = h * this.centerY;

    // Fallback Canvas 2D sedoso (esfera fluida sem linhas ou bolinhas)
    if (fallback2D) {
      const r = sphereR * (1 + this.bass * 0.05 + level * 0.03 + this.touchPulse * 0.04);
      const halo = ctx.createRadialGradient(cx, cy, r * 0.3, cx, cy, r * 1.9);
      halo.addColorStop(0, `${cur.ring}${(0.28 * cur.energy).toFixed(3)})`);
      halo.addColorStop(1, `${cur.ring}0)`);
      ctx.fillStyle = halo;
      ctx.beginPath();
      ctx.arc(cx, cy, r * 1.9, 0, Math.PI * 2);
      ctx.fill();

      ctx.save();
      ctx.beginPath();
      ctx.arc(cx, cy, r, 0, Math.PI * 2);
      ctx.clip();

      const rgb = (arr) => `${Math.round(arr[0] * 255)}, ${Math.round(arr[1] * 255)}, ${Math.round(arr[2] * 255)}`;
      const base = ctx.createRadialGradient(cx - r * 0.25, cy - r * 0.28, r * 0.1, cx, cy, r * 1.15);
      base.addColorStop(0, `rgb(${rgb(cur.bright)})`);
      base.addColorStop(0.55, `rgb(${rgb(cur.mid)})`);
      base.addColorStop(1, `rgb(${rgb(cur.deep)})`);
      ctx.fillStyle = base;
      ctx.fillRect(cx - r, cy - r, r * 2, r * 2);

      // Correntes fluidas suaves internas
      ctx.globalCompositeOperation = 'lighter';
      for (let i = 0; i < 3; i++) {
        const a = time * (0.45 + i * 0.18) + (i * Math.PI * 2) / 3;
        const bx = cx + Math.cos(a) * r * 0.34;
        const by = cy + Math.sin(a * 1.2) * r * 0.30;
        const bg = ctx.createRadialGradient(bx, by, 0, bx, by, r * 0.85);
        bg.addColorStop(0, `rgba(${rgb(i === 2 ? cur.spec : cur.bright)}, 0.42)`);
        bg.addColorStop(1, `rgba(${rgb(cur.mid)}, 0)`);
        ctx.fillStyle = bg;
        ctx.fillRect(cx - r, cy - r, r * 2, r * 2);
      }

      // Reflexo vítreo superior esquerdo
      ctx.globalCompositeOperation = 'source-over';
      const spec = ctx.createRadialGradient(cx - r * 0.36, cy - r * 0.38, 0, cx - r * 0.28, cy - r * 0.32, r * 0.62);
      spec.addColorStop(0, 'rgba(240, 249, 255, 0.58)');
      spec.addColorStop(1, 'rgba(240, 249, 255, 0)');
      ctx.fillStyle = spec;
      ctx.fillRect(cx - r, cy - r, r * 2, r * 2);
      ctx.restore();

      // Borda Fresnel sutil
      ctx.strokeStyle = `${cur.ring}0.55)`;
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.arc(cx, cy, r, 0, Math.PI * 2);
      ctx.stroke();
    }

    // Ondas etéreas somente em picos de voz ou toque (zero poluição em repouso)
    for (let i = this.ripples.length - 1; i >= 0; i--) {
      const age = time - this.ripples[i].born;
      if (age > 1.45) {
        this.ripples.splice(i, 1);
        continue;
      }
      const p = age / 1.45;
      const rr = sphereR * (1.03 + p * 0.52);
      const alpha = (1 - p) * (1 - p) * 0.28 * this.ripples[i].strength;
      ctx.strokeStyle = `${cur.ring}${alpha.toFixed(3)})`;
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.arc(cx, cy, rr, 0, Math.PI * 2);
      ctx.stroke();
    }

    // Arco fino âmbar somente durante tool_call
    if (cur.amber > 0.05) {
      ctx.strokeStyle = `rgba(251, 191, 36, ${(cur.amber * 0.58).toFixed(3)})`;
      ctx.lineWidth = 1.4;
      ctx.lineCap = 'round';
      const s = time * 2.15;
      ctx.beginPath();
      ctx.arc(cx, cy, sphereR * 1.18, s, s + 0.92);
      ctx.stroke();
      ctx.lineCap = 'butt';
    }
  }

  destroy() {
    this.stopped = true;
    cancelAnimationFrame(this.raf);
    if (this.ro) this.ro.disconnect();
    this.canvas.removeEventListener('webglcontextlost', this._onLost);
    this.canvas.removeEventListener('webglcontextrestored', this._onRestored);
    if (this.overlay && this.overlay.parentElement) {
      this.overlay.parentElement.removeChild(this.overlay);
    }
    if (this.gl) {
      try {
        if (this.quadBuf) this.gl.deleteBuffer(this.quadBuf);
        if (this.prog) this.gl.deleteProgram(this.prog);
      } catch {}
    }
  }
}

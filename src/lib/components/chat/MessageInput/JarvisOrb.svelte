<script lang="ts">
	import { onMount } from 'svelte';
	import type { Readable } from 'svelte/store';
	import { jarvisVoice, voiceBins as jarvisBins, VOICE_BINS } from '$lib/stores/jarvisVoice';

	// Props preservadas (Chamada de voz do Chat e Modo Voz /voice).
	export let voice: Readable<{ state: string; level: number; bass: number; high: number; real: boolean }> =
		jarvisVoice;
	export let bins: Float32Array = jarvisBins;
	export let particles = 6000;
	/** Teto de quadros por segundo por estado (0 = sem teto). */
	export let maxFps: Record<string, number> = {};

	// Minerva Liquid-Glass Singularity — esfera óptica fluida WebGL 1.0 (GLSL ES 1.00 estrito).
	let stageEl: HTMLDivElement;
	let glCanvas: HTMLCanvasElement;
	let overlayCanvas: HTMLCanvasElement;

	const MAX_RIPPLES = 4;

	type Palette = {
		deep: [number, number, number];
		mid: [number, number, number];
		bright: [number, number, number];
		spec: [number, number, number];
		ring: string;
		speed: number;
		energy: number;
		scale: number;
		swirl: number;
		amber: number;
		muted: number;
	};

	const PALETTES: Record<string, Palette> = {
		idle: {
			deep: [0.035, 0.176, 0.361],
			mid: [0.008, 0.518, 0.78],
			bright: [0.22, 0.741, 0.973],
			spec: [0.878, 0.949, 1.0],
			ring: 'rgba(125, 211, 252, ',
			speed: 0.28,
			energy: 0.88,
			scale: 0.96,
			swirl: 0.18,
			amber: 0.0,
			muted: 0.0
		},
		listening: {
			deep: [0.008, 0.282, 0.51],
			mid: [0.055, 0.647, 0.914],
			bright: [0.32, 0.8, 0.988],
			spec: [0.941, 0.98, 1.0],
			ring: 'rgba(56, 189, 248, ',
			speed: 0.56,
			energy: 1.08,
			scale: 1.03,
			swirl: 0.36,
			amber: 0.0,
			muted: 0.0
		},
		speaking: {
			deep: [0.012, 0.38, 0.56],
			mid: [0.024, 0.714, 0.831],
			bright: [0.133, 0.827, 0.933],
			spec: [0.961, 0.992, 1.0],
			ring: 'rgba(34, 211, 238, ',
			speed: 0.72,
			energy: 1.22,
			scale: 1.06,
			swirl: 0.52,
			amber: 0.0,
			muted: 0.0
		},
		thinking: {
			deep: [0.075, 0.196, 0.51],
			mid: [0.173, 0.427, 0.898],
			bright: [0.431, 0.647, 0.988],
			spec: [0.902, 0.937, 1.0],
			ring: 'rgba(129, 140, 248, ',
			speed: 0.95,
			energy: 1.12,
			scale: 0.97,
			swirl: 0.88,
			amber: 0.0,
			muted: 0.0
		},
		tool_call: {
			deep: [0.035, 0.255, 0.478],
			mid: [0.055, 0.565, 0.82],
			bright: [0.22, 0.741, 0.973],
			spec: [0.996, 0.953, 0.78],
			ring: 'rgba(251, 191, 36, ',
			speed: 0.78,
			energy: 1.12,
			scale: 1.0,
			swirl: 0.58,
			amber: 1.0,
			muted: 0.0
		},
		muted: {
			deep: [0.102, 0.137, 0.196],
			mid: [0.2, 0.255, 0.333],
			bright: [0.38, 0.455, 0.545],
			spec: [0.64, 0.7, 0.78],
			ring: 'rgba(148, 163, 184, ',
			speed: 0.12,
			energy: 0.58,
			scale: 0.92,
			swirl: 0.05,
			amber: 0.0,
			muted: 1.0
		}
	};

	const VERT_SRC = `
attribute vec2 aPos;
varying vec2 vUv;
void main() {
  vUv = aPos * 0.5 + 0.5;
  gl_Position = vec4(aPos, 0.0, 1.0);
}`;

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
  return mix(mix(hash21(i), hash21(i + vec2(1.0, 0.0)), u.x),
             mix(hash21(i + vec2(0.0, 1.0)), hash21(i + vec2(1.0, 1.0)), u.x), u.y);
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
  d.y = -d.y;
  float r = length(d);
  float ang = atan(d.y, d.x);
  float wob = sin(ang * 2.0 + uTime * 1.35) * (0.008 + uBass * 0.036)
            + cos(ang * 3.0 - uTime * 1.05) * (0.006 + uMid * 0.028)
            + sin(ang * 5.0 + uTime * 2.10) * (uHigh * 0.018);
  float rad = 1.0 + uBass * 0.042 + uLevel * 0.022 + uPulse * 0.035 + wob;
  float nr = r / max(rad, 0.2);

  float haloFall = exp(-max(nr - 0.82, 0.0) * 2.55);
  float haloMask = smoothstep(2.6, 0.55, nr);
  vec3 haloCol = mix(uMidCol, uBright, 0.45) * haloFall * haloMask * (0.28 + uLevel * 0.30 + uPulse * 0.22) * uEnergy;
  float haloAlpha = clamp(haloFall * haloMask * (0.38 + uLevel * 0.28 + uPulse * 0.20) * uEnergy, 0.0, 0.72);

  float sphereMask = 1.0 - smoothstep(0.985, 1.018, nr);
  if (sphereMask <= 0.001) {
    gl_FragColor = vec4(haloCol, haloAlpha);
    return;
  }

  vec2 sp = d / max(rad, 0.2);
  float nz = sqrt(max(0.0, 1.0 - dot(sp, sp)));
  vec3 N = normalize(vec3(sp.x, sp.y, nz + 0.001));

  float t = uTime * (0.32 + uSpeed * 0.55);
  float twist = nr * (0.75 + uSwirl * 1.45) + uPulse * 0.5;
  float ct = cos(twist + t * 0.22);
  float st = sin(twist + t * 0.22);
  vec2 fp = vec2(sp.x * ct - sp.y * st, sp.x * st + sp.y * ct) * (1.72 + uSwirl * 0.35) + uPointer * 0.22;

  float lobe = 0.5 + 0.5 * cos(ang * 3.0 - t * 0.9 + nr * 2.2);
  vec2 q = vec2(fbm(fp + vec2(t * 0.42, -t * 0.28)), fbm(fp + vec2(-t * 0.31 + 3.4, t * 0.39 + 1.2)));
  vec2 rWarp = vec2(fbm(fp + 2.3 * q + vec2(1.7 - t * 0.24, 9.2 + t * 0.18)), fbm(fp + 2.3 * q + vec2(8.3 + t * 0.21, 2.8 - t * 0.27)));
  float f = fbm(fp + 2.0 * rWarp + vec2(lobe * 0.35, -t * 0.15));

  float silk = smoothstep(0.18, 0.88, f);
  float ridge = pow(max(1.0 - abs(f * 2.0 - 1.0), 0.0001), 2.8);
  float coreGlow = exp(-nr * nr * 2.1) * (0.48 + uLevel * 0.55 + uPulse * 0.35);

  vec3 fluid = mix(uDeep, uMidCol, silk * 0.88 + 0.12 * lobe);
  fluid = mix(fluid, uBright, clamp(ridge * 0.72 + coreGlow * 0.52 + q.x * 0.16, 0.0, 1.0));
  vec3 amber = vec3(0.984, 0.749, 0.141);
  float amberBand = smoothstep(0.45, 0.92, rWarp.x) * (0.5 + 0.5 * sin(ang * 2.0 - t * 2.2));
  fluid = mix(fluid, amber, clamp(uAmber * amberBand * 0.62, 0.0, 0.75));
  float pulseWave = exp(-pow((nr - (0.15 + (1.0 - uPulse) * 0.9)) * 7.5, 2.0)) * uPulse;
  fluid += mix(uBright, uSpec, 0.5) * pulseWave * 0.42;

  vec3 V = vec3(0.0, 0.0, 1.0);
  float fresnel = pow(max(1.0 - nz, 0.0001), 2.85);
  float innerRim = pow(max(1.0 - nz, 0.0001), 1.35);
  vec3 L1 = normalize(vec3(-0.48 + uPointer.x * 0.38, 0.64 - uPointer.y * 0.38, 0.82));
  vec3 H1 = normalize(L1 + V);
  float spec1 = pow(max(dot(N, H1), 0.0001), 36.0);
  float sheen1 = pow(max(dot(N, H1), 0.0001), 6.0);
  vec3 L2 = normalize(vec3(0.62 - uPointer.x * 0.25, -0.52 + uPointer.y * 0.25, 0.58));
  float spec2 = pow(max(dot(N, normalize(L2 + V)), 0.0001), 18.0);

  vec3 col = fluid * (0.64 + 0.42 * nz + 0.24 * uLevel) * uEnergy;
  col += mix(uBright, uSpec, 0.62) * fresnel * (0.78 + uLevel * 0.42 + uHigh * 0.25);
  col += uBright * innerRim * 0.16 * (1.0 - uMuted * 0.6);
  col += uSpec * (spec1 * 0.72 + sheen1 * 0.13) * (0.75 + uHigh * 0.35);
  col += mix(uBright, uSpec, 0.45) * spec2 * 0.32;
  col *= 0.86 + 0.22 * nz;

  float sphAlpha = sphereMask * clamp(0.84 + fresnel * 0.16, 0.0, 1.0);
  gl_FragColor = vec4(mix(haloCol, col, sphereMask), clamp(max(haloAlpha, sphAlpha), 0.0, 1.0));
}`;

	onMount(() => {
		const oCtx = overlayCanvas.getContext('2d');
		const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
		const compile = (gl: WebGLRenderingContext, type: number, src: string) => {
			const sh = gl.createShader(type);
			if (!sh) return null;
			gl.shaderSource(sh, src);
			gl.compileShader(sh);
			if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
				gl.deleteShader(sh);
				return null;
			}
			return sh;
		};

		let gl: WebGLRenderingContext | null = null;
		let glLost = false;
		let prog: WebGLProgram | null = null;
		let buf: WebGLBuffer | null = null;
		let locs: Record<string, any> = {};

		const initGL = () => {
			const attrs = { alpha: true, antialias: true, premultipliedAlpha: false };
			gl = (glCanvas.getContext('webgl', attrs) || glCanvas.getContext('webgl2', attrs)) as WebGLRenderingContext | null;
			if (!gl) return;
			const vs = compile(gl, gl.VERTEX_SHADER, VERT_SRC);
			const fs = compile(gl, gl.FRAGMENT_SHADER, FRAG_SRC);
			if (!vs || !fs) { gl = null; return; }
			prog = gl.createProgram();
			if (!prog) { gl = null; return; }
			gl.attachShader(prog, vs);
			gl.attachShader(prog, fs);
			gl.linkProgram(prog);
			gl.deleteShader(vs);
			gl.deleteShader(fs);
			if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) { gl.deleteProgram(prog); gl = null; return; }
			buf = gl.createBuffer();
			gl.bindBuffer(gl.ARRAY_BUFFER, buf);
			gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
			const u = (n: string) => gl!.getUniformLocation(prog!, n);
			locs = {
				aPos: gl.getAttribLocation(prog, 'aPos'),
				uRes: u('uRes'), uTime: u('uTime'), uCenter: u('uCenter'), uRadius: u('uRadius'),
				uLevel: u('uLevel'), uBass: u('uBass'), uMid: u('uMid'), uHigh: u('uHigh'),
				uPulse: u('uPulse'), uSpeed: u('uSpeed'), uEnergy: u('uEnergy'), uSwirl: u('uSwirl'),
				uAmber: u('uAmber'), uMuted: u('uMuted'), uPointer: u('uPointer'),
				uDeep: u('uDeep'), uMidCol: u('uMidCol'), uBright: u('uBright'), uSpec: u('uSpec')
			};
		};
		initGL();

		const onLost = (e: Event) => { e.preventDefault(); glLost = true; };
		const onRestored = () => { glLost = false; initGL(); };
		glCanvas.addEventListener('webglcontextlost', onLost, false);
		glCanvas.addEventListener('webglcontextrestored', onRestored, false);

		let w = 0, h = 0, dpr = 1;
		const resize = () => {
			dpr = Math.min(window.devicePixelRatio || 1, 2);
			w = stageEl.clientWidth || 1;
			h = stageEl.clientHeight || 1;
			const pw = Math.max(1, Math.round(w * dpr));
			const ph = Math.max(1, Math.round(h * dpr));
			glCanvas.width = pw; glCanvas.height = ph;
			overlayCanvas.width = pw; overlayCanvas.height = ph;
			if (gl) gl.viewport(0, 0, pw, ph);
		};
		resize();
		const ro = new ResizeObserver(resize);
		ro.observe(stageEl);

		let targetPtrX = 0, targetPtrY = 0, ptrX = 0, ptrY = 0;
		const onMove = (e: PointerEvent) => {
			targetPtrX = (e.clientX / Math.max(1, window.innerWidth)) * 2 - 1;
			targetPtrY = (e.clientY / Math.max(1, window.innerHeight)) * 2 - 1;
		};
		window.addEventListener('pointermove', onMove, { passive: true });

		const cur: Palette = {
			...PALETTES.idle,
			deep: [...PALETTES.idle.deep] as [number, number, number],
			mid: [...PALETTES.idle.mid] as [number, number, number],
			bright: [...PALETTES.idle.bright] as [number, number, number],
			spec: [...PALETTES.idle.spec] as [number, number, number]
		};
		const ripples: { born: number; strength: number }[] = [];
		let level = 0, bass = 0, mid = 0, high = 0, prevWant = 0, lastRipple = 0;
		let time = 0, last = performance.now(), stopped = false, raf = 0;

		const frame = (now: number) => {
			if (stopped) return;
			raf = requestAnimationFrame(frame);
			const v = $voice;
			const cap = maxFps[v.state] ?? 0;
			if (cap > 0 && now - last < 1000 / cap - 2) return;
			const dt = Math.min(0.05, (now - last) / 1000);
			last = now;
			time += dt * (reduced ? 0.35 : 1.0);

			const target = PALETTES[v.state] ?? PALETTES.idle;
			const k = 1 - Math.exp(-dt * 3.4);
			for (let i = 0; i < 3; i++) {
				cur.deep[i] += (target.deep[i] - cur.deep[i]) * k;
				cur.mid[i] += (target.mid[i] - cur.mid[i]) * k;
				cur.bright[i] += (target.bright[i] - cur.bright[i]) * k;
				cur.spec[i] += (target.spec[i] - cur.spec[i]) * k;
			}
			cur.ring = target.ring;
			cur.speed += (target.speed - cur.speed) * k;
			cur.energy += (target.energy - cur.energy) * k;
			cur.scale += (target.scale - cur.scale) * k;
			cur.swirl += (target.swirl - cur.swirl) * k;
			cur.amber += (target.amber - cur.amber) * k;
			cur.muted += (target.muted - cur.muted) * k;

			let wLv = v.level, wBs = v.bass, wHi = v.high;
			let wMd = 0;
			if (bins && bins.length >= 22) {
				let s = 0;
				for (let i = 8; i < 22; i++) s += bins[i] || 0;
				wMd = Math.min(1, (s / 14) * 1.8);
			} else {
				wMd = wLv;
			}
			if (v.state === 'speaking' && !v.real) {
				const syll = Math.max(0, Math.sin(time * 6.4) * Math.sin(time * 2.3 + 1));
				wLv = 0.15 + 0.6 * syll;
				wBs = wLv * 0.8;
				wMd = wLv * 0.9;
				wHi = 0.3 * wLv;
			} else if (v.state === 'thinking') {
				wLv = 0.16 + 0.08 * Math.sin(time * 3.4);
				wBs = wLv * 0.8; wMd = wLv; wHi = 0.18;
			} else if (v.state === 'muted' || v.state === 'idle') {
				wLv = wBs = wMd = wHi = 0;
			}

			const follow = (a: number, b: number) => a + (b - a) * (1 - Math.exp(-dt * (b > a ? 26 : 6.5)));
			level = follow(level, wLv);
			bass = follow(bass, wBs);
			mid = follow(mid, wMd);
			high = follow(high, wHi);

			if (wLv - prevWant > 0.14 && time - lastRipple > 0.28 && v.state !== 'muted' && v.state !== 'idle') {
				ripples.push({ born: time, strength: Math.min(1, wLv + 0.18) });
				if (ripples.length > MAX_RIPPLES) ripples.shift();
				lastRipple = time;
			}
			prevWant = wLv;

			const pk = 1 - Math.exp(-dt * 4.5);
			ptrX += (targetPtrX - ptrX) * pk;
			ptrY += (targetPtrY - ptrY) * pk;

			const cyFrac = 0.44;
			const sphereR = Math.min(w, h * 0.78) * 0.255 * cur.scale;

			if (gl && !glLost && prog && buf) {
				gl.clearColor(0, 0, 0, 0);
				gl.clear(gl.COLOR_BUFFER_BIT);
				gl.useProgram(prog);
				gl.bindBuffer(gl.ARRAY_BUFFER, buf);
				gl.enableVertexAttribArray(locs.aPos);
				gl.vertexAttribPointer(locs.aPos, 2, gl.FLOAT, false, 0, 0);
				gl.uniform2f(locs.uRes, w * dpr, h * dpr);
				gl.uniform1f(locs.uTime, time);
				gl.uniform2f(locs.uCenter, 0.5, 1.0 - cyFrac);
				gl.uniform1f(locs.uRadius, sphereR * dpr);
				gl.uniform1f(locs.uLevel, level);
				gl.uniform1f(locs.uBass, bass);
				gl.uniform1f(locs.uMid, mid);
				gl.uniform1f(locs.uHigh, high);
				gl.uniform1f(locs.uPulse, 0);
				gl.uniform1f(locs.uSpeed, cur.speed);
				gl.uniform1f(locs.uEnergy, cur.energy);
				gl.uniform1f(locs.uSwirl, cur.swirl);
				gl.uniform1f(locs.uAmber, cur.amber);
				gl.uniform1f(locs.uMuted, cur.muted);
				gl.uniform2f(locs.uPointer, ptrX, ptrY);
				gl.uniform3fv(locs.uDeep, cur.deep);
				gl.uniform3fv(locs.uMidCol, cur.mid);
				gl.uniform3fv(locs.uBright, cur.bright);
				gl.uniform3fv(locs.uSpec, cur.spec);
				gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
			}

			if (oCtx) {
				oCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
				oCtx.clearRect(0, 0, w, h);
				const cx = w / 2, cy = h * cyFrac;

				if (!gl || glLost) {
					const r = sphereR * (1 + bass * 0.05 + level * 0.03);
					const rgb = (arr: number[]) => `${Math.round(arr[0] * 255)}, ${Math.round(arr[1] * 255)}, ${Math.round(arr[2] * 255)}`;
					oCtx.save();
					oCtx.beginPath();
					oCtx.arc(cx, cy, r, 0, Math.PI * 2);
					oCtx.clip();
					const base = oCtx.createRadialGradient(cx - r * 0.25, cy - r * 0.28, r * 0.1, cx, cy, r * 1.15);
					base.addColorStop(0, `rgb(${rgb(cur.bright)})`);
					base.addColorStop(0.55, `rgb(${rgb(cur.mid)})`);
					base.addColorStop(1, `rgb(${rgb(cur.deep)})`);
					oCtx.fillStyle = base;
					oCtx.fillRect(cx - r, cy - r, r * 2, r * 2);
					oCtx.restore();
				}

				for (let i = ripples.length - 1; i >= 0; i--) {
					const age = time - ripples[i].born;
					if (age > 1.45) { ripples.splice(i, 1); continue; }
					const p = age / 1.45;
					oCtx.strokeStyle = `${cur.ring}${((1 - p) * (1 - p) * 0.28 * ripples[i].strength).toFixed(3)})`;
					oCtx.lineWidth = 1.2;
					oCtx.beginPath();
					oCtx.arc(cx, cy, sphereR * (1.03 + p * 0.52), 0, Math.PI * 2);
					oCtx.stroke();
				}

				if (cur.amber > 0.05) {
					oCtx.strokeStyle = `rgba(251, 191, 36, ${(cur.amber * 0.58).toFixed(3)})`;
					oCtx.lineWidth = 1.4;
					oCtx.lineCap = 'round';
					oCtx.beginPath();
					oCtx.arc(cx, cy, sphereR * 1.18, time * 2.15, time * 2.15 + 0.92);
					oCtx.stroke();
					oCtx.lineCap = 'butt';
				}
			}
		};
		raf = requestAnimationFrame(frame);

		return () => {
			stopped = true;
			cancelAnimationFrame(raf);
			ro.disconnect();
			window.removeEventListener('pointermove', onMove);
			glCanvas.removeEventListener('webglcontextlost', onLost);
			glCanvas.removeEventListener('webglcontextrestored', onRestored);
		};
	});
</script>

<div bind:this={stageEl} class="jarvis-orb" aria-hidden="true">
	<canvas bind:this={glCanvas} class="layer"></canvas>
	<canvas bind:this={overlayCanvas} class="layer"></canvas>
</div>

<style>
	.jarvis-orb {
		position: relative;
		width: 100%;
		height: 100%;
		display: block;
	}
	.layer {
		position: absolute;
		inset: 0;
		width: 100%;
		height: 100%;
		display: block;
		pointer-events: none;
	}
</style>

<script lang="ts">
	import { onMount } from 'svelte';
	import type { Readable } from 'svelte/store';
	import { jarvisVoice, voiceBins as jarvisBins, VOICE_BINS } from '$lib/stores/jarvisVoice';

	// Padrões = chamada de voz do Chat. O Modo Voz (/voice) passa a própria store,
	// menos partículas e um teto de quadros (UHD 620).
	export let voice: Readable<{ state: string; level: number; bass: number; high: number; real: boolean }> =
		jarvisVoice;
	export let bins: Float32Array = jarvisBins;
	export let particles = 6000;
	/** Teto de quadros por segundo por estado (0 = sem teto). */
	export let maxFps: Record<string, number> = {};

	// Esfera de partículas da Minerva, desenhada em canvas 2D (sem dependências).
	// Inspirada no HUD "Emma": a forma muda conforme o estado e segue o volume da voz:
	//  - volume geral  → tamanho, brilho e ondulação da esfera
	//  - graves        → "batida" da esfera
	//  - agudos        → brilho/cintilação das partículas
	//  - espectro      → barras ao redor, que dançam com a voz
	//  - picos de voz  → ondas que se espalham para fora

	let canvas: HTMLCanvasElement;

	type Look = {
		hue: number; // matiz base (azul → ciano → violeta)
		sat: number;
		light: number;
		spin: number; // velocidade de rotação
		wave: number; // quanto a superfície ondula em repouso
		swirl: number; // torção durante o "pensando"
		radius: number; // escala base
		energy: number; // brilho geral
	};

	const LOOKS: Record<string, Look> = {
		listening: { hue: 214, sat: 90, light: 66, spin: 0.16, wave: 0.04, swirl: 0, radius: 1, energy: 0.85 },
		thinking: { hue: 252, sat: 88, light: 70, spin: 0.55, wave: 0.03, swirl: 1, radius: 0.9, energy: 1 },
		speaking: { hue: 192, sat: 92, light: 68, spin: 0.24, wave: 0.03, swirl: 0, radius: 1.02, energy: 1.1 },
		muted: { hue: 218, sat: 18, light: 55, spin: 0.05, wave: 0.01, swirl: 0, radius: 0.96, energy: 0.35 },
		idle: { hue: 218, sat: 30, light: 58, spin: 0.06, wave: 0.015, swirl: 0, radius: 0.96, energy: 0.45 },
		tool_call: { hue: 38, sat: 90, light: 62, spin: 0.4, wave: 0.03, swirl: 0.6, radius: 0.94, energy: 1 }
	};

	const N = particles;
	const STARS = 120;
	const MAX_RIPPLES = 6;

	onMount(() => {
		const ctx = canvas.getContext('2d');
		if (!ctx) return;

		// Pontos distribuídos na esfera (espiral de Fibonacci) + sorteio fixo por ponto.
		const px = new Float32Array(N);
		const py = new Float32Array(N);
		const pz = new Float32Array(N);
		const pr = new Float32Array(N);
		const golden = Math.PI * (3 - Math.sqrt(5));
		for (let i = 0; i < N; i++) {
			const y = 1 - (i / (N - 1)) * 2;
			const r = Math.sqrt(1 - y * y);
			const t = golden * i;
			px[i] = Math.cos(t) * r;
			py[i] = y;
			pz[i] = Math.sin(t) * r;
			pr[i] = Math.random();
		}
		const sx = new Float32Array(STARS);
		const sy = new Float32Array(STARS);
		const ss = new Float32Array(STARS);
		for (let i = 0; i < STARS; i++) {
			sx[i] = Math.random();
			sy[i] = Math.random();
			ss[i] = Math.random();
		}

		let w = 0;
		let h = 0;
		let dpr = 1;
		const resize = () => {
			dpr = Math.min(window.devicePixelRatio || 1, 2);
			w = canvas.clientWidth;
			h = canvas.clientHeight;
			canvas.width = Math.max(1, Math.round(w * dpr));
			canvas.height = Math.max(1, Math.round(h * dpr));
		};
		resize();
		const ro = new ResizeObserver(resize);
		ro.observe(canvas);

		const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

		// Valores suavizados (cada um caminha até o alvo do estado atual).
		const cur = { ...LOOKS.listening };
		// Áudio suavizado: sobe rápido (acompanha a sílaba) e desce devagar (não pisca).
		let level = 0;
		let bass = 0;
		let high = 0;
		let prevWant = 0;
		let lastRipple = 0;
		const smooth = new Float32Array(VOICE_BINS);
		const ripples: { born: number; strength: number }[] = [];
		let angle = 0;
		let last = performance.now();
		let raf = 0;
		let stopped = false;

		const lerp = (a: number, b: number, k: number) => a + (b - a) * k;
		const follow = (from: number, to: number, dt: number) =>
			from + (to - from) * (1 - Math.exp(-dt * (to > from ? 32 : 7)));

		const frame = (now: number) => {
			if (stopped) return;
			raf = requestAnimationFrame(frame);
			const cap = maxFps[$voice.state] ?? 0;
			if (cap > 0 && now - last < 1000 / cap - 2) return;
			const dt = Math.min(0.05, (now - last) / 1000);
			last = now;
			const time = now / 1000;

			const v = $voice;
			const state = v.state;
			const target = LOOKS[state] ?? LOOKS.listening;
			const k = 1 - Math.exp(-dt * 3.2);
			for (const key of Object.keys(target) as (keyof Look)[]) cur[key] = lerp(cur[key], target[key], k);

			// Volume, graves, agudos e espectro: reais; só simulados quando não há áudio para medir
			// (voz do navegador) ou enquanto a Minerva "pensa".
			let wantLevel = v.level;
			let wantBass = v.bass;
			let wantHigh = v.high;
			if (state === 'speaking' && !v.real) {
				const syll = Math.max(0, Math.sin(time * 6.4) * Math.sin(time * 2.3 + 1));
				wantLevel = 0.15 + 0.6 * syll;
				wantBass = wantLevel * 0.8;
				wantHigh = 0.3 * wantLevel * (0.5 + 0.5 * Math.sin(time * 17));
				for (let i = 0; i < VOICE_BINS; i++) {
					const shape = Math.exp(-Math.pow((i - 9 - 4 * Math.sin(time * 1.7)) / 10, 2));
					bins[i] = wantLevel * shape * (0.55 + 0.45 * Math.sin(time * 9 + i * 1.3));
				}
			} else if (state === 'thinking') {
				wantLevel = 0.18 + 0.08 * Math.sin(time * 4);
				wantBass = wantLevel;
				wantHigh = 0.1;
				bins.fill(0);
			} else if (state === 'muted' || state === 'idle') {
				wantLevel = wantBass = wantHigh = 0;
			}
			level = follow(level, wantLevel, dt);
			bass = follow(bass, wantBass, dt);
			high = follow(high, wantHigh, dt);
			for (let i = 0; i < VOICE_BINS; i++) smooth[i] = follow(smooth[i], bins[i], dt);

			// Pico de voz → onda que se espalha (no máximo uma a cada 0,12 s).
			if (wantLevel - prevWant > 0.1 && time - lastRipple > 0.12 && state !== 'muted' && state !== 'idle') {
				ripples.push({ born: time, strength: Math.min(1, wantLevel + 0.25) });
				if (ripples.length > MAX_RIPPLES) ripples.shift();
				lastRipple = time;
			}
			prevWant = wantLevel;

			angle += dt * cur.spin * (reduced ? 0.3 : 1) * (1 + level * 1.2);

			ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
			ctx.clearRect(0, 0, w, h);
			ctx.globalCompositeOperation = 'lighter';

			const cx = w / 2;
			const cy = h * 0.44;
			// A esfera "bate" com os graves e cresce um pouco com o volume.
			const R = Math.min(w, h * 1.1) * 0.2 * cur.radius * (1 + bass * 0.13 + level * 0.05);
			const hue = cur.hue + high * 14; // agudos puxam a cor para o ciano
			const col = (a: number, dl = 0) =>
				`hsla(${hue}, ${cur.sat}%, ${Math.min(96, cur.light + dl)}%, ${Math.max(0, Math.min(1, a))})`;

			// Estrelas ao fundo, devagar.
			for (let i = 0; i < STARS; i++) {
				const x = ((sx[i] + time * 0.002 * (0.4 + ss[i])) % 1) * w;
				const y = sy[i] * h;
				const tw = 0.35 + 0.65 * Math.abs(Math.sin(time * (0.4 + ss[i]) + i));
				ctx.fillStyle = `hsla(214, 60%, 80%, ${0.05 + 0.2 * tw * ss[i]})`;
				ctx.fillRect(x, y, 1 + ss[i], 1 + ss[i]);
			}

			// Brilho de fundo atrás da esfera: respira com o volume.
			const glow = ctx.createRadialGradient(cx, cy, R * 0.2, cx, cy, R * (2.4 + level * 1.4));
			glow.addColorStop(0, col(0.2 * cur.energy + level * 0.28, -8));
			glow.addColorStop(1, col(0));
			ctx.fillStyle = glow;
			ctx.fillRect(0, 0, w, h);

			// Ondas que se espalham a cada pico de voz.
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

			// Anéis e marcas (estilo HUD) ao redor.
			ctx.lineWidth = 1;
			for (let r = 0; r < 3; r++) {
				const rad = R * (1.3 + r * 0.32) * (1 + level * 0.03 * (r + 1));
				const pulse = 0.5 + 0.5 * Math.sin(time * (0.9 - r * 0.15) + r * 1.7);
				ctx.strokeStyle = col((0.13 - r * 0.03) * (0.6 + pulse * 0.6) * cur.energy);
				ctx.beginPath();
				ctx.arc(cx, cy, rad, 0, Math.PI * 2);
				ctx.stroke();
			}
			// Marcas de relógio no anel externo.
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

			// Espectro da voz em volta da esfera: 64 barras (32 faixas espelhadas), dançam com o som.
			const barR = R * 1.22;
			const barMax = R * 0.55;
			ctx.lineCap = 'round';
			ctx.lineWidth = Math.max(1.5, R * 0.022);
			const total = VOICE_BINS * 2;
			for (let i = 0; i < total; i++) {
				const idx = i < VOICE_BINS ? i : total - 1 - i; // espelhado: graves embaixo, agudos em cima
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

			// Arco que gira (mais rápido ao "pensar").
			ctx.lineWidth = 2;
			ctx.strokeStyle = col(0.3 + cur.swirl * 0.35, 8);
			ctx.beginPath();
			const arcStart = time * (1 + cur.swirl * 2.6);
			ctx.arc(cx, cy, R * 1.56, arcStart, arcStart + 0.9 + cur.swirl * 0.8);
			ctx.stroke();

			// Esfera de partículas.
			const cosA = Math.cos(angle);
			const sinA = Math.sin(angle);
			const tilt = 0.28;
			const cosT = Math.cos(tilt);
			const sinT = Math.sin(tilt);
			const focal = 3.2;
			const amp = cur.wave + level * 0.13; // ondulação da superfície
			const bandSpeed = 4 + level * 7;
			for (let i = 0; i < N; i++) {
				const x0 = px[i];
				const y0 = py[i];
				const z0 = pz[i];
				const n =
					Math.sin(x0 * 3.1 + time * 1.3) * Math.sin(y0 * 2.7 - time * 0.9) +
					Math.sin(z0 * 3.7 + time * 1.7 + pr[i] * 0.4) * 0.6;
				// Faixas que descem pela esfera, como uma onda sonora, mais fortes com a voz.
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
				const front = (zt + 1) / 2; // 0 atrás … 1 na frente
				// Agudos fazem as partículas cintilarem.
				const spark = 1 + high * 1.8 * (pr[i] > 0.82 ? Math.abs(Math.sin(time * 18 + pr[i] * 60)) : 0);
				const a = (0.2 + 0.8 * front) * cur.energy * (0.85 + 0.7 * level) * spark;
				const size = (0.9 + 1.6 * front + pr[i] * 0.6) * depth * (1 + (spark - 1) * 0.4);
				ctx.fillStyle = col(a, front * 10);
				ctx.fillRect(sxp - size / 2, syp - size / 2, size, size);
			}

			// Núcleo luminoso: acende com o volume.
			const core = ctx.createRadialGradient(cx, cy, 0, cx, cy, R * 0.6);
			core.addColorStop(0, col(0.18 * cur.energy + level * 0.4, 14));
			core.addColorStop(1, col(0));
			ctx.fillStyle = core;
			ctx.beginPath();
			ctx.arc(cx, cy, R * 0.6, 0, Math.PI * 2);
			ctx.fill();
		};
		raf = requestAnimationFrame(frame);

		return () => {
			stopped = true;
			cancelAnimationFrame(raf);
			ro.disconnect();
		};
	});
</script>

<canvas bind:this={canvas} class="jarvis-orb" aria-hidden="true"></canvas>

<style>
	.jarvis-orb {
		position: absolute;
		inset: 0;
		width: 100%;
		height: 100%;
		pointer-events: none;
	}
</style>

<script lang="ts">
	import { onMount } from 'svelte';
	import { jarvisVoice } from '$lib/stores/jarvisVoice';

	// Esfera de partículas da Minerva, desenhada em canvas 2D (sem dependências).
	// Inspirada no HUD "Emma": a forma muda conforme o estado e reage ao nível da voz.

	let canvas: HTMLCanvasElement;

	type Look = {
		hue: number; // matiz base (azul → ciano → violeta)
		sat: number;
		light: number;
		spin: number; // velocidade de rotação
		wave: number; // quanto a superfície ondula
		swirl: number; // torção durante o "pensando"
		radius: number; // escala base
		energy: number; // brilho geral
	};

	const LOOKS: Record<string, Look> = {
		listening: { hue: 214, sat: 90, light: 66, spin: 0.16, wave: 0.045, swirl: 0, radius: 1, energy: 0.8 },
		thinking: { hue: 252, sat: 88, light: 70, spin: 0.55, wave: 0.03, swirl: 1, radius: 0.9, energy: 1 },
		speaking: { hue: 192, sat: 92, light: 68, spin: 0.26, wave: 0.1, swirl: 0, radius: 1.04, energy: 1.1 },
		muted: { hue: 218, sat: 18, light: 55, spin: 0.05, wave: 0.01, swirl: 0, radius: 0.96, energy: 0.35 }
	};

	const N = 6000;
	const STARS = 120;

	onMount(() => {
		const ctx = canvas.getContext('2d');
		if (!ctx) return;

		// Pontos distribuídos na esfera (espiral de Fibonacci) + sorteios fixos por ponto.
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
		let level = 0;
		let angle = 0;
		let last = performance.now();
		let raf = 0;
		let stopped = false;

		const lerp = (a: number, b: number, k: number) => a + (b - a) * k;

		const frame = (now: number) => {
			if (stopped) return;
			raf = requestAnimationFrame(frame);
			const dt = Math.min(0.05, (now - last) / 1000);
			last = now;
			const time = now / 1000;

			const { state, level: rawLevel } = $jarvisVoice;
			const target = LOOKS[state] ?? LOOKS.listening;
			const k = 1 - Math.exp(-dt * 3.2);
			for (const key of Object.keys(target) as (keyof Look)[]) cur[key] = lerp(cur[key], target[key], k);

			// Nível de voz: o do microfone ao ouvir; sintetizado enquanto a Minerva fala.
			let want = rawLevel;
			if (state === 'speaking') {
				want = 0.45 + 0.3 * Math.sin(time * 7.3) * Math.sin(time * 3.1 + 1) + 0.15 * Math.sin(time * 13);
			} else if (state === 'thinking') {
				want = 0.2 + 0.1 * Math.sin(time * 4);
			} else if (state === 'muted') {
				want = 0;
			}
			level = lerp(level, Math.max(0, Math.min(1, want)), 1 - Math.exp(-dt * 12));

			angle += dt * cur.spin * (reduced ? 0.3 : 1) * (1 + level * 0.8);

			ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
			ctx.clearRect(0, 0, w, h);
			ctx.globalCompositeOperation = 'lighter';

			const cx = w / 2;
			const cy = h * 0.44;
			const R = Math.min(w, h * 1.1) * 0.2 * cur.radius * (1 + level * 0.1);
			const hue = cur.hue;
			const col = (a: number, dl = 0) =>
				`hsla(${hue}, ${cur.sat}%, ${Math.min(95, cur.light + dl)}%, ${Math.max(0, Math.min(1, a))})`;

			// Estrelas ao fundo, devagar.
			for (let i = 0; i < STARS; i++) {
				const x = ((sx[i] + time * 0.002 * (0.4 + ss[i])) % 1) * w;
				const y = sy[i] * h;
				const tw = 0.35 + 0.65 * Math.abs(Math.sin(time * (0.4 + ss[i]) + i));
				ctx.fillStyle = `hsla(214, 60%, 80%, ${0.05 + 0.2 * tw * ss[i]})`;
				ctx.fillRect(x, y, 1 + ss[i], 1 + ss[i]);
			}

			// Brilho de fundo atrás da esfera.
			const glow = ctx.createRadialGradient(cx, cy, R * 0.2, cx, cy, R * (2.4 + level));
			glow.addColorStop(0, col(0.22 * cur.energy + level * 0.15, -8));
			glow.addColorStop(1, col(0));
			ctx.fillStyle = glow;
			ctx.fillRect(0, 0, w, h);

			// Anéis e marcas (estilo HUD) girando ao redor.
			ctx.lineWidth = 1;
			for (let r = 0; r < 3; r++) {
				const rad = R * (1.3 + r * 0.32) * (1 + level * 0.04 * (r + 1));
				const pulse = 0.5 + 0.5 * Math.sin(time * (0.9 - r * 0.15) + r * 1.7);
				ctx.strokeStyle = col((0.14 - r * 0.035) * (0.6 + pulse * 0.6) * cur.energy);
				ctx.beginPath();
				ctx.ellipse(cx, cy, rad, rad * 0.98, 0, 0, Math.PI * 2);
				ctx.stroke();
			}
			// Marcas de relógio no anel externo.
			const tickR = R * 1.62;
			ctx.strokeStyle = col(0.22 * cur.energy);
			const ticks = 72;
			ctx.beginPath();
			for (let i = 0; i < ticks; i++) {
				const a = (i / ticks) * Math.PI * 2 + angle * 0.35;
				const len = i % 6 === 0 ? 9 : 4;
				ctx.moveTo(cx + Math.cos(a) * tickR, cy + Math.sin(a) * tickR);
				ctx.lineTo(cx + Math.cos(a) * (tickR + len), cy + Math.sin(a) * (tickR + len));
			}
			ctx.stroke();
			// Anel de voz: abre e acende com a energia da fala.
			ctx.strokeStyle = col(0.2 + level * 0.6, 6);
			ctx.lineWidth = 1.5 + level * 2;
			ctx.beginPath();
			ctx.ellipse(cx, cy, R * (1.16 + level * 0.14), R * (1.16 + level * 0.14) * 0.97, 0, 0, Math.PI * 2);
			ctx.stroke();
			// Arco que gira (mais rápido ao "pensar").
			ctx.lineWidth = 2;
			ctx.strokeStyle = col(0.35 + cur.swirl * 0.35, 8);
			ctx.beginPath();
			const arcStart = time * (1 + cur.swirl * 2.6);
			ctx.arc(cx, cy, R * 1.46, arcStart, arcStart + 0.9 + cur.swirl * 0.8);
			ctx.stroke();

			// Esfera de partículas.
			const cosA = Math.cos(angle);
			const sinA = Math.sin(angle);
			const tilt = 0.28;
			const cosT = Math.cos(tilt);
			const sinT = Math.sin(tilt);
			const focal = 3.2;
			for (let i = 0; i < N; i++) {
				const x0 = px[i];
				const y0 = py[i];
				const z0 = pz[i];
				// Ondulação da superfície, mais forte com a voz.
				const n =
					Math.sin(x0 * 3.1 + time * 1.3) * Math.sin(y0 * 2.7 - time * 0.9) +
					Math.sin(z0 * 3.7 + time * 1.7 + pr[i] * 0.4) * 0.6;
				const swirl = cur.swirl * Math.sin(y0 * 5 + time * 3) * 0.12;
				const rad = 1 + n * (cur.wave + level * 0.1) + (pr[i] - 0.5) * 0.02 + swirl;
				let x = x0 * rad;
				let y = y0 * rad;
				let z = z0 * rad;
				// Gira em Y e inclina em X.
				const xr = x * cosA + z * sinA;
				const zr = -x * sinA + z * cosA;
				const yr = y * cosT - zr * sinT;
				const zt = y * sinT + zr * cosT;
				const depth = focal / (focal + zt);
				const sxp = cx + xr * R * depth;
				const syp = cy + yr * R * depth;
				const front = (zt + 1) / 2; // 0 atrás … 1 na frente
				const a = (0.2 + 0.8 * front) * cur.energy * (0.85 + 0.6 * level);
				const size = (0.9 + 1.6 * front + pr[i] * 0.6) * depth;
				ctx.fillStyle = col(a, front * 10);
				ctx.fillRect(sxp - size / 2, syp - size / 2, size, size);
			}

			// Núcleo luminoso.
			const core = ctx.createRadialGradient(cx, cy, 0, cx, cy, R * 0.55);
			core.addColorStop(0, col(0.2 * cur.energy + level * 0.25, 14));
			core.addColorStop(1, col(0));
			ctx.fillStyle = core;
			ctx.beginPath();
			ctx.arc(cx, cy, R * 0.55, 0, Math.PI * 2);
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

/* Design sonoro procedural cristalino e discreto para a Minerva (Web Audio API puro). */

export class MinervaSound {
  constructor(enabled = true) {
    this.enabled = !!enabled;
    this.ctx = null;
  }

  setEnabled(enabled) {
    this.enabled = !!enabled;
  }

  _ensureCtx() {
    if (!this.enabled) return null;
    try {
      if (!this.ctx) {
        const AC = window.AudioContext || window.webkitAudioContext;
        if (!AC) return null;
        this.ctx = new AC();
      }
      if (this.ctx.state === 'suspended') {
        this.ctx.resume().catch(() => {});
      }
      return this.ctx;
    } catch {
      return null;
    }
  }

  _tone(freqStart, freqEnd, durationS, gainPeak = 0.09, type = 'sine', delayS = 0) {
    const ctx = this._ensureCtx();
    if (!ctx) return;
    try {
      const now = ctx.currentTime + delayS;
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = type;
      osc.frequency.setValueAtTime(freqStart, now);
      if (freqEnd !== freqStart) {
        osc.frequency.exponentialRampToValueAtTime(freqEnd, now + durationS);
      }
      gain.gain.setValueAtTime(0.0001, now);
      gain.gain.linearRampToValueAtTime(gainPeak, now + Math.min(0.014, durationS * 0.25));
      gain.gain.exponentialRampToValueAtTime(0.0001, now + durationS);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + durationS + 0.02);
    } catch {}
  }

  /** Quinta cristalina ascendente suave ao acordar / ouvir. */
  playWake() {
    this._tone(528, 528, 0.14, 0.065, 'sine', 0);
    this._tone(792, 792, 0.18, 0.055, 'sine', 0.048);
  }

  /** Resolução descendente gentil ao encerrar / voltar à espera. */
  playSleep() {
    this._tone(594, 528, 0.11, 0.05, 'sine', 0);
    this._tone(396, 396, 0.15, 0.04, 'sine', 0.045);
  }

  /** Pulso preciso de telemetria quando a Minerva executa uma ferramenta. */
  playTool() {
    this._tone(1056, 1056, 0.055, 0.036, 'triangle', 0);
  }

  /** Clique vítreo sutil ao tocar no núcleo. */
  playTap() {
    this._tone(880, 740, 0.026, 0.028, 'sine', 0);
  }
}

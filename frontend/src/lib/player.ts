'use client';
// One master clock for N camera videos. The clock is wall-time based (performance.now) and each <video>
// is slaved to it: target = clock - start_offset_s. Small drift is corrected by nudging playbackRate,
// large drift by seeking, so cameras stay within ~80 ms of each other. If any in-range camera is
// buffering, the clock (and the other cameras) wait.
import { useEffect, useRef, useState, useSyncExternalStore } from 'react';

interface Slave {
  el: HTMLVideoElement;
  offset: number;
  dur: number | null;
  pending: boolean;
}

export const RATES = [0.25, 0.5, 1, 1.5, 2, 4];
const SOFT_DRIFT = 0.03; // s: start nudging playbackRate
const HARD_DRIFT = 0.25; // s: seek
const FRAME_EPS = 0.001; // land safely inside the intended frame

export class PlayerController {
  duration: number;
  fps: number;
  time = 0;
  playing = false;
  rate = 1;
  buffering = false;
  /** Largest |video time - clock| over in-range cameras at the last sync, in seconds. */
  maxDrift = 0;

  private slaves = new Map<string, Slave>();
  private stateListeners = new Set<() => void>();
  private tickListeners = new Set<(t: number) => void>();
  private raf = 0;
  private last = 0;
  private version = 0;

  constructor(duration: number, fps: number) {
    this.duration = Math.max(0, duration || 0);
    this.fps = fps > 0 ? fps : 30;
  }

  // ---- wiring
  register(id: string, el: HTMLVideoElement, offset: number, dur: number | null) {
    const s: Slave = { el, offset: offset || 0, dur, pending: false };
    this.slaves.set(id, s);
    el.muted = true;
    el.addEventListener('seeked', this.onSeeked);
    el.addEventListener('loadeddata', this.onSeeked);
    this.sync(true);
  }
  unregister(id: string) {
    const s = this.slaves.get(id);
    if (s) {
      s.el.removeEventListener('seeked', this.onSeeked);
      s.el.removeEventListener('loadeddata', this.onSeeked);
      this.slaves.delete(id);
    }
  }
  private onSeeked = () => {
    if (!this.playing) this.sync(false);
  };

  subscribe = (fn: () => void) => {
    this.stateListeners.add(fn);
    return () => {
      this.stateListeners.delete(fn);
    };
  };
  getVersion = () => this.version;
  onTick(fn: (t: number) => void) {
    this.tickListeners.add(fn);
    return () => {
      this.tickListeners.delete(fn);
    };
  }
  private emitState() {
    this.version++;
    this.stateListeners.forEach((f) => f());
  }
  private emitTick() {
    this.tickListeners.forEach((f) => f(this.time));
  }

  // ---- transport
  play() {
    if (this.playing || this.duration <= 0) return;
    if (this.time >= this.duration - 1e-3) this.time = 0;
    this.playing = true;
    this.last = performance.now();
    this.sync(true);
    this.raf = requestAnimationFrame(this.loop);
    this.emitState();
    this.emitTick();
  }
  pause() {
    if (!this.playing) return;
    this.playing = false;
    this.buffering = false;
    cancelAnimationFrame(this.raf);
    // settle on a frame boundary so frame stepping and I/O marks are exact
    this.time = this.snap(this.time);
    this.sync(true);
    this.emitState();
    this.emitTick();
  }
  toggle() {
    if (this.playing) this.pause();
    else this.play();
  }
  seek(t: number) {
    this.time = Math.min(this.duration, Math.max(0, t));
    this.last = performance.now();
    this.sync(true);
    this.emitTick();
  }
  /** Step by whole frames (pauses first). */
  step(frames: number) {
    if (this.playing) this.pause();
    const f = Math.round(this.time * this.fps) + frames;
    this.seek(f / this.fps);
  }
  nudge(seconds: number) {
    this.seek(this.snap(this.time + seconds));
  }
  setRate(r: number) {
    this.rate = r;
    this.emitState();
    this.sync(false);
  }
  faster() {
    const i = RATES.findIndex((r) => r >= this.rate - 1e-9);
    this.setRate(RATES[Math.min(RATES.length - 1, i + 1)]);
  }
  slower() {
    const i = RATES.findIndex((r) => r >= this.rate - 1e-9);
    this.setRate(RATES[Math.max(0, i - 1)]);
  }
  snap(t: number) {
    return Math.min(this.duration, Math.max(0, Math.round(t * this.fps) / this.fps));
  }
  get frame() {
    return Math.round(this.time * this.fps);
  }

  private loop = (now: number) => {
    if (!this.playing) return;
    const dt = Math.min(0.25, (now - this.last) / 1000);
    this.last = now;
    let stalled = false;
    this.slaves.forEach((s) => {
      const target = this.time - s.offset;
      const inRange = target >= 0 && (s.dur == null || target < s.dur - 0.05);
      if (inRange && s.el.readyState < 3 && !s.el.error) stalled = true;
    });
    if (stalled !== this.buffering) {
      this.buffering = stalled;
      this.emitState();
    }
    if (!stalled) this.time += dt * this.rate;
    if (this.time >= this.duration) {
      this.time = this.duration;
      this.playing = false;
      this.buffering = false;
      this.sync(true);
      this.emitState();
      this.emitTick();
      return;
    }
    this.sync(false);
    this.emitTick();
    this.raf = requestAnimationFrame(this.loop);
  };

  private sync(hard: boolean) {
    let worst = 0;
    this.slaves.forEach((s) => {
      const el = s.el;
      if (el.readyState < 1) return; // metadata not loaded yet; `loadeddata` re-syncs
      const max = s.dur != null ? Math.max(0, s.dur - FRAME_EPS) : isFinite(el.duration) ? el.duration : Infinity;
      const raw = this.time - s.offset;
      const target = Math.min(max, Math.max(0, raw)) ;
      const inRange = raw >= 0 && raw <= max;
      if (this.playing && inRange && !this.buffering) {
        const drift = el.currentTime - target;
        if (el.paused) {
          if (Math.abs(drift) > SOFT_DRIFT) el.currentTime = target;
          el.playbackRate = this.rate;
          void el.play().catch(() => undefined);
        } else if (hard || Math.abs(drift) > HARD_DRIFT) {
          el.currentTime = target;
          el.playbackRate = this.rate;
        } else if (Math.abs(drift) > SOFT_DRIFT) {
          el.playbackRate = Math.min(16, Math.max(0.0625, this.rate * (drift > 0 ? 0.9 : 1.1)));
        } else if (el.playbackRate !== this.rate) {
          el.playbackRate = this.rate;
        }
        worst = Math.max(worst, Math.abs(el.currentTime - target));
      } else {
        if (!el.paused) el.pause();
        const want = Math.min(max, target + (target > 0 ? FRAME_EPS : 0));
        if (el.seeking && !hard) {
          s.pending = true; // re-synced from the `seeked` event
        } else if (Math.abs(el.currentTime - want) > 0.004) {
          el.currentTime = want;
        }
        if (inRange) worst = Math.max(worst, Math.abs(el.currentTime - want));
      }
    });
    this.maxDrift = worst;
  }

  destroy() {
    cancelAnimationFrame(this.raf);
    this.playing = false;
    this.slaves.forEach((s) => {
      s.el.removeEventListener('seeked', this.onSeeked);
      s.el.removeEventListener('loadeddata', this.onSeeked);
      if (!s.el.paused) s.el.pause();
    });
    this.slaves.clear();
    this.stateListeners.clear();
    this.tickListeners.clear();
  }
}

/** One controller per episode view. */
export function usePlayerController(duration: number | null | undefined, fps: number | null | undefined): PlayerController {
  const ref = useRef<PlayerController | null>(null);
  if (!ref.current) ref.current = new PlayerController(duration || 0, fps || 30);
  const c = ref.current;
  c.duration = Math.max(0, duration || 0);
  c.fps = fps && fps > 0 ? fps : 30;
  useEffect(() => {
    const cur = ref.current;
    return () => cur?.pause();
  }, []);
  return c;
}

/** playing / rate / buffering — re-renders only when those change. */
export function usePlayerState(ctrl: PlayerController) {
  useSyncExternalStore(ctrl.subscribe, ctrl.getVersion, ctrl.getVersion);
  return { playing: ctrl.playing, rate: ctrl.rate, buffering: ctrl.buffering };
}

/** Current time as React state, quantised to `hz` updates per second of media time. */
export function usePlayerTime(ctrl: PlayerController, hz = 30): number {
  const [t, setT] = useState(ctrl.time);
  useEffect(() => {
    let lastQ = Math.round(ctrl.time * hz);
    setT(ctrl.time);
    return ctrl.onTick((time) => {
      const q = Math.round(time * hz);
      if (q !== lastQ || !ctrl.playing) {
        lastQ = q;
        setT(time);
      }
    });
  }, [ctrl, hz]);
  return t;
}

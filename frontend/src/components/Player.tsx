'use client';
import { ReactNode, useEffect, useRef, useState } from 'react';
import type { Stream } from '@/lib/types';
import { PlayerController, RATES, usePlayerState, usePlayerTime } from '@/lib/player';
import { fmtTime } from '@/lib/format';

/** One camera: an HLS <video> slaved to the controller, plus an optional overlay (bounding boxes). */
function VideoTile({ ctrl, stream, overlay, active, onPick }: {
  ctrl: PlayerController; stream: Stream; overlay?: ReactNode; active?: boolean; onPick?: () => void;
}) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const [error, setError] = useState<string | null>(null);
  const [ready, setReady] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const url = stream.hls_url;

  useEffect(() => {
    const el = videoRef.current;
    if (!el || !url) return;
    let cancelled = false;
    let hls: import('hls.js').default | null = null;
    setError(null);
    setReady(false);
    const onLoaded = () => setReady(true);
    el.addEventListener('loadeddata', onLoaded);
    (async () => {
      const safari = /^((?!chrome|chromium|android|crios|fxios|edg).)*safari/i.test(navigator.userAgent);
      if (el.canPlayType('application/vnd.apple.mpegurl') && (safari || !('MediaSource' in window || 'ManagedMediaSource' in window))) {
        el.src = url; // Safari / iOS: native HLS; same-origin cookies are sent automatically
        return;
      }
      const { default: Hls } = await import('hls.js');
      if (cancelled) return;
      if (!Hls.isSupported()) {
        if (el.canPlayType('application/vnd.apple.mpegurl')) el.src = url;
        else setError('This browser cannot play HLS video.');
        return;
      }
      hls = new Hls({ maxBufferLength: 30, backBufferLength: 30, enableWorker: true });
      let recovered = 0;
      hls.on(Hls.Events.ERROR, (_e, data) => {
        if (!data.fatal || !hls) return;
        if (data.type === Hls.ErrorTypes.MEDIA_ERROR && recovered < 2) {
          recovered++;
          hls.recoverMediaError();
        } else if (data.type === Hls.ErrorTypes.NETWORK_ERROR && recovered < 2) {
          recovered++;
          hls.startLoad();
        } else {
          const code = data.response?.code;
          setError(code === 401 ? 'Signed out — sign in again to load video.' : code === 404 ? 'Video not found or not shared with you.' : `Video failed to load (${data.details}).`);
          hls.destroy();
          hls = null;
        }
      });
      hls.loadSource(url);
      hls.attachMedia(el);
    })();
    ctrl.register(stream.id, el, stream.start_offset_s || 0, stream.duration_s);
    return () => {
      cancelled = true;
      el.removeEventListener('loadeddata', onLoaded);
      ctrl.unregister(stream.id);
      if (hls) hls.destroy();
      el.removeAttribute('src');
      el.load();
    };
  }, [ctrl, url, stream.id, stream.start_offset_s, stream.duration_s, attempt]);

  const ar = stream.width && stream.height ? `${stream.width} / ${stream.height}` : '4 / 3';
  return (
    <figure className={`vtile${active ? ' active' : ''}`}>
      <figcaption>
        <button type="button" className="vtile-name" onClick={onPick} disabled={!onPick} title={onPick ? 'Use this camera for boxes and evidence' : undefined}>
          {stream.camera}
        </button>
        <span className="muted mono">
          {stream.width}×{stream.height} · {stream.fps ? `${Math.round(stream.fps * 100) / 100} fps` : 'fps ?'}
          {stream.start_offset_s ? ` · offset ${stream.start_offset_s > 0 ? '+' : ''}${stream.start_offset_s}s` : ''}
        </span>
      </figcaption>
      <div className="vframe-wrap">
      <div className="vframe" style={{ aspectRatio: ar, ['--ar' as string]: String((stream.width || 4) / (stream.height || 3)) }}>
        {url ? (
          <>
            <video ref={videoRef} playsInline muted preload="auto" poster={stream.poster_url || undefined} aria-label={`Camera ${stream.camera}`} data-camera={stream.camera} />
            {overlay}
            {!ready && !error && <div className="vstatus"><span className="spinner" aria-hidden /> loading</div>}
            {error && (
              <div className="vstatus err" role="alert">
                {error}
                <button className="btn small" onClick={() => setAttempt((a) => a + 1)}>Retry</button>
              </div>
            )}
          </>
        ) : (
          <div className="vstatus err">
            {stream.transcode_status === 'failed' ? `Transcode failed: ${stream.transcode_error || 'unknown error'}` : `Video is not ready (${stream.transcode_status}).`}
          </div>
        )}
      </div>
      </div>
    </figure>
  );
}

export function VideoGrid({ ctrl, streams, renderOverlay, activeCamera, onPickCamera }: {
  ctrl: PlayerController; streams: Stream[]; renderOverlay?: (s: Stream) => ReactNode; activeCamera?: string | null; onPickCamera?: (camera: string) => void;
}) {
  if (!streams.length) return <div className="state-box empty"><strong>No camera streams</strong><p>This episode has no video.</p></div>;
  return (
    <div className={`vgrid n${Math.min(streams.length, 4)}`}>
      {streams.map((s) => (
        <VideoTile key={s.id} ctrl={ctrl} stream={s} overlay={renderOverlay?.(s)} active={activeCamera === s.camera} onPick={onPickCamera ? () => onPickCamera(s.camera) : undefined} />
      ))}
    </div>
  );
}

export function Transport({ ctrl }: { ctrl: PlayerController }) {
  const { playing, rate, buffering } = usePlayerState(ctrl);
  const t = usePlayerTime(ctrl, 30);
  const [drift, setDrift] = useState(0);
  useEffect(() => {
    const i = setInterval(() => setDrift(ctrl.maxDrift), 500);
    return () => clearInterval(i);
  }, [ctrl]);
  return (
    <div className="transport" role="group" aria-label="Playback controls">
      <button className="btn icon" onClick={() => ctrl.step(-1)} title="Previous frame (←)" aria-label="Previous frame">◂</button>
      <button className="btn primary icon play" onClick={() => ctrl.toggle()} title="Play / pause (Space)" aria-label={playing ? 'Pause' : 'Play'} data-testid="play">
        {playing ? '❚❚' : '▶'}
      </button>
      <button className="btn icon" onClick={() => ctrl.step(1)} title="Next frame (→)" aria-label="Next frame">▸</button>
      <span className="timecode mono" data-testid="timecode">
        {fmtTime(t)} <span className="muted">/ {fmtTime(ctrl.duration)}</span>
      </span>
      <span className="mono muted frame-no" title="Frame number">f{Math.round(t * ctrl.fps)}</span>
      <input
        className="scrub"
        type="range"
        min={0}
        max={ctrl.duration || 0}
        step={1 / ctrl.fps}
        value={t}
        onChange={(e) => ctrl.seek(Number(e.target.value))}
        aria-label="Seek"
      />
      <label className="rate">
        <span className="sr-only">Playback speed</span>
        <select value={rate} onChange={(e) => ctrl.setRate(Number(e.target.value))} title="Playback speed (J / L)">
          {RATES.map((r) => <option key={r} value={r}>{r}×</option>)}
        </select>
      </label>
      <span className={`sync mono ${buffering ? 'warn' : drift > 0.08 ? 'warn' : ''}`} title="Largest camera drift from the master clock">
        {buffering ? 'buffering…' : `sync ±${Math.round(drift * 1000)} ms`}
      </span>
    </div>
  );
}

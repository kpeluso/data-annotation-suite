'use client';
import { DragEvent, useRef, useState } from 'react';
import { ApiError, post, toApiError } from '@/lib/api';
import type { EpisodeRow } from '@/lib/types';
import { UploadSpec, UploadTicket, beginUpload, forgetTicket, isVideoFile, recallTicket, rememberTicket, sendUpload } from '@/lib/upload';
import { fmtBytes } from '@/lib/format';
import { ErrorNote, Field, Modal } from './ui';

interface Row {
  key: string;
  file: File;
  kind: 'video' | 'telemetry';
  camera: string;
  offset: string;
  status: 'queued' | 'uploading' | 'done' | 'error';
  loaded: number;
  error?: string;
  ticket?: UploadTicket;
  resumed?: boolean;
}
const cameraFromName = (name: string) => (name.replace(/\.[^.]+$/, '').replace(/[^A-Za-z0-9._-]+/g, '_').replace(/^_+|_+$/g, '') || 'camera').slice(0, 60);

/**
 * Create an episode (or add media to one that is still `ingested` / `ingest_failed`), upload camera videos and an
 * optional telemetry file straight to object storage, then start ingestion.
 */
export default function EpisodeUpload({ batchId, existing, onClose, onDone }: { batchId: string; existing?: EpisodeRow | null; onClose: () => void; onDone: () => void }) {
  const [name, setName] = useState(existing?.name || '');
  const [instruction, setInstruction] = useState(existing?.task_instruction || '');
  const [rows, setRows] = useState<Row[]>([]);
  const [over, setOver] = useState(false);
  const [phase, setPhase] = useState<'edit' | 'working' | 'failed' | 'started'>('edit');
  const [error, setError] = useState<ApiError | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const episodeId = useRef<string | null>(existing?.id || null);
  const abort = useRef<AbortController | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const rowsRef = useRef<Row[]>(rows);
  rowsRef.current = rows;

  const patchRow = (key: string, patch: Partial<Row>) => setRows((l) => l.map((r) => (r.key === key ? { ...r, ...patch } : r)));

  function addFiles(files: FileList | File[]) {
    const next: Row[] = [];
    const used = new Set(rowsRef.current.filter((r) => r.kind === 'video').map((r) => r.camera));
    for (const f of Array.from(files)) {
      const video = isVideoFile(f.name);
      let camera = '';
      if (video) {
        camera = cameraFromName(f.name);
        let i = 2;
        while (used.has(camera)) camera = `${cameraFromName(f.name)}_${i++}`;
        used.add(camera);
      }
      next.push({ key: `${f.name}-${f.size}-${f.lastModified}-${Math.random().toString(36).slice(2, 6)}`, file: f, kind: video ? 'video' : 'telemetry', camera, offset: '0', status: 'queued', loaded: 0 });
    }
    setRows((l) => [...l, ...next]);
  }
  function onDrop(e: DragEvent) {
    e.preventDefault();
    setOver(false);
    if (phase === 'working') return;
    if (e.dataTransfer.files?.length) addFiles(e.dataTransfer.files);
  }

  const videos = rows.filter((r) => r.kind === 'video');
  const telem = rows.filter((r) => r.kind === 'telemetry');
  const cams = videos.map((r) => r.camera.trim());
  const problems: string[] = [];
  if (!existing && !name.trim()) problems.push('Give the episode a name.');
  if (!existing && videos.length === 0) problems.push('Add at least one camera video.');
  if (existing && rows.length === 0) problems.push('Add at least one file, or use “Retry ingestion” on the episode instead.');
  if (cams.some((c) => !/^[A-Za-z0-9._-]+$/.test(c))) problems.push('Camera names may only contain letters, digits, dot, dash and underscore.');
  if (new Set(cams).size !== cams.length) problems.push('Each video needs a distinct camera name.');
  if (telem.length > 1) problems.push('Only one telemetry file per episode.');
  if (videos.some((r) => !isFinite(Number(r.offset)))) problems.push('Start offsets must be numbers (seconds).');

  async function run() {
    setPhase('working');
    setError(null);
    abort.current = new AbortController();
    try {
      if (!episodeId.current) {
        const ep = await post<EpisodeRow>(`/api/batches/${batchId}/episodes`, { name: name.trim(), task_instruction: instruction, meta: {} });
        episodeId.current = ep.id;
      }
      const eid = episodeId.current;
      for (const r of rowsRef.current) {
        if (r.status === 'done') continue;
        const spec: UploadSpec = { file: r.file, kind: r.kind, camera: r.kind === 'video' ? r.camera.trim() : null, start_offset_s: Number(r.offset) || 0 };
        patchRow(r.key, { status: 'uploading', error: undefined });
        try {
          let ticket = r.ticket || recallTicket(eid, spec) || undefined;
          const resumed = !!ticket;
          if (!ticket) {
            ticket = await beginUpload(eid, spec);
            rememberTicket(eid, spec, ticket);
          }
          patchRow(r.key, { ticket, resumed });
          await sendUpload(ticket, r.file, (loaded) => patchRow(r.key, { loaded }), abort.current.signal);
          forgetTicket(eid, spec);
          patchRow(r.key, { status: 'done', loaded: r.file.size });
        } catch (e) {
          if ((e as Error).name === 'AbortError') {
            patchRow(r.key, { status: 'queued' });
            throw new ApiError(0, 'cancelled', 'Upload paused. Press “Resume” to continue; finished parts are kept.');
          }
          const err = toApiError(e);
          patchRow(r.key, { status: 'error', error: err.message });
          throw new ApiError(err.status, err.code, `“${r.file.name}”: ${err.message}`, err.details);
        }
      }
      const r = await post<{ state: string; message: string }>(`/api/episodes/${eid}/ingest`);
      setMessage(r.message);
      setPhase('started'); // shown only after the server accepted the ingest request
      onDone();
    } catch (e) {
      setError(toApiError(e));
      setPhase('failed');
      if (episodeId.current) onDone(); // the episode exists now; refresh the table behind the dialog
    }
  }

  const working = phase === 'working';
  const total = rows.reduce((a, r) => a + r.file.size, 0);
  const loaded = rows.reduce((a, r) => a + (r.status === 'done' ? r.file.size : r.loaded), 0);
  const locked = working || phase === 'started';

  return (
    <Modal
      wide
      title={existing ? `Add media to “${existing.name}”` : 'New episode'}
      onClose={() => {
        if (working) abort.current?.abort();
        onClose();
      }}
      footer={
        phase === 'started' ? (
          <button className="btn primary" onClick={onClose}>Done</button>
        ) : (
          <>
            <button className="btn" onClick={() => (working ? abort.current?.abort() : onClose())}>{working ? 'Pause' : 'Close'}</button>
            <button className="btn primary" onClick={run} disabled={working || problems.length > 0}>
              {working ? `Uploading… ${total ? Math.floor((loaded / total) * 100) : 0}%` : phase === 'failed' ? 'Resume' : existing ? 'Upload and ingest' : 'Create, upload and ingest'}
            </button>
          </>
        )
      }
    >
      {!existing && (
        <>
          <Field label="Episode name" required><input value={name} onChange={(e) => setName(e.target.value)} maxLength={300} disabled={locked || !!episodeId.current} autoFocus /></Field>
          <Field label="Task instruction" hint="Shown to annotators and reviewers, e.g. “Pick up the block and place it in the bowl.”">
            <textarea rows={2} value={instruction} onChange={(e) => setInstruction(e.target.value)} disabled={locked || !!episodeId.current} />
          </Field>
        </>
      )}
      <div
        className={`dropzone${over ? ' over' : ''}`}
        onDragOver={(e) => {
          e.preventDefault();
          setOver(true);
        }}
        onDragLeave={() => setOver(false)}
        onDrop={onDrop}
      >
        <p><strong>Drop camera videos and an optional telemetry file here</strong></p>
        <p className="muted small">One video per camera (.mp4 .mov .mkv .webm .avi .m4v). Any other file is treated as telemetry (e.g. .json). Files go straight to storage; large files are sent in resumable parts.</p>
        <button type="button" className="btn" onClick={() => input.current?.click()} disabled={locked}>Choose files…</button>
        <input ref={input} type="file" multiple hidden onChange={(e) => { if (e.target.files) addFiles(e.target.files); e.target.value = ''; }} />
      </div>
      {rows.length > 0 && (
        <table className="table compact upload-table">
          <thead><tr><th>File</th><th>Type</th><th>Camera</th><th>Offset (s)</th><th style={{ width: 190 }}>Progress</th><th /></tr></thead>
          <tbody>
            {rows.map((r) => {
              const pct = r.status === 'done' ? 100 : r.file.size ? Math.floor((r.loaded / r.file.size) * 100) : 0;
              const fixed = locked || r.status === 'done' || !!r.ticket;
              return (
                <tr key={r.key}>
                  <td><span className="ellipsis" title={r.file.name}>{r.file.name}</span> <span className="muted small">{fmtBytes(r.file.size)}</span></td>
                  <td>
                    <select aria-label="File type" value={r.kind} disabled={fixed} onChange={(e) => patchRow(r.key, { kind: e.target.value as Row['kind'], camera: e.target.value === 'video' ? r.camera || cameraFromName(r.file.name) : '' })}>
                      <option value="video">video</option>
                      <option value="telemetry">telemetry</option>
                    </select>
                  </td>
                  <td>{r.kind === 'video' ? <input aria-label="Camera name" className="narrow" value={r.camera} disabled={fixed} onChange={(e) => patchRow(r.key, { camera: e.target.value })} /> : <span className="muted">–</span>}</td>
                  <td>{r.kind === 'video' ? <input aria-label="Start offset in seconds" className="narrow" type="number" step={0.01} value={r.offset} disabled={fixed} onChange={(e) => patchRow(r.key, { offset: e.target.value })} /> : <span className="muted">–</span>}</td>
                  <td>
                    <div className={`progress ${r.status}`} role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={pct}><span style={{ width: `${pct}%` }} /></div>
                    <span className="small muted">
                      {r.status === 'queued' && (r.loaded > 0 ? `paused at ${pct}%` : 'waiting')}
                      {r.status === 'uploading' && `${pct}%${r.ticket?.mode === 'multipart' ? ` · ${r.ticket.part_count} parts` : ''}${r.resumed ? ' · resumed' : ''}`}
                      {r.status === 'done' && 'uploaded'}
                    </span>
                    {r.status === 'error' && <span className="small err">{r.error}</span>}
                  </td>
                  <td className="right">{!fixed && <button className="btn small ghost" onClick={() => setRows((l) => l.filter((x) => x.key !== r.key))} aria-label={`Remove ${r.file.name}`}>Remove</button>}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
      {phase === 'edit' && problems.length > 0 && rows.length > 0 && <ul className="note note-info">{problems.map((p) => <li key={p}>{p}</li>)}</ul>}
      {phase === 'failed' && (
        <div>
          <ErrorNote error={error} />
          {episodeId.current && !existing && <p className="muted small">The episode was created and finished uploads are kept. Fix the problem and press Resume, or close and use “Add media” on the episode later.</p>}
        </div>
      )}
      {phase === 'started' && <div className="note note-ok" role="status">Uploads complete. {message ? `${message.charAt(0).toUpperCase()}${message.slice(1)}.` : ''} Watch its state in the episode table; ingestion problems are listed there with what to do.</div>}
    </Modal>
  );
}

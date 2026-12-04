# Annotation Suite – frontend

Next.js (App Router) + TypeScript UI for the robotics data annotation & QA platform. Every page is a client
component that talks to the FastAPI backend through same-origin `fetch('/api/…')`; there are no server-side
secrets and no direct database / object-storage access (except presigned upload PUTs issued by the API).

## Run

```bash
export NODE_OPTIONS=--max-old-space-size=1024
npm ci
npm run dev          # http://localhost:3000 (bound to 127.0.0.1)
npm run typecheck    # tsc --noEmit
npm run build        # production build (.next/standalone)
```

`scripts/dev.sh up` (repo root) starts the backend stack and this dev server together.

**Open the app at the origin the backend expects.** The API refuses state-changing requests whose `Origin`
differs from its `APP_BASE_URL` (CSRF defence). In local development that is `http://localhost:3000` — using
`http://127.0.0.1:3000` in the browser makes every POST fail with `bad_origin`.

Sign-in (dev): enter e.g. `owner@demo.test` on `/login`, then open the link shown at
`http://127.0.0.1:8000/api/dev/mailbox?email=owner@demo.test`. The link carries the token in the URL fragment;
`/auth/verify` exchanges it only after you click **Sign in**.

## Environment

| Variable | Default | Purpose |
|---|---|---|
| `API_INTERNAL_URL` | `http://127.0.0.1:8000` | Where the Next server reaches the API. `/api/:path*` is forwarded there. |
| `PORT`, `HOSTNAME` | `3000`, – | Standalone server bind (Docker image uses `0.0.0.0:3000`). |

`/api/:path*` is forwarded twice over, on purpose: `rewrites()` in `next.config.mjs` (evaluated at **build**
time) and `src/proxy.ts` (evaluated per request, so a prebuilt image honours `API_INTERNAL_URL` at start-up).

## Docker

```bash
docker build -t das-frontend .
docker run -p 3000:3000 -e API_INTERNAL_URL=http://api:8000 das-frontend
```

Multi-stage, `output: 'standalone'`, runs as a non-root user.

## Structure

```
src/
  proxy.ts                      runtime /api proxy
  app/
    globals.css                 design tokens + all styles (one file, no UI kit)
    login/, auth/verify/        magic-link sign-in
    (app)/layout.tsx            authenticated shell (AppShell)
    (app)/page.tsx              My work (queues)
    (app)/projects/             project list, project (batches), project admin
    (app)/batches/[id]/         Episodes · QA dashboard · Exports · Sharing · Audit
    (app)/episodes/[id]/        detail + annotate/ review/ adjudicate/ workspaces
    (app)/reports/              customer reports (cards, read-only batch report)
  components/
    AppShell.tsx                top bar, org/project switcher, role-aware nav, session context
    Player.tsx                  VideoGrid (HLS via hls.js / native on Safari) + Transport
    Timeline.tsx                ruler, playhead, zoom, lanes, drag/resize/create, snapping, telemetry sparklines
    AnnotationEditor.tsx        player + timeline + inspector; reused by annotate / blind review / adjudication
    BBoxOverlay.tsx             draw / move / resize normalized boxes on a camera
    EpisodeFields.tsx           form generated from schema.episode_fields
    QADashboard.tsx             quality gate, checks, metrics, decision dialog, reproducibility check
    EpisodeUpload.tsx           create episode, drag-drop multi-camera upload, resumable multipart, ingest
    Workspace.tsx, Diffs.tsx, AuditTable.tsx, ui.tsx
  lib/
    api.ts                      typed fetch wrapper + ApiError ({code, message, details}); 401 → /login
    useApi.ts                   useApi (GET + polling), useAction (mutation state)
    types.ts                    response shapes (mirrors backend/das/api/*.py)
    player.ts                   PlayerController: one master clock, drift correction across cameras
    anno.ts, upload.ts, format.ts
```

### Multi-camera sync

`PlayerController` owns a wall-clock master time. Each `<video>` is slaved to `time − start_offset_s`:
drift above 30 ms is corrected by nudging `playbackRate` (±10 %), above 250 ms by seeking; if any in-range
camera is buffering the clock and the other cameras wait. The transport shows the current worst drift.

### Autosave (annotator)

Edits are debounced 1.5 s → `PUT annotation/draft {payload, base_seq}`. The header shows
*Unsaved changes… / Saving… / Saved hh:mm:ss / Save failed — retry*. On `409 stale_draft` autosave stops and the
user is offered a reload of the server copy. Submit first flushes the draft, then calls `annotation/submit`;
success is only shown after the server confirms.

The reviewer's blind pass and the adjudicator's corrected annotation have no server-side draft endpoint; the
blind pass is kept in `localStorage` until submitted, the corrected annotation only in memory.

## Keyboard shortcuts (workspaces)

| Key | Action |
|---|---|
| `Space` | Play / pause |
| `←` / `→` | Previous / next frame (`Shift` = 1 second) |
| `K` | Pause |
| `L` | Play; press again to speed up (up to 4×) |
| `J` | Slow down (down to 0.25×); when paused, jump back 1 s (HTML video cannot play in reverse) |
| `I` / `O` | Set start / end of the selected segment to the playhead (moves a marker to the playhead) |
| `N` | New item at the playhead on the active lane |
| `1`–`9` | Pick label for the selected item (otherwise: the label used for new items) |
| `Delete` / `Backspace` | Remove the selected item |
| `Esc` | Clear selection / leave a text field |
| `Ctrl/Cmd+Z`, `Shift+Ctrl/Cmd+Z` | Undo / redo |
| `Ctrl/Cmd+S` | Save now |
| `?` | Shortcut help |

Timeline: drag on a lane to create a segment, double-click a marker lane to add an event, drag bars/edges to
move/resize (snaps to the playhead, neighbouring edges and the frame grid; hold `Alt` to disable), click the
ruler to seek, `Ctrl`+wheel to zoom.

## Item types

`segment`, `event`, `caption`, `frame_label` and `bbox` have editors. All other types defined by the backend
(`polygon`, `keypoints`, `mask`, `object_track`, …) are listed read-only and preserved unchanged on save.

## Browser checks

`.screenshots/` (git-ignored) holds screenshots from scripted Playwright passes. Playwright is intentionally
not a dependency of this package.

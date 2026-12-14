# Security and Tailscale

## Access boundary

- The application, its API, object storage and every admin/observability interface are reachable only on the
  host's tailnet address. Compose publishes exactly two ports, both bound to `${TAILSCALE_IP}`.
- No Tailscale Funnel. By default no Cloudflare Tunnel route and no public DNS record that points at a public address;
  the optional public access below (enabled on this deployment since 14 December 2026) changes that.
- Outbound only: Supabase (Postgres/TLS), Resend (HTTPS), optional VLM/Argus/Snowflake, Let's Encrypt + Cloudflare
  API (if `TLS_MODE=cloudflare`).

### Suggested tailnet policy (apply in the Tailscale admin console; not applied by this project)

```jsonc
{
  "tagOwners": { "tag:data": ["autogroup:admin"] },
  "groups":    { "group:data-users": ["alice@example.com"] },
  "acls": [
    // add this rule; do not remove or widen your existing ones
    { "action": "accept", "src": ["group:data-users"], "dst": ["tag:data:443", "tag:data:9443"] }
  ]
}
```

Then on the host: `sudo tailscale up --advertise-tags=tag:data` (re-authentication required). If your tailnet still
uses the default allow-all policy, adding rules replaces it - review the result so other devices keep the access
they need.

### Optional access from outside Tailscale

Off by default. `scripts/public_access.py on` makes the site reachable from the internet without opening any inbound
port: `cloudflared` dials out to Cloudflare, and Caddy gains two listeners on 127.0.0.1 that only it can reach.

- The application hostname is behind Cloudflare Access: a visitor must first prove an address listed in
  `PUBLIC_ACCESS_EMAILS` (one-time code by email), then sign in to the app as usual. `cloudflared` also checks the
  Access token itself and refuses requests without one. The script creates the gate before it changes DNS, confirms
  from outside that anonymous requests are sent to the Access sign-in, and switches DNS back if one reaches the app.
- The media hostname (`<site>-media`) has no Access gate, because video and upload requests are cross-site and cannot
  carry its cookie. Caddy answers 403 to anything that is not a presigned request or a CORS preflight, so the bucket
  cannot be listed or read without a URL the app issued to a signed-in member (valid for a limited time).
- Everyone, including tailnet devices, then reaches the site through Cloudflare, which ends TLS and can see traffic.
  Requests are limited to 100 MB by Cloudflare's free plan; uploads are sent in 16 MB parts, so they fit.
- `scripts/public_access.py off` points DNS back at the Tailscale address.

## Authentication

- Passwordless magic links, implemented in this codebase (Supabase Auth is not used).
- 32-byte random tokens; only the SHA-256 hash is stored; 15-minute expiry; consumed atomically (single use).
- The link carries the token in the URL **fragment**, and the page asks the user to press *Sign in* before the
  token is POSTed - mail scanners that pre-fetch links cannot burn or steal it.
- Identical response whether or not the address is known (no account enumeration); rate limits per address and per
  IP (Redis, in-memory fallback).
- Session: random id stored server-side + signed cookie (`HttpOnly`, `SameSite=Lax`, `Secure` in production),
  12-hour lifetime, revocable (logout or admin action) - checked on every request.
- State-changing requests with a foreign `Origin` are refused (CSRF defence in depth on top of SameSite).
- Invitations: admin-created, single use, expiring, bound to the invited address.

## Authorization

- Roles: organization `owner`/`admin`; per project `admin`, `annotator`, `reviewer`, `adjudicator`, `customer`.
- Enforced in the backend for every route; the UI only hides what the API would refuse anyway.
- Assignment-scoped: annotators and reviewers see only episodes assigned to them; customers see only batches
  explicitly shared with customers, and only accepted results.
- Annotator != reviewer for the same episode (enforced at assignment and again at review time).
- Unknown or inaccessible ids return 404, not 403, to avoid confirming that an object exists.
- Media: HLS playlists/segments are served through the API after the same episode permission check; file names are
  matched against a strict whitelist (no path traversal). The bucket is private; presigned URLs are for uploads
  only, scoped to one object key, and expire after 15 minutes.

### God mode (perspective switching)

A user with the `is_god` flag gets a **View as** switch in the top bar and can use the site as any role: organization
owner, organization admin, project admin, annotator, reviewer, adjudicator or customer, or "Myself" (their real roles).

- The flag is granted only from the server: `scripts/prod.sh cli set-god --email a@x.com b@y.com` (`--off` removes it).
  There is no screen or API that grants it. A new address is created and added to the first organization as a member.
- The chosen perspective is stored on the session and **enforced by the API**: as an annotator, admin endpoints answer
  403; as a customer, unshared batches are hidden. The switch itself depends only on the flag, so it is offered in
  every perspective and a god can always switch back.
- It applies to every project in the organizations the god belongs to, and to no others.
- Gods can be assigned annotation or review work in any project without holding the role.
- **Gods are exempt from separation of duties**: a god may annotate, review and adjudicate the same episode. Everyone
  else is still refused. Each time a god does this an `independence.waived_for_god` audit event is written, so
  self-reviewed episodes can be found. Treat quality figures for such episodes as demo data, not independent review.
- Every action is still recorded under the god's own account; each switch is an audit event
  (`god.perspective_changed`), as are `god.granted` / `god.revoked`.

## Data integrity

- Database triggers make submitted work, reviews, audit and decided gate results immutable (see `data-model.md`).
- Machine-reviewer and importer output is stored as separate, attributed records and never replaces human work.

## Secrets

- Only in environment variables / `.env` on the host (git-ignored). `.env.example` contains placeholders only.
- Never returned by any API (`/integrations` reports "configured / not configured" only) and never logged.
- Integration settings stored in the database reject keys that look like secrets.
- **API keys entered for AI agents** are the one secret kept in the database. They are encrypted (Fernet, key derived
  from `AGENT_KEY_SECRET`, else `SESSION_SECRET`) before they are stored, are never returned by any endpoint (only a
  "...last 4" hint), never written to the audit or agent log, and are scrubbed from provider error messages. A key is
  only ever sent to the provider it was entered for; changing an agent's provider deletes it. Archiving an agent deletes it.
  A database dump alone does not reveal the keys; a dump plus `.env` does.

### AI agents

- An agent is a user row that cannot sign in (reserved `.invalid` address, sign-in refuses agent users) holding one
  project role. It acts only through the same service functions as people, so validation, blind review, the
  "different people" rule, immutability of submitted work and the audit trail apply unchanged.
- Only project admins (and organization owners/admins) can create, change, test or see agents and their logs.
- Running an agent on a non-mock provider sends sampled video frames, the task instruction and annotations to that
  provider. A project can forbid this (*Project settings -> External AI*); it is checked when assigning and again when running.
- "OpenAI-compatible" agents make the server call a URL an admin typed. It must be https and must not resolve to a
  private, loopback, link-local or tailnet (100.64/10) address unless `AGENT_ALLOW_PRIVATE_BASE_URLS=true`.
  The check is done when the agent is saved (not on every call: a DNS record changed afterwards is not caught).
- Model output is untrusted input: it is parsed as JSON, normalised and validated; it is never executed or rendered as HTML.

## Untrusted input

- Uploads: extension + size checks at request time; the worker validates content with ffprobe; a file that is not a
  decodable video fails ingestion with a clear message. FFmpeg runs in the worker with time and thread limits.
- Dataset imports: HDF5/Parquet/JSON/JPEG/MP4 only. **Pickle-based sources (LMDB annotation stores, BridgeData
  `*.pkl`) are not read** - unpickling untrusted files can execute code.
- CVAT XML with DOCTYPE/ENTITY is refused.

## Tested vs. not tested

Automated tests (`backend/tests/test_security.py`) cover: unauthenticated denial, single-use/expired/guessed links,
hashing, non-enumeration, rate limits, session revocation, cross-origin refusal, cross-organization isolation
including media URLs and path traversal, private bucket, role matrix, immutability triggers, secrets not in
responses. **Not tested:** the network boundary itself (needs the real deployment - see deployment step 10).

## Known gaps

- No per-user 2FA beyond control of the mailbox; tailnet membership is the second factor in practice.
- No antivirus scanning of uploads. No field-level encryption (relies on Supabase and disk encryption at rest).
- Rate limiting is per API instance if Redis is down (falls back to in-memory).

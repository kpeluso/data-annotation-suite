# Robotics Data Annotation & QA Platform — Build Specification

## 0. Mission for the development agent

Build the application described below as completely as possible without requiring user input. Make sensible engineering decisions, document assumptions, and keep moving when an external account, credential, DNS change, or provider configuration is unavailable. **A missing credential must not block implementation of the integration, adapter, configuration, tests, or local mock.** Use environment variables and documented setup steps for anything that cannot be provisioned yet.

When the application is implemented:

1. Create a **new private GitHub repository under user `@kpeluso`** called `data-annotation-suite`. Do not reuse or overwrite an existing repository. If GitHub authentication or permissions prevent this, finish the local repository and put that exact blocker in the final task list.
2. Commit the application, infrastructure definitions, tests, and documentation. Push the completed work to that private repository.
3. Target deployment at **`https://data.somuchflare.com`**, accessible **only over the existing Tailscale tailnet**. Do not expose the application or its administration interfaces to the public internet. Do not use Tailscale Funnel.
4. Build everything that can be built without the user. At the end, provide **one consolidated, long, plain-English checklist of the exact actions the user must take** to provision accounts, provide credentials, configure DNS/Tailscale, and complete deployment. Do not interrupt development for each missing item; collect the outstanding actions and ask for them together.

Be resource-conscious throughout development. Inspect available memory, disk, CPU, running services, and existing containers before starting. Avoid exhausting or crashing the machine. Use small synthetic fixtures and bounded test workloads; do not download large datasets or run full-scale video jobs merely to test the system. Set sensible container resource limits and log retention. Clean up only artifacts created by this project. Never delete Docker volumes, databases, files, or services that may contain user data. You may temporarily stop other services on the machine only when necessary to obtain resources; record exactly what was stopped and restart it when finished. Do not leave unrelated services stopped.

**Keep the infrastructure and development budget very tight.** Prefer free tiers, existing accounts, open-source/self-hosted components, and the machine/infrastructure already available. Do not create paid accounts, upgrade plans, provision paid compute/storage, enable billable add-ons, or incur material API/egress charges without explicit user approval. Do not assume a free trial is equivalent to a permanent free tier. Where a paid integration is unavailable, implement its adapter and mock/local mode, document the limitation, and continue. Record any unavoidable costs or free-tier limits in the handoff. Do not let a free-tier quota block local development or core workflows.

Use the Resend account/configuration already present on this machine for transactional email. Inspect existing environment/configuration safely; never print, commit, or expose API keys. Do not create another Resend account or change the existing account's plan.

Do not commit secrets, private keys, access tokens, `.env` files, customer data, or real media. Provide `.env.example` with descriptions and safe placeholders. Do not invent credentials or claim an external service is configured when it is not.

## 1. Product goal

Build a secure, web-based platform for managing robotics demonstration data and human/automated annotation quality assurance. It must support the complete workflow:

1. An annotator completes an episode.
2. An independent reviewer evaluates the submitted annotations without being biased by the annotator's decisions.
3. Disagreements, uncertain cases, and policy-defined defects go to a senior adjudicator.
4. Batch-level quality metrics determine whether the batch is accepted, rejected, or sent for rework.

The platform must support both human reviewers and automated reviewers (VLMs, robotics-specific models, and deterministic validators). It should be extensible to many annotation types, not hard-coded to one task or dataset format.

The core product is the **workflow, annotation/review interface, audit trail, and quality gate**. External tools such as Argus and CVAT are integrations, not the source of truth.

## 2. Users and permissions

Implement role-based access control at the organization/project level. At minimum support:

- **Owner/Admin:** manages users, projects, task schemas, batches, assignments, policies, integrations, and exports.
- **Annotator:** sees assigned episodes, creates and submits annotations, and responds to returned work.
- **Reviewer:** independently reviews submitted episodes and records field/segment-level findings and a verdict.
- **Senior adjudicator:** resolves disputes, can accept either proposal or create a corrected result, and records rationale.
- **Customer/Read-only:** sees only explicitly shared project/batch results, metrics, and permitted exports.

Enforce permissions in the backend, not just the UI. Treat Tailscale access as the network perimeter, not as a replacement for application authentication or authorization.

## 3. Core application workflow

Implement a configurable, auditable episode state machine. A sensible initial lifecycle is:

`ingested → validating → ready → assigned → annotating → submitted → independent_review → rework | adjudication | episode_approved → batch_qa → accepted | rejected | rework → exported`

Exact state names may evolve, but transitions must be explicit, validated, and recorded. Do not allow the UI to arbitrarily mutate workflow status.

### 3.1 Ingestion and episode management

- Create organizations/projects, task definitions, batches, and episodes.
- Upload source media and optional robot telemetry/metadata.
- Support multiple synchronized camera streams per episode.
- Preserve original uploads as immutable source artifacts; store derivatives separately.
- Record metadata such as source, duration, frame rate, resolution, camera identity, timestamps, robot/platform identifiers, task instructions, and available sensor streams.
- Validate uploaded files and surface actionable ingestion errors.
- Support resumable/direct-to-object-storage uploads where practical; do not proxy large media through the API unnecessarily.

### 3.2 Annotation

Build a custom annotation workspace with:

- Video playback, frame stepping, scrubbing, playback speed, and synchronized multi-camera timelines.
- Timeline lanes for actions, subgoals, events, errors/mistakes, and other configured annotation tracks.
- Episode-level labels and metadata.
- Temporal segments with start/end times, labels, descriptions, and optional confidence.
- Frame-level labels and point events.
- Text captions and natural-language descriptions grounded to time ranges.
- A schema/configuration mechanism so projects can define required fields, allowed labels, validation rules, and annotation types.
- Draft autosave, explicit submission, revision history, and clear validation feedback.

Design the data model to accommodate richer annotation modalities without redesigning the platform:

- Episode-level task/outcome labels.
- Temporal action and subtask segmentation.
- Object identity, state, and tracking.
- Bounding boxes, polygons, masks, keypoints, and hand/gripper state.
- Robot state, joint values, end-effector pose, action/state sequences, and trajectories.
- 3D/point-cloud, force/torque, tactile, skeleton, and gaze data where supplied.

Prioritize a usable initial implementation of episode labels, temporal segments, captions/events, and basic geometric annotations. Provide extensible typed schemas and API contracts for additional modalities. Do not pretend unsupported modalities are fully implemented; document their status.

### 3.3 Independent review

- Reviewer assignment must be independent from the annotator.
- Reviewers should not see the annotator's conclusions or another reviewer's verdict until submitting their own independent review, unless an explicit policy says otherwise.
- Support episode-level and field/segment-level approve, reject, flag, correction, and uncertainty findings.
- Capture evidence: affected timestamp/range, annotation reference, reviewer rationale, severity, confidence, and reviewer identity/type.
- Support human reviewers and machine reviewers through the same normalized review-result contract.
- Machine-review records must preserve model/provider, model version, prompt/rubric version, execution time, inputs, output, confidence, and evidence. Never silently overwrite human work with a model result.

### 3.4 Disagreement and adjudication

- Compare annotator output with independent human and automated findings.
- Route policy-defined disagreements, critical defects, and uncertain cases to senior adjudication.
- Present competing labels/findings side by side with synchronized video/evidence.
- Allow the adjudicator to accept either result, edit/create a corrected result, mark unresolvable/indeterminate, or return work for rework.
- Require rationale for adjudication and preserve all prior submissions and decisions.
- Keep human consensus distinct from machine consensus; automated reviewers do not count as independent human reviewers.

### 3.5 Batch quality gate

Provide configurable quality policies at the batch/project level. Metrics should include, where applicable:

- Required-field and schema completeness.
- Episode pass rate and batch pass rate.
- Critical, major, and minor defect rates.
- Reviewer agreement and disagreement rates.
- Adjudication and rework rates.
- Annotation/review throughput and cycle time.
- Per-annotator, per-reviewer, and per-model quality trends.
- Model precision/recall or task-specific performance against adjudicated ground truth where measurable.
- Stratification by task, annotation class, camera, project, and defect category.

Acceptance thresholds must be configurable rather than hard-coded. Start with sensible example policies, clearly marked as defaults, not universal quality standards. **Agreement alone is not proof of correctness.** Batch acceptance must be reproducible from recorded metrics, policy version, and the set of episode revisions evaluated.

Provide a batch dashboard showing status, progress, quality metrics, blockers, rework, and an explicit accept/reject/rework outcome with an audit trail.

## 4. Architecture and technology choices

Use a modular monolith initially: one coherent application codebase with independently deployable API and worker processes. Do not split into microservices without a concrete requirement. Keep integrations behind interfaces/adapters.

### Frontend

- Next.js + TypeScript.
- React-based annotation/review UI with a purpose-built timeline and video workspace.
- Use a suitable browser HLS player (for example, hls.js where appropriate).
- Responsive enough for administration and customer reporting; prioritize desktop workflows for annotation.

### Backend and workflow

- Python + FastAPI for APIs and business logic.
- DBOS for durable, long-running business workflows and retries, backed by PostgreSQL.
- Keep workflow state and business decisions authoritative in PostgreSQL/DBOS. Do not duplicate the same state machine in NATS consumers.
- Design workflow steps to wait durably for human actions rather than holding open worker processes for hours or days.

### Database and authentication

- Use Supabase-hosted PostgreSQL as the managed relational database, subject to user-provided project configuration. **Do not use Supabase Auth for login.**
- Implement the platform's own passwordless magic-link authentication using the Resend account already configured on this machine. Resend is the email delivery provider, not the identity/session provider.
- Implement a secure, one-time, expiring magic-link token flow: generate cryptographically random tokens, store only token hashes, enforce short expiry and single use atomically, rate-limit requests and verification attempts, avoid account-enumeration responses, and issue secure, HttpOnly, SameSite cookies over HTTPS. Support invitation-based account creation and organization/project membership.
- Build application identity, membership, and role records in PostgreSQL. Backend validates the platform's own signed session/JWT and performs all business authorization. Keep signing keys and Resend credentials in environment variables or a secrets manager.
- Do not assume custom application JWTs are automatically trusted by Supabase Auth, Supabase's `auth.uid()`, or PostgREST. The FastAPI backend is the trusted database access path. If PostgreSQL RLS is used, configure custom claims/transaction context and a non-owner, non-BYPASSRLS application role deliberately; document and test it. Otherwise enforce authorization in FastAPI and avoid giving browser clients direct database access.
- Use PostgreSQL as the authoritative system of record for users' application profiles, organizations, projects, tasks, batches, episodes, annotation revisions, assignments, reviews, adjudications, QA policies/results, audit events, and integration metadata.
- Use migrations and typed/validated schemas. JSONB is appropriate for extensible annotation payloads, with stable relational keys and indexes for workflow-critical data.

### Messaging

- NATS with **JetStream** for durable messaging, job distribution, and event fanout.
- Use durable consumers, acknowledgments, retry/backoff, dead-letter/error handling, and idempotent handlers.
- Suggested event subjects include `episode.ingested`, `media.transcode.requested`, `media.transcode.completed`, `annotation.submitted`, `review.requested`, `review.completed`, `adjudication.requested`, `adjudication.completed`, `batch.qa.requested`, `batch.qa.completed`, and `export.requested`.
- Use a transactional outbox (or equivalent reliable publish pattern) for events associated with PostgreSQL mutations. Do not assume a database commit and NATS publish are atomic.

### Cache and ephemeral coordination

- Redis for cache, rate limiting, temporary coordination, and presence/realtime ephemeral state if needed.
- Redis is not the system of record and must not be the only place a workflow, annotation, or review decision exists.

### Object storage and media

- MinIO as S3-compatible object storage.
- Keep original media immutable. Store HLS renditions, thumbnails, previews, derived files, and exports as separate artifacts.
- Use short-lived signed URLs or an authenticated media gateway for browser access. Enforce project/episode authorization; never expose an unrestricted public bucket.
- FFmpeg workers transcode uploaded video to HLS renditions suitable for browser playback and seeking. Generate master and media playlists, segments, and thumbnails; persist job status and artifact metadata.
- Do not make the FastAPI request process transcode videos. Use background workers and NATS/DBOS orchestration.
- Make transcoding configurable and resource-bounded. Handle retries, malformed files, and partial output cleanup safely.
- Consider CDN delivery only if compatible with the private Tailscale access model; do not make media public for convenience.

### Robotics and annotation integrations

- **Argus:** optional robotics-oriented pre-annotation/data-QA adapter. It may propose annotations; platform-owned records remain canonical. Preserve tool/model provenance and require configured review before acceptance.
- **CVAT:** optional integration for advanced visual/geometric labeling. Do not make the main platform dependent on a separate CVAT UI for the core workflow.
- **LeRobot:** support export/import mapping where useful; provide a documented, versioned export format and do not assume every customer's dataset exactly matches LeRobot.
- **VLM providers:** implement a provider-neutral interface for automated review. Keep provider keys/configuration out of source code. Include a deterministic/mock reviewer so the full workflow can be developed and tested without API credentials.
- **Deterministic validators:** support schema, timestamp, coordinate, trajectory, synchronization, and task-specific checks independently of VLMs.

### Data warehouse

- Snowflake is the intended analytical warehouse. Build a downstream analytics integration and a dbt project for transformations/models.
- Warehouse availability must not block core application workflows or batch acceptance.
- Design the export/CDC boundary now, but keep the Snowflake connector configurable and safe to disable until the user supplies account and credentials.
- Do not query Snowflake for transactional UI operations. Batch decisions are computed and recorded in the application database; warehouse reporting is downstream.

### Observability

Keep the full observability stack:

- OpenTelemetry instrumentation for application traces, metrics, and logs.
- Prometheus for metrics collection.
- Grafana for dashboards.
- Loki for logs.
- Tempo for distributed traces.

Instrument API requests, workflow executions, NATS consumers, media/transcoding jobs, model calls, database operations, and export jobs. Include correlation IDs across an episode workflow. Configure retention and storage limits to protect disk. Do not add Sentry.

## 5. Hosting, networking, and Tailscale security

The target host/provider is **Akamai (formerly Linode) infrastructure**, using the user's existing machine(s) and Tailscale network. Inspect the current machine and environment before making infrastructure changes; do not assume a clean host.

**Everything operated by this application must be private to the existing Tailscale tailnet.** This includes:

- The web application at `data.somuchflare.com`.
- API endpoints and internal callbacks.
- Supabase self-managed components, if any are run locally.
- MinIO console and S3 API, NATS monitoring/management, Redis, database administration, Grafana, Prometheus, Loki, Tempo, worker/admin endpoints, and deployment/host administration.

Requirements:

- No public inbound application, API, storage, broker, database, monitoring, or admin ports.
- Do not use Tailscale Funnel or create a public reverse-proxy route.
- Bind internal services to loopback, private container networks, or Tailscale interfaces as appropriate. Use host firewall rules and Tailscale ACLs/grants for defense in depth.
- Make `data.somuchflare.com` resolve and work for authorized tailnet clients only. Investigate the existing DNS/Tailscale setup and implement the safest compatible approach (for example, tailnet split DNS/private DNS plus valid TLS). Do not publish a public DNS record that exposes a reachable application endpoint. If public DNS validation is required for a certificate, use DNS-01 without opening inbound access.
- Use valid HTTPS/TLS for the application and protect service-to-service traffic where it crosses trust boundaries.
- Keep external managed services (such as hosted Supabase PostgreSQL, Snowflake, and Resend) on their provider endpoints over TLS with least-privilege credentials. Resend is used only for outbound transactional email; do not add public inbound webhook endpoints unless a concrete feature requires them. If a provider offers private connectivity compatible with the user's setup, document and prefer it; do not falsely claim those vendor endpoints are themselves inside the tailnet.
- Prepare deployment/configuration so all self-hosted services can communicate over the private network. Never expose MinIO or database credentials to the browser.
- Document required Tailscale ACLs, device tags, DNS settings, routes, and access assumptions. Do not weaken existing tailnet policy broadly just to make the app work.

A key constraint: tailnet access is the outer network gate; the platform's own Resend-delivered magic-link authentication and application RBAC remain required inside the application.

## 6. Deployment and operations

- Use Docker/Compose or another lightweight, reproducible container deployment appropriate to the existing Akamai host. Prefer the least complex deployment that supports the agreed stack; do not introduce Kubernetes unless the existing environment already requires it.
- Provide health checks, restart policies, resource limits, persistent volumes, backups, and documented upgrade/rollback steps.
- Separate API and worker processes, even if they share the same backend repository/image.
- Keep secrets in environment variables or a suitable secret manager; document rotation.
- Provide a single-command local development setup with mock integrations and a small synthetic demo dataset.
- Provide production deployment scripts/configuration, but do not apply destructive host or firewall changes without inspecting and documenting their impact.
- Add database backup/restore instructions and MinIO backup/replication considerations.
- Ensure migrations and startup are repeatable. Avoid startup races between dependent services.
- Make all optional integrations degrade gracefully when credentials are absent.

## 7. Data model and auditability

At minimum, model these entities (names may differ if documented):

- Organization, User/Profile, Membership, Role.
- Project, TaskDefinition/AnnotationSchema, Batch, Episode.
- MediaAsset, MediaStream, MediaArtifact, SensorStream/Telemetry reference.
- Annotation, AnnotationRevision, AnnotationItem/Segment, AnnotationAssignment.
- ReviewAssignment, ReviewSubmission, ReviewFinding, ReviewerProvenance.
- Adjudication, AdjudicationFinding, WorkflowTransition.
- QAPolicy/PolicyVersion, EpisodeQualityResult, BatchQualityResult.
- ExportJob/ExportArtifact, IntegrationConfig, AuditEvent, OutboxEvent.

Every submitted annotation and review must be immutable/versioned. Corrections create new revisions. Every important state transition, assignment, decision, override, export, and administrative change must be auditable with actor, timestamp, entity/version, and relevant rationale. Preserve the ability to reconstruct why a batch was accepted using the exact episode revisions, review decisions, policy version, and metric inputs.

## 8. UX expectations

Create a polished, practical application rather than a generic admin template. At minimum provide:

1. Login via the platform's own Resend-delivered magic link (not Supabase Auth).
2. Project/batch/episode navigation and status views.
3. Annotator workspace with synchronized video, timeline lanes, annotation editor, validation, autosave, and submission.
4. Independent review workspace with evidence-linked findings and verdict submission.
5. Adjudication workspace that compares conflicting submissions and captures a final resolution/rationale.
6. Batch QA dashboard with thresholds, metrics, episode-level drill-down, and accept/reject/rework status.
7. Admin screens for task schemas, assignments, users/roles, project settings, and QA policies.
8. Customer/read-only reporting and controlled export access.

Show useful empty, loading, error, and permission-denied states. Make keyboard-driven video/timeline work efficient. Do not let the UI claim an action succeeded until the server confirms it.

## 9. Implementation sequence

Build in vertical slices so the application is usable early:

**Phase 1 — Foundation:** repository, app skeleton, local development, custom Resend magic-link authentication, database schema/migrations, RBAC, project/batch/episode CRUD, MinIO adapter, synthetic fixtures, baseline observability.

**Phase 2 — Core annotation:** upload/ingestion, FFmpeg HLS pipeline, media playback, timeline, configurable annotation schema, annotation editing, autosave, immutable revisions, submission.

**Phase 3 — Human QA workflow:** assignment, blind independent review, findings/verdicts, disagreement rules, adjudication, audit trail, DBOS workflows, NATS JetStream integration and outbox.

**Phase 4 — Automated review and batch gate:** deterministic validators, provider-neutral VLM review adapter, Argus adapter/mock, configurable QA policies, batch dashboard and reproducible acceptance results.

**Phase 5 — Exports and analytics:** versioned export format, LeRobot mapping where relevant, Snowflake connector, dbt project, customer reporting.

**Phase 6 — Production hardening:** Tailscale-only ingress/DNS/TLS, ACL documentation, backups, resource/retention policies, monitoring dashboards/alerts, security review, load tests using bounded synthetic media, deployment and rollback docs.

Do not defer all user-visible functionality until every provider integration is configured. Use mocks and adapters to complete and test the end-to-end workflow.

## 10. Dataset-based validation and budget limits

The completed application must be exercised against a small, representative selection of real robotics datasets in addition to synthetic fixtures. The purpose is to validate ingestion, metadata preservation, video playback/transcoding, annotation import, synchronized streams, telemetry handling, and export—not to train models or download entire research datasets.

### Required datasets to investigate

1. **RoboInter-Data — required candidate**  
   https://huggingface.co/datasets/InternRobotics/RoboInter-Data  
   Official project: https://github.com/InternRobotics/RoboInter  
   Useful for dense per-frame annotations, temporal segments, object/gripper boxes, traces/waypoints, contact events, and LeRobot v2.1-style Parquet + MP4 data. The full repository is listed at roughly 408 GB; do not download it wholesale. Investigate the lightweight annotation-only LMDB or download only a few selected episodes and the minimum associated video/action files needed for an end-to-end test. **The Hugging Face dataset card lists CC BY-NC-SA 4.0. Do not use this dataset for commercial activity, production customer data, or commercial model training unless the user obtains separate permission or confirms an applicable license.** Respect any gated-access requirements and original DROID/RH20T source terms.

2. **Poseidon / PSDN datasets — required candidate**  
   Catalog: https://www.psdn.ai/datasets  
   Investigate the publicly available sample links first. Particularly relevant entries include the multimodal behavioral dataset (RGB video, depth, instance segmentation, and actions, described as LeRobot-compatible), the robotic-arm pick-and-place dataset (video plus robot telemetry/camera metadata), and humanoid egocentric manipulation video. The provider describes its datasets as consent-collected and commercially licensed, but full access may require a request. Use only samples that are actually available under clear terms. Do not request paid access, sign a contract, or incur a charge without user approval.

### Additional reputable candidates

3. **DROID — optional, high-value multi-camera validation**  
   Official documentation: https://droid-dataset.github.io/droid/  
   The official documentation describes synchronized camera recordings, metadata, HDF5 trajectory/state data, and RLDS releases. It lists a 100-episode debugging subset at approximately 2 GB and a full RLDS release at approximately 1.7 TB. Do not download the 100-episode subset as a whole under the default budget. Prefer one or a few individually selected episodes if they can be fetched selectively. Verify the exact data license/terms for the chosen release before use; do not infer the data license from code licenses or third-party summaries.

4. **BridgeData V2 — optional real-world manipulation validation**  
   Official project: https://bridgedata-v2.github.io/  
   Useful for language-conditioned demonstrations across tabletop manipulation skills and diverse environments. The official project reports 53,896 trajectories. Use a public preview or a tiny selected sample only. Verify the original publisher's current dataset license and access terms before downloading or using it; do not rely solely on third-party dataset aggregators.

5. **robomimic demonstration datasets — recommended lightweight format test**  
   Official documentation: https://robomimic.github.io/docs/  
   The robomimic documentation provides a small Lift (PH) quickstart dataset and HDF5 examples. Use a low-dimensional sample where possible to exercise HDF5 ingestion, observations/actions, dataset metadata, and import validation without needing a large video download. Verify the selected dataset's terms independently of the robomimic software license.

6. **RH20T — optional future modality validation; do not download for this MVP**  
   Official project: https://rh20t.github.io/  
   Relevant for multi-view RGB-D, robot state/actions, force/torque, tactile, and audio. The original dataset is very large (the project describes tens of terabytes, with reduced releases still multiple terabytes) and includes volunteer-recorded human-robot interactions that may contain faces and voices. Defer full data access; use only metadata or a very small sample if the user explicitly authorizes it and the selected subset's license/privacy terms are confirmed.

### Test execution requirements

- Inspect each candidate's license, access conditions, download format, approximate size, and privacy notes before downloading. Record the exact dataset revision/version or source commit where available.
- Default test-download budget: **1.2 GB aggregate across all third-party datasets combined (1,200,000,000 bytes)**, no more than **500 MB from any one dataset**, and no more than **3 episodes per dataset**. The 1.2 GB aggregate limit is a hard ceiling, not a target; count all downloaded dataset content across sources, including metadata, manifests, annotations, media, archives, and retries. Track cumulative bytes and stop before reaching the ceiling. Do not exceed it, download archives larger than 500 MB, or access paid/gated full datasets without explicit user approval. If a dataset cannot be sampled within these limits, skip the download and document why.
- Prefer samples, preview files, annotation-only subsets, and selective file/episode downloads. Avoid full dataset clones, full archive extraction, model checkpoints, and dataset-derived training runs.
- Do not run GPU training or paid model inference as part of dataset validation. Use deterministic validators and mock VLM review by default; external VLM calls require an available free allowance or explicit user approval.
- Preserve source data as read-only, keep test copies in a clearly named project test directory, and clean up only files downloaded by this project after testing unless retaining them is explicitly useful and disk permits.
- For each available dataset, test what its actual contents support: ingestion, episode metadata, one or more video streams, timestamps, HLS transcoding/playback, available telemetry/actions, annotation parsing/import, workflow progression through annotator → independent review → adjudication (including a forced disagreement) → batch QA → export.
- Support the tested source formats through explicit adapters or documented import mappings. At minimum evaluate MP4/video + JSON metadata, LeRobot/Parquet, LMDB annotations where available, and HDF5 trajectories where available. Do not claim a format is supported merely because the dataset name appears in this specification.
- Produce `docs/dataset-validation-report.md` listing datasets attempted, source URLs/revisions, license/terms checked, files and episode counts used, bytes downloaded, formats exercised, test outcomes, skipped tests, and any schema/format gaps. Do not include licensed media, credentials, or large dataset files in Git.
- If access or licensing blocks a dataset, continue with other candidates and synthetic fixtures. Never let dataset access block implementation of the application.

## 11. Required plain-English product and testing guide

After implementation, deployment preparation, and dataset validation are complete, create a separate, user-facing documentation artifact at **`docs/WHAT_WE_BUILT_AND_HOW_TO_TEST.md`**. This is a required deliverable, not an optional README summary. Write it in plain English for a technically capable product owner or tester who did not build the application. Be clear and specific without turning it into an exhaustive engineering manual.

The guide must explain:

- What the application does, who uses it, and the purpose of each major workspace.
- What was actually implemented versus mocked, partially implemented, deferred, or blocked by missing credentials/provider access. Clearly distinguish working functionality from planned functionality.
- A high-level architecture diagram showing the browser, application/API, PostgreSQL/Supabase, DBOS, NATS JetStream, Redis, MinIO, media/transcoding workers, AI/deterministic reviewers, Snowflake, observability, and the Tailscale access boundary. Show external managed providers outside the private tailnet where applicable.
- A simple episode lifecycle diagram, from ingestion through annotation, independent review, disagreement/adjudication, batch QA, and export.
- A concise explanation of the main data types and what a user can do with them (episode labels, temporal segments, captions/events, geometry, robot telemetry, media artifacts, and exports), accurately reflecting implemented coverage.
- Setup and access prerequisites, including how to connect to Tailscale, reach `https://data.somuchflare.com`, request a magic link, and sign in. Never include secrets, API keys, private URLs that were not authorized for sharing, or credential values.
- A practical, numbered, end-to-end walkthrough for each role: Admin/Owner, Annotator, Reviewer, Senior Adjudicator, and Customer/Read-only. Include the exact screens/menus or visible controls to use, the expected result after each step, and how to tell whether the step succeeded.
- At least one complete test scenario that intentionally creates a disagreement and verifies that the adjudication decision is reflected in episode status, batch metrics, audit history, and the final export.
- A machine-review test scenario showing deterministic review and mock VLM review, how provenance/evidence appears, and how missing external model credentials affect behavior.
- A media test scenario covering upload, processing/transcoding, HLS playback/seeking, and any supported multi-camera or telemetry synchronization. Include expected behavior and common failure symptoms.
- A batch QA test scenario demonstrating both a passing batch and a failing/rework batch, including which metrics or policy thresholds caused each outcome.
- A data import/export test scenario using the supported sample dataset adapters and a small exported result. State exactly which dataset formats were actually exercised.
- A security test checklist: unauthenticated access is denied; role/project permissions are enforced; users cannot access another project's media by guessing URLs or IDs; expired/reused magic links fail; internal infrastructure/admin endpoints are not reachable outside the authorized Tailscale network; and secrets are not exposed in browser responses or logs.
- A troubleshooting section for common issues such as missing Resend configuration, unavailable MinIO/NATS/Redis, failed transcode, unsupported dataset format, and unavailable Snowflake or VLM credentials.
- A final acceptance checklist that a user can work through to verify the application end-to-end.

Use readable Markdown headings, plenty of concise bullet points, and at least two diagrams (Mermaid is preferred; ASCII diagrams are acceptable if they render more reliably). Make the guide actionable: every test flow must state **preconditions, steps, expected outcomes, and evidence to inspect**. Keep each workflow focused; avoid dumping source code, internal implementation minutiae, or huge API inventories. Link to the relevant setup, architecture, operations, and dataset-validation documents in the repository.

The guide must be based on the implementation and tests that actually exist. Do not claim a flow passes unless it has been executed successfully. Mark any manual step that still requires the user, and distinguish automated tests from manual acceptance tests.

## 12. Definition of done

The implementation is ready for user handoff when:

- The private repository exists under `kpeluso`, with source, infra, tests, docs, and commits pushed (or the exact GitHub blocker is documented).
- A developer can run the app locally using documented steps and example environment variables.
- A synthetic episode can be ingested, transcoded to HLS, annotated, independently reviewed, adjudicated, evaluated by batch QA, and exported end-to-end.
- The custom Resend-delivered magic-link flow works end-to-end using the existing Resend account/configuration, or the exact missing configuration is documented. Tokens are one-time, expiring, stored hashed, and rate-limited.
- At least one small real dataset sample has been tested where access and licensing permit; the dataset validation report records exact limits and results. If no real sample can legally or practically be used, document the blocker and validate the corresponding formats with synthetic fixtures.
- Dataset testing stays within the hard **1.2 GB aggregate download ceiling (1,200,000,000 bytes)** unless the user explicitly approves an exception.
- At least one deterministic automated reviewer and one mock/provider-neutral VLM reviewer can generate structured review results with provenance.
- Annotation/review revisions and workflow transitions are auditable and recoverable.
- Missing external credentials disable only the relevant integration, not the core application.
- The production deployment is prepared for `data.somuchflare.com` and is restricted to Tailscale. If access cannot be verified without the user's DNS/Tailscale changes, document exactly what remains and do not expose a temporary public endpoint.
- Health checks, logs, metrics, traces, backups, resource limits, and retention settings are documented/configured.
- The required `docs/WHAT_WE_BUILT_AND_HOW_TO_TEST.md` guide exists and accurately explains the delivered product, implemented limitations, diagrams, and role-specific end-to-end test flows.
- The final handoff includes architecture, local setup, deployment, operations, security/Tailscale, data model, known limitations, links to the plain-English product/testing guide and dataset-validation report, and **one consolidated plain-English list of every action the user must take**.

## 13. Required final handoff format

At completion, report:

1. Private GitHub repository URL and latest commit hash (only if successfully created and pushed).
2. What is implemented and what was tested, including the exact end-to-end flow tested.
3. What is deployed and what is not deployed; never imply an external provider or DNS change is complete if it is not.
4. Known limitations and deliberate deferrals.
5. **One long, ordered, plain-English checklist** of all user actions needed to finish wiring up the system. Consolidate all account creation, billing, credentials, provider settings, DNS/Tailscale changes, access approvals, and deployment approvals into this one list. For each task, explain where to do it and what value/configuration to provide, without exposing secrets in the repository or chat logs. Include any provider free-tier quotas, cost risks, usage alerts/budget settings, and any action that requires paid access. Do not provision or upgrade paid services without explicit approval.

Do not ask the user a sequence of questions during development. Make progress with mocks, interfaces, and reasonable defaults; collect genuine blockers in the final checklist. The final response must link to `docs/WHAT_WE_BUILT_AND_HOW_TO_TEST.md` and summarize the key manual test paths without repeating the entire guide.

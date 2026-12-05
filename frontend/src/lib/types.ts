// Shapes returned by the FastAPI backend (see backend/das/api/*.py — the dict literals are the contract).

export interface User { id: string; email: string; display_name: string; is_god?: boolean; is_agent?: boolean }
export type ProjectRole = 'admin' | 'annotator' | 'reviewer' | 'adjudicator' | 'customer';
export interface OrgRef { id: string; name: string; slug: string; role: string }
export interface ProjectRef { id: string; name: string; org_id: string; roles: ProjectRole[] }
/** Present only for gods: the perspective they are looking through (null = their real roles) and the ones on offer. */
export interface GodView { view_as: string | null; perspectives: { value: string; label: string }[] }
export interface Me { user: User; orgs: OrgRef[]; projects: ProjectRef[]; email_mode: string | null; god?: GodView }

export interface Project { id: string; org_id: string; name: string; description: string; settings: Record<string, unknown>; roles: ProjectRole[]; created_at: string }
export interface Member extends User { org_role: string; roles: ProjectRole[]; is_active: boolean; is_god?: boolean; last_login_at?: string | null; agent?: { id: string; role: AgentRole; provider: string; model: string; enabled: boolean } }
export interface Invitation { id: string; email: string; org_role: string; project_id: string | null; project_roles: string[]; expires_at: string; created_at: string; status: 'pending' | 'accepted' | 'revoked' | 'expired' }

// ---- task schema (das.schema/v1)
export type FieldType = 'enum' | 'text' | 'bool' | 'number';
export interface SchemaField { key: string; label?: string; type: FieldType; options?: string[]; required?: boolean }
export interface SchemaTrack { key: string; label?: string; type: string; labels?: string[]; required?: boolean; min_items?: number; allow_overlap?: boolean; text_required?: boolean; color?: string }
export interface SchemaRule { kind: string; [k: string]: unknown }
export interface TaskSchema { format?: string; episode_fields?: SchemaField[]; tracks?: SchemaTrack[]; rules?: SchemaRule[] }
export interface TaskDef { id: string; project_id: string; name: string; instructions: string; current_schema_id: string | null; schemas: { id: string; version: number; created_at: string; definition: TaskSchema }[]; item_types: Record<string, 'editor' | 'stored'> }

// ---- annotation payload (das.annotation/v1)
export interface BBoxGeometry { kind?: string; x: number; y: number; w: number; h: number }
export interface AnnoItem {
  id: string; track: string; type: string; label?: string | null;
  start?: number; end?: number; t?: number; text?: string; confidence?: number | null;
  stream?: string; geometry?: Record<string, unknown>; attrs?: Record<string, unknown>;
}
export type LabelValue = string | number | boolean | null | undefined;
export interface AnnoPayload { format?: string; episode_labels: Record<string, LabelValue>; items: AnnoItem[] }
export interface Issue { code: string; message: string; severity: 'error' | 'warning' | string; target_type: 'episode' | 'field' | 'item' | string; target_ref: string | null; start: number | null; end: number | null; category?: string }

export interface Revision {
  id: string; revision_no: number; status: string; origin: string; author_id: string | null; parent_revision_id: string | null;
  payload_sha256: string | null; autosave_seq: number; validation: { issues?: Issue[] } | null; provenance: Record<string, unknown> | null;
  created_at: string; updated_at: string; submitted_at: string | null; payload?: AnnoPayload;
}

// ---- policy
export interface Threshold { metric: string; op: string; value: number; on_fail?: 'rework' | 'reject' }
export interface PolicyDef { format?: string; note?: string; routing: Record<string, unknown>; batch: { require_all_resolved?: boolean; thresholds?: Threshold[] } }
export interface Policy { id: string; project_id: string; name: string; current_version_id: string | null; versions: { id: string; version: number; created_at: string; definition: PolicyDef }[] }

// ---- batches / episodes
export interface Batch {
  id: string; project_id: string; name: string; status: string; task_definition_id: string; schema_id: string; qa_policy_id: string | null;
  shared_with_customers: boolean; customer_exports_allowed: boolean; created_at: string; episode_counts?: Record<string, number>;
  roles?: ProjectRole[]; schema?: TaskSchema;
}
export interface IngestError { code: string; message: string; camera?: string }
export interface EpisodeRow {
  id: string; batch_id: string; project_id: string; name: string; state: string; task_instruction: string; duration_s: number | null;
  meta: Record<string, unknown>; ingest_errors?: IngestError[]; rework_count: number; approved_revision_id: string | null;
  correlation_id?: string; created_at: string; updated_at: string; annotator?: User | null; reviewer?: User | null; adjudicator?: User | null;
  /** The most recent AI-agent run on the episode (admins only). */
  agent_run?: { id: string; role: string; status: AgentRunStatus; error_code: string | null; error: string | null; summary: string; at: string } | null;
}
export interface Stream {
  id: string; camera: string; position: number; start_offset_s: number; duration_s: number | null; fps: number | null; width: number | null; height: number | null;
  codec: string | null; frame_count: number | null; transcode_status: string; transcode_error: string | null; hls_url: string | null; poster_url: string | null;
}
export interface Transition { from: string | null; to: string; at: string; actor_type: string; actor: User | null; reason: string; context: Record<string, unknown> }
export type Capability = 'admin' | 'annotate' | 'review' | 'adjudicate' | 'customer';
export interface EpisodeDetail extends EpisodeRow {
  capabilities: Capability[]; streams: Stream[];
  sensor_streams: { id: string; name: string; kind: string; shape: number[]; rate_hz: number | null; sample_count: number }[];
  batch: { id: string; name: string; status: string };
  assets?: { id: string; kind: string; filename: string; size_bytes: number; status: string; sha256: string | null }[];
  review_status?: string | null; transitions?: Transition[];
}
export interface Telemetry { id: string; name: string; kind: string; shape: number[]; rate_hz: number | null; channels: string[] | null; preview: { t: number[]; values: number[][] } | null; stats: { min?: number[]; max?: number[]; [k: string]: unknown } | null }

export interface QueueRow { id: string; name: string; state: string; duration_s: number | null; rework_count: number; batch: { id: string; name: string }; project: { id: string; name: string }; updated_at: string }
export interface Queue { annotate: QueueRow[]; review: QueueRow[]; adjudicate: QueueRow[] }

// ---- reviews
export type FindingKind = 'approve' | 'reject' | 'flag' | 'correction' | 'uncertain';
export type Severity = 'critical' | 'major' | 'minor' | 'info';
export interface Finding {
  id?: string; kind: FindingKind; severity: Severity; category: string; target_type: 'episode' | 'field' | 'item'; target_ref: string | null;
  start_s: number | null; end_s: number | null; stream: string | null; rationale: string; confidence: number | null;
  correction: Record<string, unknown> | null; evidence?: Record<string, unknown>;
}
export interface Provenance { reviewer: User | null; provider: string | null; model: string | null; model_version: string | null; rubric_version: string | null; executed_at: string | null; duration_ms: number | null; inputs: Record<string, unknown> | null }
export interface Review { id: string; revision_id: string; reviewer_type: string; phase: string; verdict: string; confidence: number | null; summary: string; created_at: string; independent_payload: AnnoPayload | null; provenance: Provenance; findings: Finding[] }

export interface LabelDiff { field: string; annotator: LabelValue; reviewer: LabelValue }
export interface SegmentDiff { track: string; kind: 'only_annotator' | 'only_reviewer' | 'label' | 'boundary'; annotator_item?: string; reviewer_item?: string; iou?: number; annotator_label?: string | null; reviewer_label?: string | null; start: number; end: number }
export interface Comparison { label_diffs: LabelDiff[]; segment_diffs: SegmentDiff[]; labels_compared: number; label_agreement: number | null; mean_segment_iou: number | null }

export interface AnnotationView {
  episode_state: string; schema: TaskSchema; schema_version: number; blinded?: boolean;
  latest_submitted?: Revision | null; approved?: Revision | null; draft?: Revision | null;
  feedback?: { reviews: Review[]; adjudications: { decision: string; rationale: string; resolved_at: string }[] };
  reviews?: Review[];
}
export interface ReviewWorkspace {
  episode_state: string; schema: TaskSchema; task_instruction: string; compare_tracks: string[];
  phase: 'closed' | 'waiting_for_submission' | 'blind' | 'final';
  annotation: Revision | null; machine_reviews: Review[]; blind: AnnoPayload | null; comparison?: Comparison;
}
export interface Adjudication {
  id: string; status: string; reasons: string[]; decision: string | null; rationale: string | null; created_at: string; resolved_at: string | null;
  disagreement: { label_diffs?: LabelDiff[]; segment_diffs?: SegmentDiff[]; machine_critical?: unknown[]; [k: string]: unknown } | null;
  result_revision_id: string | null; adjudicator: User | null;
  findings: { target_type: string; target_ref: string | null; resolution: string; severity: string | null; category: string | null; note: string }[];
  annotator_revision?: Revision; reviewer_proposal?: AnnoPayload; reviews?: Review[];
}
export interface AdjudicationWorkspace { episode_state: string; schema: TaskSchema; task_instruction: string; open: Adjudication | null; history: Adjudication[] }

// ---- QA
export interface Check { metric: string; op: string; threshold: number; value: number | null; passed: boolean; on_fail: string; note: string | null }
export interface Blocker { code: string; message: string; state?: string; count?: number; severity?: string }
export interface QaEpisodeRow { episode_id: string; name: string; state: string; revision_id: string | null; passed: boolean; rework_count: number; adjudicated: boolean; confirmed_defects: { severity: string; category: string }[]; residual_issues: { code: string; message: string }[]; completeness: number | null }
export type Metrics = Record<string, unknown> & {
  per_annotator?: Record<string, Record<string, number | null>>; per_reviewer?: Record<string, Record<string, number | null>>; per_model?: Record<string, Record<string, number | null>>;
  strata?: Record<string, unknown>; notes?: string[];
};
export interface QaResult {
  id: string; batch_id: string; status: string; created_at: string; metrics: Metrics; checks: Check[]; blockers: Blocker[];
  recommended_outcome: string; outcome: string | null; is_override: boolean | null; decision_rationale: string | null; decided_at: string | null;
  inputs_sha256: string; policy_version_id: string | null; policy: PolicyDef; as_of: string | null; decided_by: User | null; episodes?: QaEpisodeRow[];
}
export interface AuditEvent { seq: number; at: string; actor_type: string; actor: User | null; action: string; entity_type: string; entity_id: string | null; episode_id: string | null; batch_id: string | null; rationale: string | null; data: Record<string, unknown> | null; correlation_id: string | null }
export interface Dashboard {
  batch: Batch; roles: ProjectRole[];
  // admin
  policy?: { id: string | null; name: string; version: number | null; version_id: string | null; definition: PolicyDef };
  blockers?: Blocker[];
  live?: { metrics: Metrics; checks: Check[]; would_recommend: string; episodes: QaEpisodeRow[]; note: string };
  pending_result?: QaResult | null; history?: QaResult[]; audit?: AuditEvent[];
  // customer
  result?: QaResult | null; exports_allowed?: boolean;
}
export interface VerifyResult { reproduced: boolean; metric_differences: string[]; recomputed_outcome: string; recorded_outcome: string; inputs_sha256_matches: boolean }
export interface ExportJob { id: string; batch_id: string; format: string; status: string; error: string | null; options: Record<string, unknown>; summary: Record<string, unknown> | null; created_at: string; finished_at: string | null; artifacts: { id: string; filename: string; size_bytes: number; sha256: string; download_url: string }[] }
export interface ReportCard { project: { id: string; name: string }; batch: { id: string; name: string; status: string }; outcome: string | null; decided_at: string | null; summary: Record<string, number | null> | null; exports_allowed: boolean; accepted_episodes: number }
export interface Integrations {
  email: { mode: string; note: string };
  machine_reviewers: { name: string; enabled: boolean; available: boolean; reason: string | null }[];
  vlm: { configured: boolean; provider: string | null; model: string | null };
  argus: { configured: boolean; mode: string | null; note: string };
  cvat: { configured: boolean }; snowflake: { configured: boolean; enabled: boolean };
  project_configs: Record<string, { enabled: boolean; config: Record<string, unknown> }>;
}

// ---- AI agents
export type AgentRole = 'annotator' | 'reviewer' | 'adjudicator';
export type AgentRunStatus = 'queued' | 'running' | 'retrying' | 'succeeded' | 'failed' | 'needs_human' | 'skipped';
export type AgentSettings = Record<string, number | string | string[] | null | undefined>;
export interface AgentModel { id: string; name: string; input_per_mtok: number; output_per_mtok: number; note: string; recommended_for: AgentRole[]; free: boolean }
export interface AgentSettingSpec { key: string; label: string; hint: string; type: 'int' | 'float' | 'text' | 'choices'; min?: number; max?: number; choices?: string[]; roles?: AgentRole[]; advanced?: boolean }
export interface AgentOptions {
  providers: { key: string; label: string; hint: string; needs_base_url: boolean; own_key_required: boolean; server_key_available: boolean }[];
  models: Record<string, AgentModel[]>;
  roles: { role: AgentRole; provider: string; model: string; spend_limit_usd: number; settings: AgentSettings }[];
  settings: AgentSettingSpec[];
  server: { spend_cap_usd: number; spent_usd: number };
  external_ai_allowed: boolean;
  unknown_price: { input_per_mtok: number; output_per_mtok: number };
}
export interface Agent {
  id: string; user_id: string; project_id: string; name: string; role: AgentRole; provider: string; model: string; base_url: string | null;
  has_own_key: boolean; key_hint: string | null; uses_server_key: boolean; server_key_available: boolean;
  spend_limit_usd: number; spent_usd: number; settings: AgentSettings; effective_settings: AgentSettings; enabled: boolean;
  price: { input_per_mtok: number; output_per_mtok: number; known: boolean }; created_at: string; updated_at: string;
  stats?: { runs: number; by_status: Record<string, number>; open_assignments: number; last_run: { id: string; status: AgentRunStatus; at: string; error: string | null } | null };
}
export interface AgentRun {
  id: string; agent: { id: string; name: string; role: AgentRole | null }; role: string;
  episode: { id: string; name: string; state: string; batch_id: string } | null;
  status: AgentRunStatus; attempts: number; error_code: string | null; error: string | null; summary: string; provider: string | null; model: string | null;
  model_calls: number; input_tokens: number; output_tokens: number; cost_usd: number; result: Record<string, unknown>;
  created_at: string; started_at: string | null; finished_at: string | null; events?: AgentEvent[];
}
export interface AgentEvent {
  seq: number; at: string; level: 'info' | 'warning' | 'error'; kind: string; message: string; data: Record<string, unknown>; run_id: string | null;
  agent: { id: string; name: string; role: AgentRole | null }; episode: { id: string; name: string } | null;
}
export interface AgentWork { steps: (Omit<AgentRun, 'episode' | 'events'> & { notes: { kind: string; level: string; message: string }[] })[]; total_cost_usd: number; can_open_log: boolean; project_id: string }

select r.id as result_id, r.batch_id, b.name as batch_name, b.project_id, r.recommended_outcome, r.outcome, r.is_override,
       r.created_at as computed_at, r.decided_at,
       parse_json(r.metrics):episode_pass_rate::float               as episode_pass_rate,
       parse_json(r.metrics):reviewer_agreement_rate::float         as reviewer_agreement_rate,
       parse_json(r.metrics):adjudication_rate::float               as adjudication_rate,
       parse_json(r.metrics):rework_rate::float                     as rework_rate,
       parse_json(r.metrics):residual_critical_defect_rate::float   as residual_critical_defect_rate,
       parse_json(r.metrics):episodes_total::int                    as episodes_total
from {{ source('raw', 'batch_quality_results') }} r
join {{ source('raw', 'batches') }} b on b.id = r.batch_id

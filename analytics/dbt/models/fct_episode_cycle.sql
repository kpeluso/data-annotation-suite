with t as (
  select entity_id as episode_id,
         min(case when to_state = 'assigned' then created_at end)          as first_assigned_at,
         max(case when to_state = 'episode_approved' then created_at end)  as approved_at,
         count_if(to_state = 'rework')                                     as rework_count,
         count_if(to_state = 'adjudication')                               as adjudication_count
  from {{ source('raw', 'workflow_transitions') }}
  where entity_type = 'episode'
  group by 1)
select e.id as episode_id, e.batch_id, e.state, t.first_assigned_at, t.approved_at, t.rework_count, t.adjudication_count,
       datediff('second', t.first_assigned_at::timestamp_tz, t.approved_at::timestamp_tz) as cycle_seconds
from {{ source('raw', 'episodes') }} e
left join t on t.episode_id = e.id

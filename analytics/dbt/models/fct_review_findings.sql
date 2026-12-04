select e.batch_id, s.reviewer_type, f.kind, f.severity, f.category, count(*) as findings
from {{ source('raw', 'review_findings') }} f
join {{ source('raw', 'review_submissions') }} s on s.id = f.submission_id
join {{ source('raw', 'episodes') }} e on e.id = s.episode_id
group by 1, 2, 3, 4, 5

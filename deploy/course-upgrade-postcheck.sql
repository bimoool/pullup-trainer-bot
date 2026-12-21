select /*q:course-defaults*/ (
   (select version_num from alembic_version) = 'df7a9c5b3201'
   and not exists (select 1 from course_grants)
   and not exists (select 1 from pending_payments where amount_rub is not null)
   and not exists (select 1 from users where paid_course is distinct from false
     or pending_days is distinct from 0 or sales_stage is distinct from 0
     or course_cohort is not null or return_offer_at is not null or activation_deadline_at is not null
     or sales_consent_at is not null or sales_last_sent_at is not null or sales_last_key is not null)
);

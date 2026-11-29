-- 1) Yayın kuyruğuna Facebook Sayfası hedefleri.
alter table public.publishing_queue
  drop constraint if exists publishing_queue_platform_check;
alter table public.publishing_queue
  add constraint publishing_queue_platform_check
  check (platform in ('youtube','instagram_reels','instagram_post','facebook_video','facebook_post'));

-- 2) Otomatik konu önerileri: sistem konu seçer, kullanıcı onaylar, sonra video üretilir.
create table if not exists public.topic_suggestions (
  id uuid primary key default gen_random_uuid(),
  suggested_on date not null default current_date,
  type text not null,
  title text not null,
  topic text not null,
  lesson_name text,
  format text not null default '9:16',
  content_track text not null default 'ogrenci',
  reason text,
  status text not null default 'pending',
  job_id uuid references public.video_jobs(id),
  decided_at timestamptz,
  created_at timestamptz not null default now(),
  constraint topic_suggestions_status_check check (status in ('pending','approved','rejected')),
  constraint topic_suggestions_unique unique (suggested_on, type, topic)
);

create index if not exists topic_suggestions_status_idx
  on public.topic_suggestions(status, created_at desc);

alter table public.topic_suggestions enable row level security;
grant select, insert, update, delete on public.topic_suggestions to service_role;
select pg_notify('pgrst','reload schema');

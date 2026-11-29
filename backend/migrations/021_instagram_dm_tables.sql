-- Instagram DM tabloları. Depoda bu tabloları oluşturan bir migration yoktu;
-- tablolar eksikse gelen mesajlar kaydedilemiyor ve panel boş görünüyordu.
-- Tablolar zaten varsa bu dosya hiçbir şeyi değiştirmez.
create table if not exists public.instagram_conversations (
  id uuid primary key default gen_random_uuid(),
  instagram_user_id text not null unique,
  current_step text not null default 'init',
  source text default 'instagram_dm',
  interest text,
  crm_lead_id uuid,
  last_message_at timestamptz default now(),
  created_at timestamptz not null default now()
);

create table if not exists public.instagram_messages (
  id uuid primary key default gen_random_uuid(),
  message_id text not null unique,
  sender_id text,
  recipient_id text,
  message_text text,
  direction text not null default 'inbound',
  raw_payload jsonb,
  created_at timestamptz not null default now()
);

create index if not exists instagram_messages_sender_idx on public.instagram_messages(sender_id, created_at);
create index if not exists instagram_messages_recipient_idx on public.instagram_messages(recipient_id, created_at);

alter table public.instagram_conversations enable row level security;
alter table public.instagram_messages enable row level security;
grant select, insert, update, delete on public.instagram_conversations to service_role;
grant select, insert, update, delete on public.instagram_messages to service_role;
select pg_notify('pgrst','reload schema');

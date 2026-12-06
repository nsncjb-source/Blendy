-- Apply once in Supabase SQL Editor before enabling shared Community mode.
-- Auth providers must also be enabled in Supabase Authentication settings.
create table if not exists public.community_profiles (
  id uuid primary key references auth.users(id) on delete cascade,
  email text not null,
  display_name text not null default 'Member',
  title text not null default 'Member' check (title in ('Owner','Member')),
  is_verified boolean not null default false,
  badge_type text not null default 'none' check (badge_type in ('none','verified','admin')),
  created_at timestamptz not null default now()
);
alter table public.community_profiles add column if not exists is_verified boolean not null default false;
alter table public.community_profiles add column if not exists badge_type text not null default 'none' check (badge_type in ('none','verified','admin'));

create or replace function public.blendy_create_profile()
returns trigger language plpgsql security definer set search_path = '' as $$
begin
  insert into public.community_profiles(id,email,display_name,title)
  values (new.id, lower(trim(coalesce(new.email,''))),
    coalesce(nullif(trim(new.raw_user_meta_data->>'display_name'),''), split_part(lower(trim(coalesce(new.email,''))),'@',1)),
    case when lower(trim(coalesce(new.email,''))) = 'nsncjb@gmail.com' then 'Owner' else 'Member' end)
  on conflict (id) do update set
    email=excluded.email,
    title=case when excluded.email='nsncjb@gmail.com' then 'Owner' else 'Member' end;
  return new;
end $$;

drop trigger if exists blendy_auth_user_created on auth.users;
create trigger blendy_auth_user_created after insert or update of email on auth.users
for each row execute function public.blendy_create_profile();

-- Backfill users that existed before this migration was installed.
insert into public.community_profiles(id,email,display_name,title)
select u.id, lower(trim(coalesce(u.email,''))),
  coalesce(nullif(trim(u.raw_user_meta_data->>'display_name'),''), split_part(lower(trim(coalesce(u.email,''))),'@',1)),
  case when lower(trim(coalesce(u.email,'')))='nsncjb@gmail.com' then 'Owner' else 'Member' end
from auth.users u
on conflict(id) do update set email=excluded.email,
  title=case when excluded.email='nsncjb@gmail.com' then 'Owner' else 'Member' end;

alter table public.community_profiles enable row level security;
drop policy if exists "signed-in users can read profiles" on public.community_profiles;
create policy "signed-in users can read profiles" on public.community_profiles
  for select to authenticated using (true);
revoke update on public.community_profiles from authenticated;
grant select on public.community_profiles to authenticated;

create table if not exists public.community_messages (
  id uuid primary key default gen_random_uuid(),
  body text not null check (length(trim(body)) between 1 and 2000),
  created_by uuid not null references auth.users(id) default auth.uid(),
  display_name text not null default '', email text not null default '', title text not null default 'Member',
  badge_type text not null default 'none' check (badge_type in ('none','verified','admin')),
  created_at timestamptz not null default now()
);
alter table public.community_messages add column if not exists badge_type text not null default 'none' check (badge_type in ('none','verified','admin'));
create table if not exists public.community_items (
  id uuid primary key default gen_random_uuid(),
  item_title text not null check (length(trim(item_title)) between 1 and 100),
  body text not null check (length(trim(body)) between 1 and 4000),
  created_by uuid not null references auth.users(id) default auth.uid(),
  display_name text not null default '', email text not null default '', title text not null default 'Member',
  badge_type text not null default 'none' check (badge_type in ('none','verified','admin')),
  created_at timestamptz not null default now()
);
alter table public.community_items add column if not exists badge_type text not null default 'none' check (badge_type in ('none','verified','admin'));

create or replace function public.blendy_decorate_entry()
returns trigger language plpgsql security definer set search_path = '' as $$
declare p public.community_profiles%rowtype;
begin
  if auth.uid() is null then raise exception 'Sign in is required'; end if;
  select * into p from public.community_profiles where id=auth.uid();
  if not found then raise exception 'Community profile is missing'; end if;
  new.created_by := auth.uid();
  new.display_name := p.display_name;
  new.email := p.email;
  new.title := p.title;
  new.badge_type := p.badge_type;
  return new;
end $$;
drop trigger if exists blendy_message_metadata on public.community_messages;
create trigger blendy_message_metadata before insert on public.community_messages
for each row execute function public.blendy_decorate_entry();
drop trigger if exists blendy_item_metadata on public.community_items;
create trigger blendy_item_metadata before insert on public.community_items
for each row execute function public.blendy_decorate_entry();

alter table public.community_messages enable row level security;
alter table public.community_items enable row level security;
drop policy if exists "signed-in users read messages" on public.community_messages;
create policy "signed-in users read messages" on public.community_messages
  for select to authenticated using (true);
drop policy if exists "signed-in users send messages" on public.community_messages;
create policy "signed-in users send messages" on public.community_messages
  for insert to authenticated with check (auth.uid()=created_by);
drop policy if exists "signed-in users read items" on public.community_items;
create policy "signed-in users read items" on public.community_items
  for select to authenticated using (true);
drop policy if exists "signed-in users add items" on public.community_items;
create policy "signed-in users add items" on public.community_items
  for insert to authenticated with check (auth.uid()=created_by);
grant select,insert on public.community_messages, public.community_items to authenticated;

-- Enable Realtime for inserts. The launcher also polls REST so the feed still
-- updates if the Realtime websocket is temporarily unavailable.
do $$ begin
  alter publication supabase_realtime add table public.community_messages;
exception when duplicate_object then null; when undefined_object then null; end $$;
do $$ begin
  alter publication supabase_realtime add table public.community_items;
exception when duplicate_object then null; when undefined_object then null; end $$;

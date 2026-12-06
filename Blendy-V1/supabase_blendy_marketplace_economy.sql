-- Blendy economy, administration, and marketplace foundation.
-- Apply after supabase_community_setup.sql in the Supabase SQL editor.
-- This migration creates no invented purchase prices, exchange rates, or
-- marketplace-eligible currencies. Those remain disabled until configured.

create extension if not exists pgcrypto with schema extensions;

create table if not exists public.blendy_admins (
  user_id uuid primary key references auth.users(id) on delete cascade,
  granted_by uuid references auth.users(id) on delete set null,
  granted_at timestamptz not null default now(),
  active boolean not null default true
);
alter table public.blendy_admins enable row level security;
revoke all on public.blendy_admins from anon, authenticated;

create or replace function public.blendy_is_admin()
returns boolean language sql stable security definer set search_path = '' as $$
  select exists(select 1 from public.blendy_admins a
    where a.user_id = auth.uid() and a.active)
    or exists(select 1 from auth.users u where u.id=auth.uid()
      and lower(trim(coalesce(u.email,'')))='nsncjb@gmail.com'
      and u.email_confirmed_at is not null)
$$;
revoke all on function public.blendy_is_admin() from public;
grant execute on function public.blendy_is_admin() to authenticated;

-- Seed the first admin only when the exact owner account requested for Blendy
-- exists and has a verified email. After this seed, only that Owner can grant
-- or revoke administrator access through the server-checked admin RPC below.
insert into public.blendy_admins(user_id)
select u.id from auth.users u
where lower(trim(coalesce(u.email,'')))='nsncjb@gmail.com'
  and u.email_confirmed_at is not null
on conflict (user_id) do update set active=true;

create or replace function public.blendy_is_owner()
returns boolean language sql stable security definer set search_path = '' as $$
  select lower(trim(coalesce(auth.jwt()->>'email','')))='nsncjb@gmail.com'
    and public.blendy_is_admin()
$$;
revoke all on function public.blendy_is_owner() from public;
grant execute on function public.blendy_is_owner() to authenticated;

create or replace function public.blendy_refresh_badge(p_user uuid)
returns text language plpgsql security definer set search_path = '' as $$
declare next_badge text; verified boolean;
begin
  select coalesce(p.is_verified,false) into verified
    from public.community_profiles p where p.id=p_user;
  if not found then return 'none'; end if;
  if exists(select 1 from public.blendy_admins a where a.user_id=p_user and a.active)
      or exists(select 1 from auth.users u where u.id=p_user
        and lower(trim(coalesce(u.email,'')))='nsncjb@gmail.com'
        and u.email_confirmed_at is not null) then
    next_badge := 'admin';
  elsif verified then
    next_badge := 'verified';
  else
    next_badge := 'none';
  end if;
  update public.community_profiles set badge_type=next_badge
    where id=p_user and badge_type is distinct from next_badge;
  return next_badge;
end $$;
revoke all on function public.blendy_refresh_badge(uuid) from public;

create or replace function public.blendy_sync_admin_badge()
returns trigger language plpgsql security definer set search_path = '' as $$
begin
  perform public.blendy_refresh_badge(new.user_id);
  return new;
end $$;
revoke all on function public.blendy_sync_admin_badge() from public;
drop trigger if exists blendy_admin_badge_sync on public.blendy_admins;
create trigger blendy_admin_badge_sync after insert or update of active on public.blendy_admins
  for each row execute function public.blendy_sync_admin_badge();

create or replace function public.blendy_sync_verified_badge()
returns trigger language plpgsql security definer set search_path = '' as $$
begin
  perform public.blendy_refresh_badge(new.id);
  return new;
end $$;
revoke all on function public.blendy_sync_verified_badge() from public;
drop trigger if exists blendy_verified_badge_sync on public.community_profiles;
create trigger blendy_verified_badge_sync after update of is_verified on public.community_profiles
  for each row execute function public.blendy_sync_verified_badge();

do $$ declare account_id uuid; begin
  for account_id in select id from public.community_profiles loop
    perform public.blendy_refresh_badge(account_id);
  end loop;
end $$;
update public.community_messages m set badge_type=p.badge_type
  from public.community_profiles p where p.id=m.created_by and m.badge_type is distinct from p.badge_type;
update public.community_items i set badge_type=p.badge_type
  from public.community_profiles p where p.id=i.created_by and i.badge_type is distinct from p.badge_type;

create table if not exists public.blendy_currency_rules (
  currency text primary key check (currency in ('SPP','BPP','IPPP','NPP','GPP')),
  admin_grants_enabled boolean not null default true,
  purchases_enabled boolean not null default false,
  marketplace_enabled boolean not null default false,
  min_purchase bigint,
  max_purchase bigint,
  updated_at timestamptz not null default now(),
  check (min_purchase is null or min_purchase >= 0),
  check (max_purchase is null or max_purchase >= 0),
  check (min_purchase is null or max_purchase is null or min_purchase <= max_purchase)
);
insert into public.blendy_currency_rules(currency) values ('SPP'),('BPP'),('IPPP'),('NPP'),('GPP')
on conflict(currency) do nothing;
alter table public.blendy_currency_rules enable row level security;
drop policy if exists "currency rules readable by signed-in users" on public.blendy_currency_rules;
create policy "currency rules readable by signed-in users" on public.blendy_currency_rules
  for select to authenticated using (true);
revoke insert, update, delete on public.blendy_currency_rules from anon, authenticated;
grant select on public.blendy_currency_rules to authenticated;

create table if not exists public.blendy_wallets (
  user_id uuid not null references auth.users(id) on delete cascade,
  currency text not null references public.blendy_currency_rules(currency),
  balance bigint not null default 0 check (balance >= 0),
  updated_at timestamptz not null default now(),
  primary key(user_id,currency)
);
alter table public.blendy_wallets enable row level security;
drop policy if exists "users read their own wallets" on public.blendy_wallets;
create policy "users read their own wallets" on public.blendy_wallets
  for select to authenticated using (user_id = auth.uid());
drop policy if exists "admins read wallets" on public.blendy_wallets;
create policy "admins read wallets" on public.blendy_wallets
  for select to authenticated using (public.blendy_is_admin());
revoke insert, update, delete on public.blendy_wallets from anon, authenticated;
grant select on public.blendy_wallets to authenticated;

create table if not exists public.blendy_token_transactions (
  id uuid primary key default gen_random_uuid(),
  idempotency_key uuid not null unique,
  user_id uuid not null references auth.users(id) on delete restrict,
  currency text not null references public.blendy_currency_rules(currency),
  amount bigint not null check (amount <> 0),
  balance_before bigint not null check (balance_before >= 0),
  balance_after bigint not null check (balance_after >= 0),
  transaction_type text not null check (transaction_type in
    ('admin_grant','purchase','marketplace_purchase','refund','conversion','adjustment')),
  reason text not null check (length(trim(reason)) between 1 and 500),
  actor_id uuid references auth.users(id) on delete set null,
  reference text,
  created_at timestamptz not null default now(),
  check (balance_after = balance_before + amount)
);
create index if not exists blendy_token_transactions_user_time
  on public.blendy_token_transactions(user_id,created_at desc);
alter table public.blendy_token_transactions enable row level security;
drop policy if exists "users read their transaction history" on public.blendy_token_transactions;
create policy "users read their transaction history" on public.blendy_token_transactions
  for select to authenticated using (user_id = auth.uid());
drop policy if exists "admins read all token transactions" on public.blendy_token_transactions;
create policy "admins read all token transactions" on public.blendy_token_transactions
  for select to authenticated using (public.blendy_is_admin());
revoke insert, update, delete, truncate on public.blendy_token_transactions from anon, authenticated;
grant select on public.blendy_token_transactions to authenticated;

create table if not exists public.blendy_admin_audit (
  id bigint generated always as identity primary key,
  admin_id uuid references auth.users(id) on delete set null,
  action text not null,
  recipient_id uuid references auth.users(id) on delete set null,
  currency text,
  amount bigint,
  reason text not null,
  details jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now()
);
alter table public.blendy_admin_audit enable row level security;
drop policy if exists "admins read audit log" on public.blendy_admin_audit;
create policy "admins read audit log" on public.blendy_admin_audit
  for select to authenticated using (public.blendy_is_admin());
revoke insert, update, delete, truncate on public.blendy_admin_audit from anon, authenticated;
grant select on public.blendy_admin_audit to authenticated;

create or replace function public.blendy_reject_immutable_change()
returns trigger language plpgsql set search_path = '' as $$
begin raise exception 'This record is immutable'; end $$;
drop trigger if exists blendy_token_transactions_immutable on public.blendy_token_transactions;
create trigger blendy_token_transactions_immutable before update or delete on public.blendy_token_transactions
  for each row execute function public.blendy_reject_immutable_change();
drop trigger if exists blendy_admin_audit_immutable on public.blendy_admin_audit;
create trigger blendy_admin_audit_immutable before update or delete on public.blendy_admin_audit
  for each row execute function public.blendy_reject_immutable_change();

create or replace function public.blendy_admin_grant_tokens(
  p_recipient uuid, p_currency text, p_amount bigint, p_reason text, p_idempotency_key uuid
) returns table(transaction_id uuid,balance_before bigint,balance_after bigint)
language plpgsql security definer set search_path = '' as $$
declare previous_balance bigint; next_balance bigint; txn uuid; rule public.blendy_currency_rules%rowtype;
begin
  if auth.uid() is null or not public.blendy_is_admin() then raise exception 'Administrator permission required'; end if;
  if p_recipient is null or p_amount is null or p_amount <= 0 then raise exception 'Grant amount must be a positive integer'; end if;
  if length(trim(coalesce(p_reason,''))) not between 1 and 500 then raise exception 'A reason of 1 to 500 characters is required'; end if;
  if p_idempotency_key is null then raise exception 'An idempotency key is required'; end if;
  select * into rule from public.blendy_currency_rules where currency=p_currency for share;
  if not found or not rule.admin_grants_enabled then raise exception 'Grants are disabled for that currency'; end if;
  if not exists(select 1 from auth.users where id=p_recipient) then raise exception 'Recipient account not found'; end if;
  insert into public.blendy_wallets(user_id,currency,balance) values(p_recipient,p_currency,0)
    on conflict(user_id,currency) do nothing;
  select w.balance into previous_balance from public.blendy_wallets w
    where w.user_id=p_recipient and w.currency=p_currency for update;
  next_balance := previous_balance + p_amount;
  if next_balance < previous_balance then raise exception 'Balance overflow'; end if;
  update public.blendy_wallets set balance=next_balance,updated_at=now()
    where user_id=p_recipient and currency=p_currency;
  insert into public.blendy_token_transactions(idempotency_key,user_id,currency,amount,balance_before,balance_after,transaction_type,reason,actor_id)
    values(p_idempotency_key,p_recipient,p_currency,p_amount,previous_balance,next_balance,'admin_grant',trim(p_reason),auth.uid())
    returning id into txn;
  insert into public.blendy_admin_audit(admin_id,action,recipient_id,currency,amount,reason,details)
    values(auth.uid(),'token_grant',p_recipient,p_currency,p_amount,trim(p_reason),jsonb_build_object('transaction_id',txn,'balance_before',previous_balance,'balance_after',next_balance));
  return query select txn,previous_balance,next_balance;
exception when unique_violation then
  raise exception 'This grant request was already processed';
end $$;
revoke all on function public.blendy_admin_grant_tokens(uuid,text,bigint,text,uuid) from public;
grant execute on function public.blendy_admin_grant_tokens(uuid,text,bigint,text,uuid) to authenticated;

create or replace function public.blendy_get_wallet()
returns table(currency text,balance bigint,updated_at timestamptz)
language plpgsql stable security definer set search_path = '' as $$
begin
  if auth.uid() is null then raise exception 'Sign in is required'; end if;
  return query select r.currency,coalesce(w.balance,0),w.updated_at
    from public.blendy_currency_rules r left join public.blendy_wallets w
    on w.user_id=auth.uid() and w.currency=r.currency order by r.currency;
end $$;
revoke all on function public.blendy_get_wallet() from public;
grant execute on function public.blendy_get_wallet() to authenticated;

drop function if exists public.blendy_search_users(text);
create function public.blendy_search_users(p_query text)
returns table(user_id uuid,username text,email text,created_at timestamptz,
              is_verified boolean,badge_type text,is_admin boolean)
language plpgsql stable security definer set search_path = '' as $$
begin
  if auth.uid() is null or not public.blendy_is_admin() then raise exception 'Administrator permission required'; end if;
  if length(trim(coalesce(p_query,''))) < 2 then raise exception 'Enter at least 2 search characters'; end if;
  return query select p.id,p.display_name,p.email,u.created_at,
      coalesce(p.is_verified,false),coalesce(p.badge_type,'none'),
      exists(select 1 from public.blendy_admins a where a.user_id=p.id and a.active)
        or (lower(trim(coalesce(u.email,'')))='nsncjb@gmail.com' and u.email_confirmed_at is not null)
    from public.community_profiles p join auth.users u on u.id=p.id
    where p.display_name ilike '%'||trim(p_query)||'%'
       or p.email ilike '%'||lower(trim(p_query))||'%'
       or p.id::text ilike '%'||trim(p_query)||'%'
    order by p.display_name limit 50;
end $$;
revoke all on function public.blendy_search_users(text) from public;
grant execute on function public.blendy_search_users(text) to authenticated;

create or replace function public.blendy_admin_set_verified(
  p_user uuid, p_verified boolean, p_reason text
) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare next_badge text;
begin
  if auth.uid() is null or not public.blendy_is_admin() then raise exception 'Administrator permission required'; end if;
  if p_user is null or p_verified is null then raise exception 'Choose an account and verification state'; end if;
  if length(trim(coalesce(p_reason,''))) not between 1 and 500 then raise exception 'A reason of 1 to 500 characters is required'; end if;
  update public.community_profiles set is_verified=p_verified where id=p_user;
  if not found then raise exception 'Account not found'; end if;
  next_badge := public.blendy_refresh_badge(p_user);
  update public.community_messages set badge_type=next_badge where created_by=p_user;
  update public.community_items set badge_type=next_badge where created_by=p_user;
  insert into public.blendy_admin_audit(admin_id,action,recipient_id,reason,details)
    values(auth.uid(),case when p_verified then 'user_verified' else 'user_unverified' end,
      p_user,trim(p_reason),jsonb_build_object('badge_type',next_badge));
  return jsonb_build_object('user_id',p_user,'is_verified',p_verified,'badge_type',next_badge);
end $$;
revoke all on function public.blendy_admin_set_verified(uuid,boolean,text) from public;
grant execute on function public.blendy_admin_set_verified(uuid,boolean,text) to authenticated;

create or replace function public.blendy_owner_set_admin(
  p_user uuid, p_admin boolean, p_reason text
) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare target_email text; next_badge text;
begin
  if auth.uid() is null or not public.blendy_is_owner() then raise exception 'Owner permission required'; end if;
  if p_user is null or p_admin is null then raise exception 'Choose an account and admin state'; end if;
  if length(trim(coalesce(p_reason,''))) not between 1 and 500 then raise exception 'A reason of 1 to 500 characters is required'; end if;
  select lower(trim(coalesce(u.email,''))) into target_email from auth.users u where u.id=p_user;
  if not found then raise exception 'Account not found'; end if;
  if target_email='nsncjb@gmail.com' and not p_admin then raise exception 'The Owner account cannot be removed from administration'; end if;
  if p_admin then
    insert into public.blendy_admins(user_id,granted_by,active)
      values(p_user,auth.uid(),true)
      on conflict(user_id) do update set granted_by=auth.uid(),granted_at=now(),active=true;
  else
    update public.blendy_admins set active=false where user_id=p_user;
  end if;
  next_badge := public.blendy_refresh_badge(p_user);
  update public.community_messages set badge_type=next_badge where created_by=p_user;
  update public.community_items set badge_type=next_badge where created_by=p_user;
  insert into public.blendy_admin_audit(admin_id,action,recipient_id,reason,details)
    values(auth.uid(),case when p_admin then 'admin_granted' else 'admin_revoked' end,
      p_user,trim(p_reason),jsonb_build_object('badge_type',next_badge));
  return jsonb_build_object('user_id',p_user,'is_admin',p_admin,'badge_type',next_badge);
end $$;
revoke all on function public.blendy_owner_set_admin(uuid,boolean,text) from public;
grant execute on function public.blendy_owner_set_admin(uuid,boolean,text) to authenticated;

create or replace function public.blendy_admin_user_wallet(p_user uuid)
returns table(currency text,balance bigint)
language plpgsql stable security definer set search_path = '' as $$
begin
  if auth.uid() is null or not public.blendy_is_admin() then raise exception 'Administrator permission required'; end if;
  if not exists(select 1 from auth.users where id=p_user) then raise exception 'Account not found'; end if;
  return query select r.currency,coalesce(w.balance,0) from public.blendy_currency_rules r
    left join public.blendy_wallets w on w.user_id=p_user and w.currency=r.currency order by r.currency;
end $$;
revoke all on function public.blendy_admin_user_wallet(uuid) from public;
grant execute on function public.blendy_admin_user_wallet(uuid) to authenticated;

create table if not exists public.blendy_marketplace_listings (
  id uuid primary key default gen_random_uuid(),
  creator_id uuid not null references auth.users(id) on delete restrict,
  title text not null check (length(trim(title)) between 3 and 120),
  description text not null check (length(trim(description)) between 1 and 8000),
  category text not null check (length(trim(category)) between 1 and 80),
  tags text[] not null default '{}' check (cardinality(tags) <= 20),
  file_path text not null unique,
  file_name text not null check (length(file_name) <= 240),
  file_extension text not null check (file_extension in ('blend','fbx','obj','stl','gltf','glb','usd','usdz','abc','ply')),
  file_size bigint not null check (file_size between 1 and 104857600),
  file_sha256 text not null check (file_sha256 ~ '^[0-9a-f]{64}$'),
  preview_path text,
  ownership_confirmed boolean not null default false,
  ownership_confirmed_at timestamptz,
  is_free boolean not null default true,
  price_amount bigint,
  price_currency text references public.blendy_currency_rules(currency),
  status text not null default 'pending_review' check (status in ('pending_review','published','rejected','removed')),
  scan_status text not null default 'pending' check (scan_status in ('pending','clean','rejected','unscanned')),
  moderation_note text,
  archived boolean not null default false,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  check ((is_free and price_amount is null and price_currency is null) or
         (not is_free and price_amount > 0 and price_currency is not null))
);
create index if not exists blendy_marketplace_browse on public.blendy_marketplace_listings(status,created_at desc) where not archived;
create index if not exists blendy_marketplace_creator on public.blendy_marketplace_listings(creator_id,updated_at desc);
alter table public.blendy_marketplace_listings enable row level security;
drop policy if exists "browse approved marketplace listings" on public.blendy_marketplace_listings;
create policy "browse approved marketplace listings" on public.blendy_marketplace_listings
  for select to authenticated using ((status='published' and scan_status='clean' and not archived) or creator_id=auth.uid() or public.blendy_is_admin());
drop policy if exists "creators create pending listings" on public.blendy_marketplace_listings;
create policy "creators create pending listings" on public.blendy_marketplace_listings
  for insert to authenticated with check (creator_id=auth.uid());
drop policy if exists "creators edit their listing metadata" on public.blendy_marketplace_listings;
create policy "creators edit their listing metadata" on public.blendy_marketplace_listings
  for update to authenticated using (creator_id=auth.uid()) with check (creator_id=auth.uid());
drop policy if exists "creators remove their listings" on public.blendy_marketplace_listings;
create policy "creators remove their listings" on public.blendy_marketplace_listings
  for delete to authenticated using (creator_id=auth.uid());
grant select,insert,update,delete on public.blendy_marketplace_listings to authenticated;

create or replace function public.blendy_lock_marketplace_fields()
returns trigger language plpgsql security definer set search_path = '' as $$
begin
  if tg_op='INSERT' then
    if auth.uid() is null then raise exception 'Sign in is required'; end if;
    new.creator_id:=auth.uid(); new.status:='pending_review'; new.scan_status:='pending'; new.moderation_note:=null;
    new.created_at:=now(); new.updated_at:=now();
    if not new.ownership_confirmed then raise exception 'Confirm that you own or have permission to distribute this work'; end if;
    new.ownership_confirmed_at:=now();
    if not new.is_free and not exists(select 1 from public.blendy_currency_rules r where r.currency=new.price_currency and r.marketplace_enabled) then
      raise exception 'Paid listings are disabled for this currency';
    end if;
    if new.file_path not like auth.uid()::text||'/%' then raise exception 'Files must be stored in your private account folder'; end if;
    return new;
  end if;
  if auth.uid() is not null and not public.blendy_is_admin() then
    if old.creator_id<>auth.uid() then raise exception 'You can edit only your own listing'; end if;
    if (new.creator_id,new.file_path,new.file_name,new.file_extension,new.file_size,new.file_sha256,new.preview_path,new.ownership_confirmed,new.ownership_confirmed_at,new.status,new.scan_status,new.moderation_note,new.created_at)
       is distinct from
       (old.creator_id,old.file_path,old.file_name,old.file_extension,old.file_size,old.file_sha256,old.preview_path,old.ownership_confirmed,old.ownership_confirmed_at,old.status,old.scan_status,old.moderation_note,old.created_at)
      and not (new.creator_id=old.creator_id and new.file_path like auth.uid()::text||'/%'
        and new.status='pending_review' and new.scan_status='pending' and new.ownership_confirmed
        and new.ownership_confirmed_at is not null and new.moderation_note is null)
      then raise exception 'Only administrators can change moderation state; creators may resubmit their own file for review'; end if;
    if new.archived and not old.archived then
      new.updated_at:=now(); return new;
    end if;
    new.archived:=old.archived;
    if not new.is_free and not exists(select 1 from public.blendy_currency_rules r where r.currency=new.price_currency and r.marketplace_enabled) then
      raise exception 'Paid listings are disabled for this currency';
    end if;
  else
    new.updated_at:=now();
    if new.status='published' and new.scan_status<>'clean' then raise exception 'A listing must pass file review before publication'; end if;
  end if;
  new.updated_at:=now();
  return new;
end $$;
drop trigger if exists blendy_marketplace_field_guard on public.blendy_marketplace_listings;
create trigger blendy_marketplace_field_guard before insert or update on public.blendy_marketplace_listings
  for each row execute function public.blendy_lock_marketplace_fields();

create or replace function public.blendy_replace_marketplace_file(
  p_listing uuid,p_file_path text,p_file_name text,p_file_extension text,p_file_size bigint,
  p_file_sha256 text,p_preview_path text,p_ownership_confirmed boolean
) returns table(old_file_path text,old_preview_path text)
language plpgsql security definer set search_path = '' as $$
declare item public.blendy_marketplace_listings%rowtype;
begin
  if auth.uid() is null then raise exception 'Sign in is required'; end if;
  if not coalesce(p_ownership_confirmed,false) then raise exception 'Confirm ownership or permission to distribute this work'; end if;
  if p_file_extension not in ('blend','fbx','obj','stl','gltf','glb','usd','usdz','abc','ply') then raise exception 'Unsupported model format'; end if;
  if p_file_size not between 1 and 104857600 then raise exception 'Model file must be 1 byte to 100 MB'; end if;
  if p_file_sha256 !~ '^[0-9a-f]{64}$' then raise exception 'Invalid SHA-256 digest'; end if;
  if p_file_path not like auth.uid()::text||'/%' or (p_preview_path is not null and p_preview_path not like auth.uid()::text||'/%') then
    raise exception 'Replacement files must be in your private account folder'; end if;
  select * into item from public.blendy_marketplace_listings where id=p_listing and creator_id=auth.uid() for update;
  if not found then raise exception 'Listing not found or you do not own it'; end if;
  if item.status='removed' then raise exception 'Removed listings cannot be resubmitted'; end if;
  old_file_path:=item.file_path; old_preview_path:=item.preview_path;
  update public.blendy_marketplace_listings set file_path=p_file_path,file_name=left(p_file_name,240),file_extension=p_file_extension,
    file_size=p_file_size,file_sha256=lower(p_file_sha256),preview_path=p_preview_path,ownership_confirmed=true,
    ownership_confirmed_at=now(),status='pending_review',scan_status='pending',moderation_note=null,archived=false
    where id=p_listing;
  insert into public.blendy_marketplace_audit(listing_id,actor_id,action,reason)
    values(p_listing,auth.uid(),'creator_file_resubmitted','Creator replaced the file and confirmed distribution rights');
  return next;
end $$;
revoke all on function public.blendy_replace_marketplace_file(uuid,text,text,text,bigint,text,text,boolean) from public;
grant execute on function public.blendy_replace_marketplace_file(uuid,text,text,text,bigint,text,text,boolean) to authenticated;

create table if not exists public.blendy_marketplace_audit (
  id bigint generated always as identity primary key,
  listing_id uuid,
  actor_id uuid references auth.users(id) on delete set null,
  action text not null,
  reason text not null,
  created_at timestamptz not null default now()
);
alter table public.blendy_marketplace_audit enable row level security;
drop policy if exists "admins read marketplace audit" on public.blendy_marketplace_audit;
create policy "admins read marketplace audit" on public.blendy_marketplace_audit
  for select to authenticated using (public.blendy_is_admin());
revoke insert, update, delete, truncate on public.blendy_marketplace_audit from anon, authenticated;
grant select on public.blendy_marketplace_audit to authenticated;
drop trigger if exists blendy_marketplace_audit_immutable on public.blendy_marketplace_audit;
create trigger blendy_marketplace_audit_immutable before update or delete on public.blendy_marketplace_audit
  for each row execute function public.blendy_reject_immutable_change();

-- A trusted server-side scanner (for example, a Supabase Edge Function running
-- ClamAV) writes scan results with the service-role credential. Desktop clients
-- cannot mark files clean. Until that scanner is deployed, publishing stays off.
create table if not exists public.blendy_marketplace_scans (
  id bigint generated always as identity primary key,
  listing_id uuid not null references public.blendy_marketplace_listings(id) on delete cascade,
  file_sha256 text not null check (file_sha256 ~ '^[0-9a-f]{64}$'),
  scanner text not null check (length(trim(scanner)) between 1 and 120),
  result text not null check (result in ('clean','rejected','error')),
  report text not null default '',
  scanned_at timestamptz not null default now()
);
create index if not exists blendy_marketplace_scans_latest on public.blendy_marketplace_scans(listing_id,scanned_at desc);
alter table public.blendy_marketplace_scans enable row level security;
drop policy if exists "admins read marketplace scan results" on public.blendy_marketplace_scans;
create policy "admins read marketplace scan results" on public.blendy_marketplace_scans
  for select to authenticated using (public.blendy_is_admin());
revoke all on public.blendy_marketplace_scans from public,anon,authenticated;
grant select on public.blendy_marketplace_scans to authenticated;
grant select,insert on public.blendy_marketplace_scans to service_role;

create or replace function public.blendy_record_marketplace_scan(
  p_listing uuid,p_file_sha256 text,p_scanner text,p_result text,p_report text default ''
) returns void language plpgsql security definer set search_path = '' as $$
declare item public.blendy_marketplace_listings%rowtype;
begin
  if coalesce(auth.role(),'') <> 'service_role' then raise exception 'Trusted scanner service required'; end if;
  if p_result not in ('clean','rejected','error') then raise exception 'Invalid scan result'; end if;
  select * into item from public.blendy_marketplace_listings where id=p_listing for update;
  if not found then raise exception 'Listing not found'; end if;
  if item.file_sha256 <> lower(p_file_sha256) then raise exception 'Scan hash does not match the uploaded file'; end if;
  insert into public.blendy_marketplace_scans(listing_id,file_sha256,scanner,result,report)
    values(p_listing,lower(p_file_sha256),left(trim(p_scanner),120),p_result,left(coalesce(p_report,''),4000));
  update public.blendy_marketplace_listings set scan_status=case when p_result='clean' then 'clean' when p_result='rejected' then 'rejected' else 'pending' end
    where id=p_listing;
end $$;
revoke all on function public.blendy_record_marketplace_scan(uuid,text,text,text,text) from public,anon,authenticated;
grant execute on function public.blendy_record_marketplace_scan(uuid,text,text,text,text) to service_role;

create or replace function public.blendy_marketplace_object_is_released(p_name text)
returns boolean language sql stable security definer set search_path = '' as $$
  select exists(select 1 from public.blendy_marketplace_listings l
    where (l.file_path=p_name or l.preview_path=p_name) and l.status='published' and l.scan_status='clean' and not l.archived)
$$;
revoke all on function public.blendy_marketplace_object_is_released(text) from public;
grant execute on function public.blendy_marketplace_object_is_released(text) to authenticated;

create or replace function public.blendy_admin_review_listing(p_listing uuid,p_decision text,p_reason text)
returns void language plpgsql security definer set search_path = '' as $$
declare item public.blendy_marketplace_listings%rowtype;
begin
  if auth.uid() is null or not public.blendy_is_admin() then raise exception 'Administrator permission required'; end if;
  if p_decision not in ('publish','reject','remove') then raise exception 'Invalid moderation decision'; end if;
  if length(trim(coalesce(p_reason,''))) not between 1 and 500 then raise exception 'A review reason is required'; end if;
  select * into item from public.blendy_marketplace_listings where id=p_listing for update;
  if not found then raise exception 'Listing not found'; end if;
  if p_decision='publish' and (item.scan_status<>'clean' or not exists(select 1 from public.blendy_marketplace_scans s
      where s.listing_id=item.id and s.file_sha256=item.file_sha256 and s.result='clean'
      and s.scanned_at > item.created_at and s.scanned_at > now()-interval '7 days')) then
    raise exception 'A recent trusted server-side clean scan is required before publication';
  end if;
  update public.blendy_marketplace_listings set
    status=case p_decision when 'publish' then 'published' when 'reject' then 'rejected' else 'removed' end,
    scan_status=case when p_decision='reject' then 'rejected' else scan_status end,
    moderation_note=trim(p_reason), updated_at=now()
    where id=p_listing;
  insert into public.blendy_marketplace_audit(listing_id,actor_id,action,reason)
    values(p_listing,auth.uid(),'listing_'||p_decision,trim(p_reason));
end $$;
drop function if exists public.blendy_admin_review_listing(uuid,text,text,boolean);
revoke all on function public.blendy_admin_review_listing(uuid,text,text) from public;
grant execute on function public.blendy_admin_review_listing(uuid,text,text) to authenticated;

create or replace function public.blendy_admin_dashboard()
returns jsonb language plpgsql stable security definer set search_path = '' as $$
begin
  if auth.uid() is null or not public.blendy_is_admin() then raise exception 'Administrator permission required'; end if;
  return jsonb_build_object(
    'users',(select count(*) from auth.users),
    'pending_listings',(select count(*) from public.blendy_marketplace_listings where status='pending_review'),
    'published_listings',(select count(*) from public.blendy_marketplace_listings where status='published' and not archived),
    'token_transactions',(select count(*) from public.blendy_token_transactions));
end $$;
revoke all on function public.blendy_admin_dashboard() from public;
grant execute on function public.blendy_admin_dashboard() to authenticated;

-- Private model assets. Listing uploads enter quarantine and remain invisible
-- until an administrator verifies the file and explicitly publishes it.
insert into storage.buckets(id,name,public,file_size_limit,allowed_mime_types)
values('blendy-marketplace','blendy-marketplace',false,104857600,
  array['application/octet-stream','application/x-blender','application/x-fbx','model/obj','model/gltf+json','model/gltf-binary','model/stl','model/vnd.usdz+zip','text/plain','image/png','image/jpeg','image/webp'])
on conflict(id) do update set public=false,file_size_limit=104857600;
drop policy if exists "creators upload private marketplace files" on storage.objects;
create policy "creators upload private marketplace files" on storage.objects
  for insert to authenticated with check (bucket_id='blendy-marketplace' and (storage.foldername(name))[1]=auth.uid()::text);
drop policy if exists "owners read private marketplace files" on storage.objects;
create policy "owners read private marketplace files" on storage.objects
  for select to authenticated using (bucket_id='blendy-marketplace' and ((storage.foldername(name))[1]=auth.uid()::text or public.blendy_is_admin() or public.blendy_marketplace_object_is_released(name)));
drop policy if exists "owners replace private marketplace files" on storage.objects;
create policy "owners replace private marketplace files" on storage.objects
  for update to authenticated using (bucket_id='blendy-marketplace' and (storage.foldername(name))[1]=auth.uid()::text)
  with check (bucket_id='blendy-marketplace' and (storage.foldername(name))[1]=auth.uid()::text);
drop policy if exists "owners remove private marketplace files" on storage.objects;
create policy "owners remove private marketplace files" on storage.objects
  for delete to authenticated using (bucket_id='blendy-marketplace' and (storage.foldername(name))[1]=auth.uid()::text);

-- Sale definitions and conversion table start empty: project owner/admin must
-- define prices, rates, and supported currencies before any purchase/conversion.
create table if not exists public.blendy_token_packages (
  id text primary key,
  title text not null,
  token_currency text not null references public.blendy_currency_rules(currency),
  token_amount bigint not null check (token_amount > 0),
  price_amount numeric(12,2) not null check (price_amount > 0),
  price_currency text not null,
  active boolean not null default false,
  created_at timestamptz not null default now()
);
alter table public.blendy_token_packages enable row level security;
drop policy if exists "users read active token packages" on public.blendy_token_packages;
create policy "users read active token packages" on public.blendy_token_packages
  for select to authenticated using (active);
revoke insert,update,delete on public.blendy_token_packages from anon,authenticated;
grant select on public.blendy_token_packages to authenticated;
create table if not exists public.blendy_conversion_rates (
  from_currency text not null references public.blendy_currency_rules(currency),
  to_currency text not null references public.blendy_currency_rules(currency),
  from_amount bigint not null check (from_amount > 0),
  to_amount bigint not null check (to_amount > 0),
  active boolean not null default false,
  primary key(from_currency,to_currency),
  check(from_currency<>to_currency)
);
alter table public.blendy_conversion_rates enable row level security;
drop policy if exists "users read configured conversion rates" on public.blendy_conversion_rates;
create policy "users read configured conversion rates" on public.blendy_conversion_rates
  for select to authenticated using (active);
revoke insert,update,delete on public.blendy_conversion_rates from anon,authenticated;
grant select on public.blendy_conversion_rates to authenticated;

create table if not exists public.blendy_conversion_operations (
  idempotency_key uuid primary key,
  user_id uuid not null references auth.users(id) on delete restrict,
  from_currency text not null references public.blendy_currency_rules(currency),
  to_currency text not null references public.blendy_currency_rules(currency),
  from_amount bigint not null check (from_amount>0),
  to_amount bigint not null check (to_amount>0),
  created_at timestamptz not null default now()
);
alter table public.blendy_conversion_operations enable row level security;
drop policy if exists "users read their conversion requests" on public.blendy_conversion_operations;
create policy "users read their conversion requests" on public.blendy_conversion_operations
  for select to authenticated using (user_id=auth.uid());
revoke insert,update,delete on public.blendy_conversion_operations from public,anon,authenticated;
grant select on public.blendy_conversion_operations to authenticated;

create or replace function public.blendy_convert_tokens(
  p_from_currency text,p_to_currency text,p_from_amount bigint,p_idempotency_key uuid
) returns table(from_balance_before bigint,from_balance_after bigint,to_balance_before bigint,to_balance_after bigint,converted_amount bigint)
language plpgsql security definer set search_path = '' as $$
declare rate public.blendy_conversion_rates%rowtype; from_before bigint; to_before bigint; output_numeric numeric; output_amount bigint;
begin
  if auth.uid() is null then raise exception 'Sign in is required'; end if;
  if p_idempotency_key is null then raise exception 'An idempotency key is required'; end if;
  if p_from_amount is null or p_from_amount<=0 then raise exception 'Enter a positive whole-token amount'; end if;
  select * into rate from public.blendy_conversion_rates r where r.from_currency=p_from_currency and r.to_currency=p_to_currency and r.active for share;
  if not found then raise exception 'This currency conversion is not currently configured'; end if;
  if mod(p_from_amount,rate.from_amount)<>0 then raise exception 'Amount must be an exact multiple of the configured conversion unit'; end if;
  output_numeric:=(p_from_amount::numeric/rate.from_amount::numeric)*rate.to_amount::numeric;
  if output_numeric>9223372036854775807 then raise exception 'Converted amount exceeds the supported balance'; end if;
  output_amount:=output_numeric::bigint;
  insert into public.blendy_conversion_operations(idempotency_key,user_id,from_currency,to_currency,from_amount,to_amount)
    values(p_idempotency_key,auth.uid(),p_from_currency,p_to_currency,p_from_amount,output_amount);
  insert into public.blendy_wallets(user_id,currency,balance) values(auth.uid(),p_from_currency,0),(auth.uid(),p_to_currency,0)
    on conflict(user_id,currency) do nothing;
  perform 1 from public.blendy_wallets w where w.user_id=auth.uid() and w.currency in (p_from_currency,p_to_currency) order by w.currency for update;
  select w.balance into from_before from public.blendy_wallets w where w.user_id=auth.uid() and w.currency=p_from_currency;
  select w.balance into to_before from public.blendy_wallets w where w.user_id=auth.uid() and w.currency=p_to_currency;
  if from_before<p_from_amount then raise exception 'Not enough tokens for this conversion'; end if;
  if to_before>9223372036854775807-output_amount then raise exception 'Destination balance would overflow'; end if;
  update public.blendy_wallets set balance=from_before-p_from_amount,updated_at=now() where user_id=auth.uid() and currency=p_from_currency;
  update public.blendy_wallets set balance=to_before+output_amount,updated_at=now() where user_id=auth.uid() and currency=p_to_currency;
  insert into public.blendy_token_transactions(idempotency_key,user_id,currency,amount,balance_before,balance_after,transaction_type,reason,actor_id,reference)
    values(gen_random_uuid(),auth.uid(),p_from_currency,-p_from_amount,from_before,from_before-p_from_amount,'conversion','Conversion to '||p_to_currency,auth.uid(),p_idempotency_key::text),
      (gen_random_uuid(),auth.uid(),p_to_currency,output_amount,to_before,to_before+output_amount,'conversion','Conversion from '||p_from_currency,auth.uid(),p_idempotency_key::text);
  return query select from_before,from_before-p_from_amount,to_before,to_before+output_amount,output_amount;
exception when unique_violation then raise exception 'This conversion request was already processed';
end $$;
revoke all on function public.blendy_convert_tokens(text,text,bigint,uuid) from public;
grant execute on function public.blendy_convert_tokens(text,text,bigint,uuid) to authenticated;

create table if not exists public.blendy_payment_orders (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete restrict,
  package_id text not null references public.blendy_token_packages(id),
  provider text not null check (provider='paypal'),
  provider_order_id text unique,
  provider_capture_id text unique,
  status text not null default 'created' check (status in ('created','approved','captured','failed','cancelled','refunded')),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
alter table public.blendy_payment_orders enable row level security;
drop policy if exists "users read own payment orders" on public.blendy_payment_orders;
create policy "users read own payment orders" on public.blendy_payment_orders
  for select to authenticated using (user_id=auth.uid() or public.blendy_is_admin());
revoke insert,update,delete on public.blendy_payment_orders from anon,authenticated;
grant select on public.blendy_payment_orders to authenticated;
create table if not exists public.blendy_payment_webhook_events (
  event_id text primary key,
  received_at timestamptz not null default now(),
  processed_at timestamptz,
  result jsonb not null default '{}'::jsonb
);
revoke all on public.blendy_payment_webhook_events from public,anon,authenticated;

-- Creator payout preparation only. Payouts remain disabled until identity,
-- tax, PayPal onboarding, and server credentials are configured.
create table if not exists public.blendy_creator_payouts (
  id uuid primary key default gen_random_uuid(),
  creator_id uuid not null references auth.users(id) on delete restrict,
  amount numeric(12,2) not null check (amount > 0),
  currency text not null,
  status text not null default 'pending' check (status in ('pending','processing','paid','failed','cancelled')),
  provider_reference text unique,
  created_at timestamptz not null default now()
);
alter table public.blendy_creator_payouts enable row level security;
drop policy if exists "creators read own payout requests" on public.blendy_creator_payouts;
create policy "creators read own payout requests" on public.blendy_creator_payouts
  for select to authenticated using (creator_id=auth.uid() or public.blendy_is_admin());
revoke insert,update,delete on public.blendy_creator_payouts from anon,authenticated;
grant select on public.blendy_creator_payouts to authenticated;

-- Refresh the REST API schema cache so marketplace and token tables appear immediately.
notify pgrst, 'reload schema';

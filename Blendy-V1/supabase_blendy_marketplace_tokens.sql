-- Blendy token-based Marketplace checkout.
-- Apply after supabase_community_setup.sql and
-- supabase_blendy_marketplace_economy.sql in the Supabase SQL editor.
-- This moves existing Blendy tokens only; it does not charge real money.

create table if not exists public.blendy_marketplace_purchases (
  id uuid primary key default pg_catalog.gen_random_uuid(),
  listing_id uuid not null references public.blendy_marketplace_listings(id) on delete restrict,
  buyer_id uuid not null references auth.users(id) on delete restrict,
  seller_id uuid not null references auth.users(id) on delete restrict,
  currency text not null references public.blendy_currency_rules(currency),
  amount bigint not null check (amount > 0),
  idempotency_key uuid not null unique,
  buyer_transaction_id uuid not null references public.blendy_token_transactions(id) on delete restrict,
  seller_transaction_id uuid not null references public.blendy_token_transactions(id) on delete restrict,
  buyer_balance_before bigint not null check (buyer_balance_before >= 0),
  buyer_balance_after bigint not null check (buyer_balance_after >= 0),
  seller_balance_before bigint not null check (seller_balance_before >= 0),
  seller_balance_after bigint not null check (seller_balance_after >= 0),
  created_at timestamptz not null default now(),
  unique(listing_id,buyer_id),
  check (buyer_id <> seller_id),
  check (buyer_balance_after = buyer_balance_before - amount),
  check (seller_balance_after = seller_balance_before + amount)
);
create index if not exists blendy_marketplace_purchases_buyer_time
  on public.blendy_marketplace_purchases(buyer_id,created_at desc);
alter table public.blendy_marketplace_purchases enable row level security;
drop policy if exists "buyers read their marketplace purchases" on public.blendy_marketplace_purchases;
create policy "buyers read their marketplace purchases" on public.blendy_marketplace_purchases
  for select to authenticated using (buyer_id=auth.uid());
revoke all on public.blendy_marketplace_purchases from public,anon,authenticated;
grant select on public.blendy_marketplace_purchases to authenticated;
drop trigger if exists blendy_marketplace_purchases_immutable on public.blendy_marketplace_purchases;
create trigger blendy_marketplace_purchases_immutable before update or delete on public.blendy_marketplace_purchases
  for each row execute function public.blendy_reject_immutable_change();

-- Buyers can still see a listing they purchased if its creator later hides it.
drop policy if exists "browse approved marketplace listings" on public.blendy_marketplace_listings;
create policy "browse approved marketplace listings" on public.blendy_marketplace_listings
  for select to authenticated using (
    (status='published' and scan_status='clean' and not archived)
    or creator_id=auth.uid()
    or public.blendy_is_admin()
    or exists(select 1 from public.blendy_marketplace_purchases p
      where p.listing_id=blendy_marketplace_listings.id and p.buyer_id=auth.uid())
  );

create or replace function public.blendy_marketplace_purchase(p_listing uuid,p_idempotency_key uuid)
returns table(
  purchase_id uuid, listing_id uuid, amount bigint, currency text,
  buyer_balance_before bigint, buyer_balance_after bigint,
  seller_balance_before bigint, seller_balance_after bigint,
  already_purchased boolean
)
language plpgsql security definer set search_path = '' as $$
declare
  v_buyer uuid:=auth.uid();
  v_listing public.blendy_marketplace_listings%rowtype;
  v_rule public.blendy_currency_rules%rowtype;
  v_existing public.blendy_marketplace_purchases%rowtype;
  v_buyer_before bigint;
  v_buyer_after bigint;
  v_seller_before bigint;
  v_seller_after bigint;
  v_buyer_tx uuid;
  v_seller_tx uuid;
  v_buyer_tx_key uuid;
  v_seller_tx_key uuid;
  v_purchase_id uuid;
  v_reason text;
begin
  if v_buyer is null then raise exception 'Sign in is required'; end if;
  if p_listing is null or p_idempotency_key is null then raise exception 'A listing and purchase request key are required'; end if;

  -- Lock the listing first so simultaneous purchases by the same account
  -- cannot debit the wallet twice.
  select * into v_listing from public.blendy_marketplace_listings l
    where l.id=p_listing for update;
  if not found then raise exception 'Marketplace listing not found'; end if;

  select * into v_existing from public.blendy_marketplace_purchases p
    where p.idempotency_key=p_idempotency_key;
  if found then
    if v_existing.buyer_id<>v_buyer or v_existing.listing_id<>p_listing then
      raise exception 'Purchase request key was already used for another transaction';
    end if;
    return query select v_existing.id,v_existing.listing_id,v_existing.amount,v_existing.currency,
      v_existing.buyer_balance_before,v_existing.buyer_balance_after,
      v_existing.seller_balance_before,v_existing.seller_balance_after,true;
    return;
  end if;

  select * into v_existing from public.blendy_marketplace_purchases p
    where p.listing_id=p_listing and p.buyer_id=v_buyer;
  if found then
    return query select v_existing.id,v_existing.listing_id,v_existing.amount,v_existing.currency,
      v_existing.buyer_balance_before,v_existing.buyer_balance_after,
      v_existing.seller_balance_before,v_existing.seller_balance_after,true;
    return;
  end if;

  if v_listing.creator_id=v_buyer then raise exception 'You cannot buy your own listing'; end if;
  if v_listing.status<>'published' or v_listing.scan_status<>'clean' or v_listing.archived then
    raise exception 'Only published, clean, active listings can be purchased';
  end if;
  if v_listing.is_free or v_listing.price_amount is null or v_listing.price_amount<=0 or v_listing.price_currency is null then
    raise exception 'This listing does not have a valid token price';
  end if;
  select * into v_rule from public.blendy_currency_rules r
    where r.currency=v_listing.price_currency for share;
  if not found or not v_rule.marketplace_enabled then raise exception 'Marketplace purchases are disabled for this currency'; end if;
  if not exists(select 1 from auth.users u where u.id=v_listing.creator_id) then raise exception 'Creator account is unavailable'; end if;

  -- Create both wallets and lock them in stable user-id order to avoid
  -- deadlocks when two users buy from each other at the same time.
  insert into public.blendy_wallets(user_id,currency,balance)
    values (least(v_buyer,v_listing.creator_id),v_listing.price_currency,0),
           (greatest(v_buyer,v_listing.creator_id),v_listing.price_currency,0)
    on conflict(user_id,currency) do nothing;
  perform w.user_id from public.blendy_wallets w
    where w.currency=v_listing.price_currency and w.user_id in (v_buyer,v_listing.creator_id)
    order by w.user_id for update;
  select w.balance into v_buyer_before from public.blendy_wallets w
    where w.user_id=v_buyer and w.currency=v_listing.price_currency;
  select w.balance into v_seller_before from public.blendy_wallets w
    where w.user_id=v_listing.creator_id and w.currency=v_listing.price_currency;
  if v_buyer_before<v_listing.price_amount then raise exception 'Not enough % tokens for this purchase',v_listing.price_currency; end if;
  if v_seller_before::numeric+v_listing.price_amount::numeric>9223372036854775807 then
    raise exception 'Creator token balance is at its maximum';
  end if;
  v_buyer_after:=v_buyer_before-v_listing.price_amount;
  v_seller_after:=v_seller_before+v_listing.price_amount;
  update public.blendy_wallets set balance=v_buyer_after,updated_at=now()
    where user_id=v_buyer and currency=v_listing.price_currency;
  update public.blendy_wallets set balance=v_seller_after,updated_at=now()
    where user_id=v_listing.creator_id and currency=v_listing.price_currency;

  v_reason:=left('Marketplace purchase: '||trim(v_listing.title),500);
  v_buyer_tx_key:=pg_catalog.gen_random_uuid();
  v_seller_tx_key:=pg_catalog.gen_random_uuid();
  insert into public.blendy_token_transactions(
    idempotency_key,user_id,currency,amount,balance_before,balance_after,transaction_type,reason,actor_id,reference
  ) values (
    v_buyer_tx_key,v_buyer,v_listing.price_currency,-v_listing.price_amount,v_buyer_before,v_buyer_after,
    'marketplace_purchase',v_reason,v_buyer,p_listing::text
  ) returning id into v_buyer_tx;
  insert into public.blendy_token_transactions(
    idempotency_key,user_id,currency,amount,balance_before,balance_after,transaction_type,reason,actor_id,reference
  ) values (
    v_seller_tx_key,v_listing.creator_id,v_listing.price_currency,v_listing.price_amount,v_seller_before,v_seller_after,
    'marketplace_purchase','Marketplace sale: '||trim(v_listing.title),v_buyer,p_listing::text
  ) returning id into v_seller_tx;
  insert into public.blendy_marketplace_purchases(
    listing_id,buyer_id,seller_id,currency,amount,idempotency_key,
    buyer_transaction_id,seller_transaction_id,buyer_balance_before,buyer_balance_after,
    seller_balance_before,seller_balance_after
  ) values (
    p_listing,v_buyer,v_listing.creator_id,v_listing.price_currency,v_listing.price_amount,p_idempotency_key,
    v_buyer_tx,v_seller_tx,v_buyer_before,v_buyer_after,v_seller_before,v_seller_after
  ) returning id into v_purchase_id;
  return query select v_purchase_id,p_listing,v_listing.price_amount,v_listing.price_currency,
    v_buyer_before,v_buyer_after,v_seller_before,v_seller_after,false;
end $$;
revoke all on function public.blendy_marketplace_purchase(uuid,uuid) from public,anon;
grant execute on function public.blendy_marketplace_purchase(uuid,uuid) to authenticated;

-- Storage signing remains private. Free files need current publication, while
-- paid files additionally need a purchase by the signed-in account.
create or replace function public.blendy_marketplace_object_is_released(p_name text)
returns boolean language sql stable security definer set search_path = '' as $$
  select exists(select 1 from public.blendy_marketplace_listings l
    where l.preview_path=p_name and l.status='published' and l.scan_status='clean' and not l.archived)
  or exists(select 1 from public.blendy_marketplace_listings l
    where l.file_path=p_name and l.status='published' and l.scan_status='clean'
      and ((l.is_free and not l.archived) or exists(
        select 1 from public.blendy_marketplace_purchases p
        where p.listing_id=l.id and p.buyer_id=auth.uid()
      ))
  )
$$;
revoke all on function public.blendy_marketplace_object_is_released(text) from public;
grant execute on function public.blendy_marketplace_object_is_released(text) to authenticated;

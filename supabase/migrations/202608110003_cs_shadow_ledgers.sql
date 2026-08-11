begin;

create table public.cs_shadow_ledgers (
    ledger_name text primary key,
    strategy_version text not null references public.cs_strategy_versions(version),
    state jsonb not null,
    updated_at timestamptz not null default now()
);

alter table public.cs_shadow_ledgers enable row level security;
revoke all on table public.cs_shadow_ledgers from anon, authenticated;
grant select, insert, update, delete on table public.cs_shadow_ledgers to service_role;

commit;

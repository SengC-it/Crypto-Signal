begin;

create table if not exists public.cs_strategy_versions (
    version text primary key,
    config jsonb not null,
    backtest_metrics jsonb not null default '{}'::jsonb,
    status text not null default 'shadow'
        check (status in ('research', 'shadow', 'paused', 'retired')),
    created_at timestamptz not null default now()
);

create table if not exists public.cs_scan_runs (
    id bigint generated always as identity primary key,
    strategy_version text not null references public.cs_strategy_versions(version),
    started_at timestamptz not null,
    finished_at timestamptz,
    symbols_requested integer not null default 0 check (symbols_requested >= 0),
    symbols_scanned integer not null default 0 check (symbols_scanned >= 0),
    signals_seen integer not null default 0 check (signals_seen >= 0),
    status text not null check (status in ('running', 'completed', 'partial', 'failed')),
    errors jsonb not null default '[]'::jsonb,
    metrics jsonb not null default '{}'::jsonb
);

create table if not exists public.cs_signals (
    signal_key text primary key,
    strategy_version text not null references public.cs_strategy_versions(version),
    symbol text not null,
    direction text not null check (direction in ('LONG', 'SHORT')),
    signal_time timestamptz not null,
    observed_time timestamptz not null,
    score numeric not null,
    tier text not null check (tier in ('A', 'B', 'C', 'UNCALIBRATED')),
    reference_entry numeric not null,
    stop_price numeric not null,
    take_profit_price numeric not null,
    planned_loss numeric not null check (planned_loss >= 0),
    lifecycle_status text not null
        check (lifecycle_status in ('pending_entry', 'open', 'closed', 'suppressed', 'expired')),
    reason text not null,
    payload jsonb not null default '{}'::jsonb,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table if not exists public.cs_signal_events (
    id bigint generated always as identity primary key,
    signal_key text not null references public.cs_signals(signal_key) on delete cascade,
    event_type text not null,
    event_time timestamptz not null,
    payload jsonb not null default '{}'::jsonb,
    created_at timestamptz not null default now()
);

create table if not exists public.cs_paper_trades (
    signal_key text primary key references public.cs_signals(signal_key) on delete restrict,
    strategy_version text not null references public.cs_strategy_versions(version),
    symbol text not null,
    direction text not null check (direction in ('LONG', 'SHORT')),
    entry_time timestamptz not null,
    exit_time timestamptz,
    entry_price numeric not null,
    exit_price numeric,
    stop_price numeric not null,
    take_profit_price numeric not null,
    outcome text,
    net_pnl numeric,
    r_multiple numeric,
    fees numeric not null default 0,
    funding_pnl numeric not null default 0,
    slippage_cost numeric not null default 0,
    mfe_r numeric,
    mae_r numeric,
    bars_held integer not null default 0 check (bars_held >= 0),
    status text not null check (status in ('open', 'closed')),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table if not exists public.cs_email_outbox (
    id bigint generated always as identity primary key,
    idempotency_key text not null unique,
    signal_key text not null references public.cs_signals(signal_key) on delete restrict,
    strategy_version text not null references public.cs_strategy_versions(version),
    recipient text,
    subject text not null,
    payload jsonb not null,
    shadow boolean not null default true,
    status text not null default 'pending'
        check (status in ('pending', 'sending', 'sent', 'failed', 'cancelled')),
    attempt_count integer not null default 0 check (attempt_count >= 0),
    available_at timestamptz not null default now(),
    sent_at timestamptz,
    last_error text,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table if not exists public.cs_review_snapshots (
    id bigint generated always as identity primary key,
    strategy_version text not null references public.cs_strategy_versions(version),
    period_type text not null check (period_type in ('trade_window', 'weekly', 'monthly')),
    period_key text not null,
    trade_count integer not null check (trade_count >= 0),
    metrics jsonb not null,
    decision text not null check (decision in ('continue_shadow', 'pause_new_signals')),
    reasons jsonb not null default '[]'::jsonb,
    generated_at timestamptz not null default now(),
    unique (strategy_version, period_type, period_key)
);

create index if not exists cs_scan_runs_started_at_idx
    on public.cs_scan_runs (started_at desc);
create index if not exists cs_signals_time_idx
    on public.cs_signals (signal_time desc);
create index if not exists cs_signals_symbol_direction_idx
    on public.cs_signals (symbol, direction, signal_time desc);
create index if not exists cs_signal_events_signal_time_idx
    on public.cs_signal_events (signal_key, event_time);
create index if not exists cs_paper_trades_exit_time_idx
    on public.cs_paper_trades (exit_time desc);
create index if not exists cs_email_outbox_pending_idx
    on public.cs_email_outbox (status, available_at)
    where status in ('pending', 'failed');

alter table public.cs_strategy_versions enable row level security;
alter table public.cs_scan_runs enable row level security;
alter table public.cs_signals enable row level security;
alter table public.cs_signal_events enable row level security;
alter table public.cs_paper_trades enable row level security;
alter table public.cs_email_outbox enable row level security;
alter table public.cs_review_snapshots enable row level security;

revoke all on table public.cs_strategy_versions from anon, authenticated;
revoke all on table public.cs_scan_runs from anon, authenticated;
revoke all on table public.cs_signals from anon, authenticated;
revoke all on table public.cs_signal_events from anon, authenticated;
revoke all on table public.cs_paper_trades from anon, authenticated;
revoke all on table public.cs_email_outbox from anon, authenticated;
revoke all on table public.cs_review_snapshots from anon, authenticated;

grant select, insert, update, delete on table public.cs_strategy_versions to service_role;
grant select, insert, update, delete on table public.cs_scan_runs to service_role;
grant select, insert, update, delete on table public.cs_signals to service_role;
grant select, insert, update, delete on table public.cs_signal_events to service_role;
grant select, insert, update, delete on table public.cs_paper_trades to service_role;
grant select, insert, update, delete on table public.cs_email_outbox to service_role;
grant select, insert, update, delete on table public.cs_review_snapshots to service_role;
grant usage, select on all sequences in schema public to service_role;

commit;

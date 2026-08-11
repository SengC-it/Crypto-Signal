begin;

alter table public.cs_scan_runs
    add constraint cs_scan_runs_version_started_key
    unique (strategy_version, started_at);

alter table public.cs_signal_events
    add constraint cs_signal_events_dedupe_key
    unique (signal_key, event_type, event_time);

commit;

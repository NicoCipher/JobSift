-- Disposable rehearsal, NOT read or installed by application startup.
begin;
create table optional_ats_attempts (
 cohort bigint primary key check (cohort >= 0),
 provider text not null,
 board text not null,
 completed_at timestamptz,
 completed_inventory_run_id text unique,
 check ((completed_at is null) = (completed_inventory_run_id is null)),
 reserved_at timestamptz not null default clock_timestamp(),
 check ((provider='workable' and board in ('flosum','methods','lawnstarter','moneyfarm'))
     or (provider='breezy' and board in ('bitdeer','uvation','next-generation-inc','nationsbenefits')))
);
create index optional_ats_attempts_latest_board on optional_ats_attempts(provider,board,cohort desc);
revoke all on optional_ats_attempts from public;

create function reserve_optional_ats_attempt(p_cohort bigint,p_core jsonb,p_workable boolean,p_breezy boolean)
returns table(provider text,board text) language plpgsql volatile set search_path='' as $reserve$
declare
 v_provider text;
 v_board text;
begin
 if p_cohort is null or p_cohort<0 or not (coalesce(p_workable,false) or coalesce(p_breezy,false))
  or not coalesce(p_core @> jsonb_build_object('cohort',p_cohort,'marked_completed',true,'fan_in_status','success','hpe_deferred',false),false)
 then return; end if;
 -- Optional provider lock only. It does not serialize core inventory writes.
 perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('jobsift:optional-ats-reservation:v1',0));
 if not exists(select from public.inventory_refresh_schedule_state
  where schedule_key='hourly-live-inventory' and last_completed_cohort=p_cohort)
   or exists(select from public.optional_ats_attempts a where a.cohort>=p_cohort)
 then return; end if;
 with allowed(src,slug,fallback_order) as (values
   ('workable','flosum',1),('workable','lawnstarter',1),('workable','methods',1),('workable','moneyfarm',1),
   ('breezy','bitdeer',2),('breezy','nationsbenefits',2),('breezy','next-generation-inc',2),('breezy','uvation',2)),
 latest as (
   select x.src,x.slug,x.fallback_order,
      (select max(a.cohort) from public.optional_ats_attempts a where a.provider=x.src and a.board=x.slug) as last_board
   from allowed x where (x.src='workable' and p_workable) or (x.src='breezy' and p_breezy)),
 ranked as (select *,max(last_board) over(partition by src) as last_provider from latest)
 select src,slug into v_provider,v_board from ranked
 order by last_provider nulls first,fallback_order,last_board nulls first,slug limit 1;
 if v_provider is null then return; end if;
 insert into public.optional_ats_attempts(cohort,provider,board) values(p_cohort,v_provider,v_board);
 return query select v_provider,v_board;
end
$reserve$;
revoke all on function reserve_optional_ats_attempt(bigint,jsonb,boolean,boolean) from public;

-- Distinguish an attempted board from durable normalized inventory evidence.
-- A successful empty observation may complete, but that is not delivery.
create function complete_optional_ats_attempt(p_cohort bigint,p_inventory_run text)
returns boolean language plpgsql volatile set search_path='' as $complete$
declare
 v_attempt public.optional_ats_attempts%rowtype;
 v_updated integer;
begin
 if p_inventory_run is null or length(p_inventory_run)>100 then return false; end if;
 select * into v_attempt from public.optional_ats_attempts where cohort=p_cohort for update;
 if not found then return false; end if;
 if v_attempt.completed_inventory_run_id is not null then
  return v_attempt.completed_inventory_run_id=p_inventory_run;
 end if;
 if not exists(
  select from public.inventory_runs r
   join public.inventory_target_observations o on o.run_id=r.run_id
  where r.run_id=p_inventory_run and r.status='success' and r.completed_at is not null
   and r.plan_id ~ ('^'||v_attempt.provider||'-canary-'||p_cohort||'-[0-9a-f]{16}$')
   and o.source=v_attempt.provider and o.status='success'
   and o.target_identity=(v_attempt.provider||':'||v_attempt.board)
   and not exists(select from public.inventory_target_observations other
      where other.run_id=r.run_id and other.target_identity<>o.target_identity)
 ) then return false; end if;
 update public.optional_ats_attempts set completed_at=clock_timestamp(),completed_inventory_run_id=p_inventory_run
  where cohort=p_cohort and completed_at is null;
 get diagnostics v_updated=row_count;
 return v_updated=1;
end
$complete$;
revoke all on function complete_optional_ats_attempt(bigint,text) from public;
commit;

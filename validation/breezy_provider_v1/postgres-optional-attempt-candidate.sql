-- Disposable rehearsal, NOT read or installed by application startup.
begin;
create table optional_ats_attempts (
 cohort bigint primary key check (cohort >= 0),
 provider text not null,
 board text not null,
 completed_at timestamptz,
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
commit;

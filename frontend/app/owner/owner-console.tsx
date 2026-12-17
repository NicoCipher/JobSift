"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import type { ownerOverview, OwnerRunStage } from "@/lib/owner-overview";
import styles from "./owner.module.css";

type Overview = ReturnType<typeof ownerOverview> & { stages: OwnerRunStage[] };
const statusLabel: Record<string,string> = {
  success:"Step finished", failure:"Needs attention", timed_out:"Timed out", cancelled:"Cancelled",
  skipped:"Skipped", queued:"Queued", pending:"Pending", waiting:"Waiting", in_progress:"In progress",
  unverified:"Not verified", action_required:"Action needed",
};
const stamp = (value: string) => new Intl.DateTimeFormat("en-NG",{
  dateStyle:"medium", timeStyle:"short", timeZone:"Africa/Lagos",
}).format(new Date(value));

export function OwnerConsole() {
  const [overview,setOverview]=useState<Overview|null>(null);
  const [pending,setPending]=useState(true);
  const [error,setError]=useState(false);
  const load=useCallback(async(signal?:AbortSignal)=>{
    try {
      const r=await fetch("/api/owner/overview",{ cache:"no-store",signal });
      if(!r.ok) throw new Error("Could not load");
      const payload=await r.json() as {data:Overview};
      if(!signal?.aborted) {setOverview(payload.data);setError(false);}
    } catch {
      if(!signal?.aborted) {setError(true);setOverview(null);}
    } finally {if(!signal?.aborted) setPending(false);}
  },[]);
  useEffect(()=>{
    const controller=new AbortController();
    void Promise.resolve().then(() => {
      if (!controller.signal.aborted) return load(controller.signal);
    });
    return ()=>controller.abort();
  },[load]);
  const run=overview?.latestRun;
  const trouble=overview?.stages.find((step)=>["failure","timed_out","action_required"].includes(step.state));
  return <>
    <header className={styles.header}>
      <div>
        <p className={styles.eyebrow}><span aria-hidden="true" /> JOBSIFT / PRIVATE</p>
        <h1>Owner console</h1>
        <p>See your clients, understand what ran, and find what needs your attention.</p>
      </div>
      <button type="button" disabled={pending} onClick={()=>{setPending(true);setError(false);void load();}} className={styles.refresh}>
        {pending?"Checking…":"Refresh view"}
      </button>
    </header>
    <nav className={styles.tabs} aria-label="Owner console sections">
      <a href="#clients">Clients</a><a href="#runs">Runs</a><a href="#resources">Resources</a>
    </nav>
    {error && <div className={styles.notice} role="alert">Couldn’t load private status. Try Refresh view. Nothing was started or changed.</div>}
    <section id="clients" aria-labelledby="clients-heading" className={styles.section}>
      <div className={styles.sectionHead}><div><p className={styles.eyebrow}>DELIVERY DESTINATIONS</p><h2 id="clients-heading">Clients</h2></div>
        <Link className={styles.link} href="/clients/new">Add a client</Link></div>
      {overview?.observedAt && <p className={styles.asOf}>Reported at {stamp(overview.observedAt)} Lagos time</p>}
      {overview && !overview.complete && <p className={styles.notice}>The latest client status isn’t fully verified. The last available results may be incomplete.</p>}
      {overview && overview.clients.length>0 ? <ul className={styles.clients}>
        {overview.clients.map((client,i)=><li className={styles.client} key={i}>
          <div className={styles.clientHeader}><div><h3>{client.name}</h3><p>{client.destination}</p></div>
            <span className={styles.chip}>{client.status ?? "Status unverified"}</span></div>
          <dl className={styles.figures}>
            <div><dt>Reported delivered</dt><dd>{client.delivered === null?"—":client.delivered}</dd></div>
            <div><dt>Daily limit</dt><dd>{client.dailyLimit === null?"—":client.dailyLimit}</dd></div>
            <div><dt>Sheet</dt><dd>{client.sheetReady?"Ready":"Not verified"}</dd></div>
          </dl>
          {client.recoveryRequired && <p className={styles.notice}>A previous delivery needs review before retrying.</p>}
        </li>)}
      </ul>:<p className={styles.empty}>{pending?"Checking for verified client status…":overview?.complete?"No registered clients were reported.":"No verified client snapshot available."}</p>}
    </section>
    <section id="runs" aria-labelledby="runs-heading" className={styles.section}>
      <div className={styles.sectionHead}><div><p className={styles.eyebrow}>LATEST INVENTORY RUN</p><h2 id="runs-heading">Runs</h2></div>
        {run && <a href={run.url} className={styles.link} target="_blank" rel="noreferrer">GitHub details</a>}</div>
      {run ? <>
        <p className={styles.asOf}>{run.origin} · Run #{run.number} · {run.state==="success"?"Workflow finished":statusLabel[run.state]}{run.observedAt?` · ${stamp(run.observedAt)}`:""}</p>
        <p className={styles.notice}>{trouble?`First stage needing attention: ${trouble.label}.`:"Workflow status alone doesn’t confirm new Sheet rows."}</p>
        <ol className={styles.stages}>
          {overview?.stages.map((step)=><li key={step.label}>
            <div><h3>{step.label}</h3><p>{step.explanation}</p></div>
            <span className={styles.chip} data-state={step.state}>{statusLabel[step.state]??"Not verified"}</span>
          </li>)}
          <li><div><h3>New rows on the Sheet</h3><p>A confirmed delivery receipt is required before showing a count.</p></div>
            <span className={styles.chip}>Not verified</span></li>
        </ol>
      </>:<p className={styles.empty}>{pending?"Checking run status…":"No verified recent inventory run available."}</p>}
    </section>
    <section id="resources" aria-labelledby="resources-heading" className={styles.section}>
      <p className={styles.eyebrow}>USAGE & ACCESS</p><h2 id="resources-heading">Resources</h2>
      <p className={styles.empty}>Database usage is not connected to this view. It never queries the database or wakes it up.</p>
    </section>
    <footer className={styles.footer}>Read-only overview. <Link href="/operations">Open existing private controls</Link></footer>
  </>;
}

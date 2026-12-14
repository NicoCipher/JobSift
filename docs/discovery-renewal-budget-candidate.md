# Discovery renewal budget candidate

This is a default-off runtime port of the protection criteria in #156, not an
activation, scheduler, or measurement of spare live budget. No CLI, environment
setting, workflow, or live producer supplies the in-process evidence object.

The existing selector still owns all ranking, coordinate and reviewed authority
checks. Without a complete, usable reservation the original candidate list wins.
The opt-in path reads the same queues and the complete previously active proof
set from a consistent database snapshot. Current and future windows must state
unused budget and worst-case finish **after durable health recording**, with
strictly positive duration and no overlap. Every still-fresh admitted board
must have an exact current or future slot before hard expiry. Inside the legacy
six-hour guard it must stay current. The code does not infer scheduling
opportunities from cron or infer provider success from any reservation.

Only separately identified, deferrable, strictly overdue recovery choices may
be exchanged for eligible first checks. Unknown or potentially productive old
rows, current protected rows, routine/retry work and the pre-existing first
checks all retain their places in the batch. The opt-in lane gives protected
current work precedence, preserves relative order within remaining groups and
defers the newest portion of the explicitly deferrable old work. It does not
score productivity from expiry or guess which old boards can wait. The proposed
lane uses the same fully unused current budget, at most 300 total logical
checks, and at most 15 first checks including existing baseline first checks.
These are not HTTP request counts. Normal admission, evidence age, and
authorization are unchanged.

Do not wire live until a serialized owner can supply genuine current unused
capacity, evidence-backed reserved future slots, ownership of explicitly
deferrable work, and a measured full serial completion bound including retries
and writes. The archived #197/#198 end-of-run reports prove none of those
inputs prospectively. There is no permission to run another slot or to add
new boards based on this candidate.

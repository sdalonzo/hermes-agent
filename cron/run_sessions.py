"""The canonical cron execution-to-session join.

A fire's run session is admitted by the profile scheduler under ``cron:<job>:<execution>``
(``persistence.authority.bindings.cron_request_id``), and the owner records that request id on the
session's admission row when the run is submitted — so ``session_admissions`` holds the durable
execution-to-session link, written once at session creation.

Resolve it by that exact key. Rebuilding it by scanning a job's newest run sessions and matching
their ``cron_execution_id`` finds nothing as soon as the run leaves the window, while the execution
ledger it is being read against keeps its last 1000 terminal attempts.

Nothing here writes: the link is the scheduler's, and a run session whose row the reader cannot see
(an unknown execution, a script-only fire, a session since deleted, a pre-unified run) resolves to
``None`` rather than to a guess.
"""
from __future__ import annotations

from typing import Optional

from persistence.authority.bindings import cron_request_id
from persistence.authority.vocabulary import CRON_PRINCIPAL_ID


def run_session_id(store, job_id: str, execution_id: str) -> Optional[str]:
    """The id of the one session this fire ran, else ``None``.

    *store* is a store handle (``open_persistence``) or the assembled handle that forwards to one.
    ``None`` means the fire has not exactly one session: no admission carries its key, or more than
    one session claims it — an ambiguous key is refused, never guessed. A run that compressed
    continues in a child session; the admission names the run's FIRST session, the same identity
    ``list_cron_job_runs`` reports, so a caller that wants the live tip walks the lineage.
    """
    request_id = cron_request_id(str(job_id), str(execution_id))
    targets = {row.target_session_id for row in
               store.admissions.match(principal_id=CRON_PRINCIPAL_ID, request_id=request_id)}
    return targets.pop() if len(targets) == 1 else None

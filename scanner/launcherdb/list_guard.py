"""Refuses a check whose server list is far shorter than usual.

On 18 Dec 2026 Steam cut a DayZ list reply at 9,998 servers (just under the point we
treated as cut off), the list was taken as complete, and the API showed 1,750 servers
instead of ~8,000 until the next check. A list this short is almost always a listing
fault, not servers vanishing, so the check is failed before anything is written: the
API keeps the previous check's data. If it keeps happening (RUN_LIMIT refused checks in
a row), the drop is accepted as real.
"""
from __future__ import annotations

import logging
import statistics

log = logging.getLogger(__name__)

SHORT_SHARE = 0.6     # refuse a list under 60% of the recent usual
MIN_USUAL = 500       # too few servers to judge below this
HISTORY = 6           # recent good runs of the same kind to compare with
RUN_LIMIT = 3         # after this many refused checks in a row, accept the new size
ERROR_PREFIX = "list incomplete"


class IncompleteList(Exception):
    pass


def usual(cur, kind: str) -> int | None:
    cur.execute("""SELECT servers_listed FROM scan_runs
                   WHERE kind = %s AND error IS NULL AND servers_listed IS NOT NULL
                     AND started_at > now() - interval '3 days'
                   ORDER BY started_at DESC LIMIT %s""", (kind, HISTORY))
    rows = [r[0] for r in cur.fetchall()]
    return int(statistics.median(rows)) if len(rows) >= 3 else None


def refused_in_a_row(cur, kind: str) -> int:
    cur.execute("""SELECT error FROM scan_runs WHERE kind = %s AND finished_at IS NOT NULL
                   ORDER BY started_at DESC LIMIT %s""", (kind, RUN_LIMIT))
    n = 0
    for (err,) in cur.fetchall():
        if not (err or "").startswith(ERROR_PREFIX):
            break
        n += 1
    return n


def check(conn, kind: str, listed: int) -> None:
    """Raises IncompleteList if `listed` is far below the usual for this kind of run."""
    with conn.cursor() as cur:
        u = usual(cur, kind)
        if u is None or u < MIN_USUAL or listed >= u * SHORT_SHARE:
            return
        if refused_in_a_row(cur, kind) >= RUN_LIMIT:
            log.warning("List of %d is short against the usual %d, but %d checks in a row were "
                        "refused; accepting it as real", listed, u, RUN_LIMIT)
            return
    raise IncompleteList(f"{ERROR_PREFIX}: {listed} servers listed, usually {u}; "
                         "nothing written, the API keeps the previous check")

"""Refuses a check whose server list is far shorter than usual.

On 18 Dec 2026 Steam cut a DayZ list reply at 9,998 servers (just under the point we
treated as cut off), the list was taken as complete, and the API showed 1,750 servers
instead of ~8,000 until the next check. A list this short is almost always a listing
fault, not servers vanishing, so the check is failed before anything is written: the
API keeps the previous check's data. If it keeps happening (RUN_LIMIT or more refused checks
in a row, over at least MIN_REFUSED_HOURS), the drop is accepted as real. The hours matter for
games checked every 30 minutes, where three checks pass in an hour.
"""
from __future__ import annotations

import logging
import statistics

log = logging.getLogger(__name__)

SHORT_SHARE = 0.6     # refuse a list under 60% of the recent usual
MIN_USUAL = 500       # too few servers to judge below this
HISTORY = 6           # recent good runs of the same kind to compare with
RUN_LIMIT = 3         # after this many refused checks in a row ...
MIN_REFUSED_HOURS = 4 # ... over at least this long, accept the new size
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


def refused_in_a_row(cur, kind: str) -> tuple[int, float]:
    """How many of the latest checks in a row were refused, and hours since the first of them."""
    cur.execute("""SELECT error, extract(epoch FROM now() - started_at)::float / 3600 FROM scan_runs
                   WHERE kind = %s AND finished_at IS NOT NULL
                   ORDER BY started_at DESC LIMIT 100""", (kind,))
    n, hours = 0, 0.0
    for err, age in cur.fetchall():
        if not (err or "").startswith(ERROR_PREFIX):
            break
        n, hours = n + 1, age
    return n, hours


def check(conn, kind: str, listed: int) -> None:
    """Raises IncompleteList if `listed` is far below the usual for this kind of run."""
    with conn.cursor() as cur:
        u = usual(cur, kind)
        if u is None or u < MIN_USUAL or listed >= u * SHORT_SHARE:
            return
        n, hours = refused_in_a_row(cur, kind)
        if n >= RUN_LIMIT and hours >= MIN_REFUSED_HOURS:
            log.warning("List of %d is short against the usual %d, but %d checks in a row were "
                        "refused; accepting it as real", listed, u, n)
            return
    raise IncompleteList(f"{ERROR_PREFIX}: {listed} servers listed, usually {u}; "
                         "nothing written, the API keeps the previous check")

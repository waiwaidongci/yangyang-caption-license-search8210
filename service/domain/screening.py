"""Screening lists: two-version ballots matched against at most ten licensed copies.

A screening list is built from one authorized title search. The search contributes
at most ``MAX_CANDIDATES`` licensed caption revisions together with their title
relevance score. Each ballot names two candidate copies (a first and a second
choice). Matching maximizes the number of fulfilled ballots; ties are resolved by
the total title relevance of the assigned copies and finally by stable identifiers.

Later ballots ("make-up tickets") never disturb an existing allocation: matching is
restarted with the prior assignments frozen and only the still-open copies on the
table. Authorization withdrawal disables copies that nobody has claimed yet, while a
copy claimed first keeps its place in the running order.
"""
from collections import deque

from . import catalog, retrieval, rights

MAX_CANDIDATES = 10
# One unit of flow is always worth more than any achievable relevance total, so the
# minimum-cost flow prizes cardinality before relevance.
CARDINALITY_WEIGHT = 10 ** 9
# Scores are rounded to six decimals; scale them into deterministic integer costs.
SCORE_SCALE = 10 ** 6


DDL = (
    """CREATE TABLE IF NOT EXISTS screening_list(
        list_id TEXT PRIMARY KEY, query TEXT NOT NULL, locale_chain TEXT NOT NULL,
        region TEXT NOT NULL, purpose TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS screening_candidate(
        list_id TEXT NOT NULL REFERENCES screening_list(list_id),
        position INTEGER NOT NULL, asset TEXT NOT NULL, revision INTEGER NOT NULL,
        score REAL NOT NULL, title TEXT NOT NULL, grant_id TEXT NOT NULL,
        grant_version INTEGER NOT NULL, disabled INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(list_id,position)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS screening_candidate_asset
       ON screening_candidate(list_id,asset)""",
    """CREATE TABLE IF NOT EXISTS screening_ticket(
        list_id TEXT NOT NULL REFERENCES screening_list(list_id),
        ticket_id TEXT NOT NULL,
        first_choice INTEGER, second_choice INTEGER,
        state TEXT NOT NULL, assigned_position INTEGER, rejected_reason TEXT,
        PRIMARY KEY(list_id,ticket_id),
        FOREIGN KEY(list_id,first_choice) REFERENCES screening_candidate(list_id,position),
        FOREIGN KEY(list_id,second_choice) REFERENCES screening_candidate(list_id,position),
        FOREIGN KEY(list_id,assigned_position) REFERENCES screening_candidate(list_id,position)
    )""",
    """CREATE TABLE IF NOT EXISTS screening_claim(
        list_id TEXT NOT NULL, ticket_id TEXT NOT NULL,
        position INTEGER NOT NULL, claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(list_id,ticket_id),
        FOREIGN KEY(list_id,ticket_id) REFERENCES screening_ticket(list_id,ticket_id),
        FOREIGN KEY(list_id,position) REFERENCES screening_candidate(list_id,position)
    )""",
)


def scaled_cost(score):
    # Lower cost wins: spend the cardinality weight, then recover relevance points.
    return CARDINALITY_WEIGHT - int(round(score * SCORE_SCALE))


class _MinCostFlow:
    def __init__(self, size):
        self.graph = [[] for _ in range(size)]

    def add_edge(self, tail, head, capacity, cost):
        forward = [head, len(self.graph[head]), capacity, cost]
        backward = [tail, len(self.graph[tail]), 0, -cost]
        self.graph[tail].append(forward)
        self.graph[head].append(backward)
        return forward

    def min_flow(self, source, sink):
        """SPFA shortest augmenting paths until no more flow can be sent."""
        while True:
            distance = [None] * len(self.graph)
            previous = [None] * len(self.graph)
            distance[source] = 0
            queue = deque([source])
            queued = [False] * len(self.graph)
            queued[source] = True
            while queue:
                node = queue.popleft()
                queued[node] = False
                for edge in self.graph[node]:
                    head, _, capacity, cost = edge
                    if capacity <= 0:
                        continue
                    candidate = distance[node] + cost
                    if distance[head] is None or candidate < distance[head]:
                        distance[head] = candidate
                        previous[head] = (node, edge)
                        if not queued[head]:
                            queue.append(head)
                            queued[head] = True
            if previous[sink] is None:
                return
            node = sink
            while node != source:
                tail, edge = previous[node]
                edge[2] -= 1
                self.graph[node][edge[1]][2] += 1
                node = tail


def assign_ballots(edges, open_positions):
    """Maximum-cardinality, then maximum-relevance, bipartite assignment.

    ``edges`` maps a ballot id to a list of ``(position, score)`` choices.
    ``open_positions`` is the set of copies still available. The result maps each
    assigned ballot to one position. Deterministic ordering keeps equal-score
    solutions reproducible.
    """
    tickets = sorted(edges)
    positions = sorted(set(open_positions))
    if not tickets or not positions:
        return {}
    ticket_index = {ticket: i for i, ticket in enumerate(tickets)}
    position_index = {position: i for i, position in enumerate(positions)}
    source = 0
    first_asset = 1 + len(tickets)
    sink = first_asset + len(positions)
    flow = _MinCostFlow(sink + 1)
    for i in range(len(tickets)):
        flow.add_edge(source, 1 + i, 1, 0)
    for i in range(len(positions)):
        flow.add_edge(first_asset + i, sink, 1, 0)

    score_for = {ticket: dict(choices) for ticket, choices in edges.items()}
    choice_edges = []
    for ticket in tickets:
        for position in sorted(p for p in score_for[ticket] if p in position_index):
            forward = flow.add_edge(
                ticket_index[ticket] + 1,
                first_asset + position_index[position], 1,
                scaled_cost(score_for[ticket][position]),
            )
            choice_edges.append((ticket, position, forward))

    flow.min_flow(source, sink)
    assignments = {}
    for ticket, position, forward in choice_edges:
        if forward[2] == 0:  # Forward capacity was consumed by one unit of flow.
            assignments[ticket] = position
    return assignments


def _require_list(db, list_id):
    record = db.execute("SELECT * FROM screening_list WHERE list_id=?", (list_id,)).fetchone()
    if record is None:
        raise ValueError("Screening list is unknown")
    return record


def _candidate_map(db, list_id):
    return {row["position"]: row for row in db.execute(
        "SELECT * FROM screening_candidate WHERE list_id=? ORDER BY position", (list_id,))}


def create_list(db, data):
    list_id = catalog.text(data["list_id"])
    if db.execute("SELECT 1 FROM screening_list WHERE list_id=?", (list_id,)).fetchone():
        raise ValueError("Screening list already exists")
    request = retrieval.Request.parse(data)
    # The screening shortlist is fixed at ten licensed copies per title batch.
    result = retrieval.search(db, dict(data, limit=MAX_CANDIDATES))
    db.execute(
        "INSERT INTO screening_list(list_id,query,locale_chain,region,purpose,start,end)"
        " VALUES(?,?,?,?,?,?,?)",
        (list_id, request.query, ",".join(request.title_locales), request.region,
         request.purpose, str(request.start), str(request.end)),
    )
    candidates = []
    for position, match in enumerate(result["matches"], 1):
        permission = match["permission"]
        candidates.append((
            list_id, position, match["asset"], match["revision"], match["score"],
            match["evidence"]["title"], permission["grant_id"], permission["version"],
        ))
    db.executemany(
        "INSERT INTO screening_candidate"
        "(list_id,position,asset,revision,score,title,grant_id,grant_version)"
        " VALUES(?,?,?,?,?,?,?,?)",
        candidates,
    )
    return {"list_id": list_id, "candidate_count": len(candidates),
            "assets": [row[2] for row in candidates], "search_status": result["status"]}


def _parse_choice(candidates, asset):
    asset = catalog.text(asset)
    row = next((row for row in candidates.values() if row["asset"] == asset), None)
    if row is None:
        raise ValueError("Ballot choice is not a candidate on this list")
    if row["disabled"]:
        raise ValueError("Ballot choice was withdrawn from circulation")
    return row["position"]


def submit_tickets(db, data):
    list_id = catalog.text(data["list_id"])
    _require_list(db, list_id)
    raw_tickets = data["tickets"]
    if not isinstance(raw_tickets, list) or not 1 <= len(raw_tickets) <= 200:
        raise ValueError("Provide 1–200 ballots")
    candidates = _candidate_map(db, list_id)
    known = {row["ticket_id"] for row in db.execute(
        "SELECT ticket_id FROM screening_ticket WHERE list_id=?", (list_id,))}

    accepted, rejected, edges, registered = [], [], {}, set(known)
    for entry in raw_tickets:
        ticket_id = catalog.text(entry["ticket_id"])
        if ticket_id in registered:
            rejected.append({"ticket_id": ticket_id, "reason": "duplicate_ticket"})
            continue
        try:
            choices = entry["choices"]
            if not isinstance(choices, list) or len(choices) != 2:
                raise ValueError("Each ballot needs exactly two choices")
            first = _parse_choice(candidates, choices[0])
            second = _parse_choice(candidates, choices[1])
            if first == second:
                raise ValueError("Ballot choices must be distinct copies")
        except (ValueError, KeyError, TypeError) as exc:
            # Rejected ballots stay out of the keyed table so a corrected retry can add them.
            rejected.append({"ticket_id": ticket_id, "reason": str(exc)})
            continue
        registered.add(ticket_id)
        accepted.append((list_id, ticket_id, first, second, "queued", None, None))
        edges[ticket_id] = [(first, candidates[first]["score"]),
                            (second, candidates[second]["score"])]

    db.executemany(
        "INSERT INTO screening_ticket"
        "(list_id,ticket_id,first_choice,second_choice,state,assigned_position,rejected_reason)"
        " VALUES(?,?,?,?,?,?,?)",
        accepted,
    )

    # Freeze every prior assignment: only enabled copies without an owner stay open.
    occupied = {row["assigned_position"] for row in db.execute(
        "SELECT assigned_position FROM screening_ticket WHERE list_id=? "
        "AND assigned_position IS NOT NULL", (list_id,))}
    open_positions = {row["position"] for row in candidates.values()
                      if not row["disabled"]} - occupied
    assignments = assign_ballots(edges, open_positions)

    arranged, unarranged = [], []
    for ticket_id in edges:
        if ticket_id in assignments:
            position = assignments[ticket_id]
            db.execute(
                "UPDATE screening_ticket SET state='matched',assigned_position=? "
                "WHERE list_id=? AND ticket_id=?", (position, list_id, ticket_id))
            arranged.append({"ticket_id": ticket_id, "position": position,
                             "asset": candidates[position]["asset"]})
        else:
            db.execute(
                "UPDATE screening_ticket SET state='unmatched' WHERE list_id=? AND ticket_id=?",
                (list_id, ticket_id))
            unarranged.append({"ticket_id": ticket_id, "reason": "no_open_copy"})
    unarranged.extend(rejected)

    return {"list_id": list_id, "received": len(raw_tickets),
            "newly_arranged": arranged, "unarranged": unarranged,
            "open_copies": sorted(open_positions - set(assignments.values())),
            "claimed_total": db.execute(
                "SELECT count(*) FROM screening_claim WHERE list_id=?", (list_id,)).fetchone()[0]}


def _running_order(db, list_id):
    """Enabled copies in the fixed viewing order: relevance, then stable position."""
    return list(db.execute(
        "SELECT * FROM screening_candidate WHERE list_id=? AND disabled=0 "
        "ORDER BY score DESC, position", (list_id,)))


def _next_copy(db, list_id, position):
    order = _running_order(db, list_id)
    for index, row in enumerate(order):
        if row["position"] == position and index + 1 < len(order):
            following = order[index + 1]
            return {"position": following["position"], "asset": following["asset"],
                    "score": following["score"]}
    return None


def claim_ticket(db, data):
    list_id = catalog.text(data["list_id"])
    ticket_id = catalog.text(data["ticket_id"])
    _require_list(db, list_id)
    ticket = db.execute(
        "SELECT * FROM screening_ticket WHERE list_id=? AND ticket_id=?",
        (list_id, ticket_id)).fetchone()
    if ticket is None:
        raise ValueError("Ballot is unknown")

    existing = db.execute(
        "SELECT * FROM screening_claim WHERE list_id=? AND ticket_id=?",
        (list_id, ticket_id)).fetchone()
    if existing is not None:
        candidate = db.execute(
            "SELECT * FROM screening_candidate WHERE list_id=? AND position=?",
            (list_id, existing["position"])).fetchone()
        return _claim_payload(db, list_id, ticket_id, candidate, "claimed", True)

    if ticket["state"] in {"unmatched", "skipped"}:
        return {"list_id": list_id, "ticket_id": ticket_id, "status": ticket["state"],
                "reason": ticket["rejected_reason"] or "no_arranged_copy",
                "asset": None, "next_copy": None}
    if ticket["state"] != "matched":
        raise ValueError("Ballot is not waiting for a copy")

    position = ticket["assigned_position"]
    candidate = db.execute(
        "SELECT * FROM screening_candidate WHERE list_id=? AND position=?",
        (list_id, position)).fetchone()
    if candidate["disabled"]:
        # Withdrawal reached the copy first: the lead skips this ballot.
        db.execute(
            "UPDATE screening_ticket SET state='skipped',rejected_reason='copy_withdrawn' "
            "WHERE list_id=? AND ticket_id=?", (list_id, ticket_id))
        return {"list_id": list_id, "ticket_id": ticket_id, "status": "skipped",
                "reason": "copy_withdrawn", "asset": candidate["asset"], "next_copy": None}

    db.execute(
        "INSERT INTO screening_claim(list_id,ticket_id,position) VALUES(?,?,?)",
        (list_id, ticket_id, position))
    db.execute(
        "UPDATE screening_ticket SET state='claimed' WHERE list_id=? AND ticket_id=?",
        (list_id, ticket_id))
    return _claim_payload(db, list_id, ticket_id, candidate, "claimed", False)


def _claim_payload(db, list_id, ticket_id, candidate, status, replayed_claim):
    return {"list_id": list_id, "ticket_id": ticket_id, "status": status,
            "asset": candidate["asset"], "revision": candidate["revision"],
            "position": candidate["position"], "replayed": replayed_claim,
            "next_copy": _next_copy(db, list_id, candidate["position"])}


def withdraw_grant(db, grant_id, expected_version):
    """Disable unclaimed screening copies backed by the withdrawn permission version.

    This runs inside the same transaction as the permission revocation, so the grant
    already has a newer revoked row; the check confirms the quoted version existed.
    """
    record = rights.current(db, grant_id)
    if record is None or record.version < expected_version or not record.revoked:
        raise ValueError("Active permission version does not match")
    disabled, held = [], []
    for row in db.execute(
            "SELECT * FROM screening_candidate WHERE grant_id=? AND grant_version=? AND disabled=0",
            (grant_id, expected_version)):
        owner = db.execute(
            "SELECT 1 FROM screening_claim WHERE list_id=? AND position=?",
            (row["list_id"], row["position"])).fetchone()
        if owner:
            # Claimed first: keep its place in the order, only note the stale grant.
            held.append({"list_id": row["list_id"], "position": row["position"],
                         "asset": row["asset"]})
            continue
        db.execute(
            "UPDATE screening_candidate SET disabled=1 WHERE list_id=? AND position=?",
            (row["list_id"], row["position"]))
        disabled.append({"list_id": row["list_id"], "position": row["position"],
                         "asset": row["asset"]})
        db.execute(
            "UPDATE screening_ticket SET state='skipped',rejected_reason='copy_withdrawn' "
            "WHERE list_id=? AND assigned_position=? AND state='matched'",
            (row["list_id"], row["position"]))
    return {"grant_id": grant_id, "version": expected_version,
            "disabled_copies": disabled, "claimed_copies_held": held}


def read_list(db, data):
    list_id = catalog.text(data["list_id"])
    record = _require_list(db, list_id)
    candidates = [dict(row) for row in db.execute(
        "SELECT position,asset,revision,score,title,grant_id,grant_version,disabled "
        "FROM screening_candidate WHERE list_id=? ORDER BY position", (list_id,))]
    tickets = [dict(row) for row in db.execute(
        "SELECT ticket_id,first_choice,second_choice,state,assigned_position,rejected_reason "
        "FROM screening_ticket WHERE list_id=? ORDER BY ticket_id", (list_id,))]

    claimed_positions = {row["position"] for row in db.execute(
        "SELECT position FROM screening_claim WHERE list_id=?", (list_id,))}
    latest_grants = {row["grant_id"]: row["version"] for row in db.execute(
        "SELECT grant_id,max(version) AS version FROM permission GROUP BY grant_id")}
    revoked = {row["grant_id"] for row in db.execute(
        "SELECT DISTINCT grant_id FROM permission WHERE revoked=1")}

    for candidate in candidates:
        candidate["claimed"] = candidate["position"] in claimed_positions
        candidate["permission_valid"] = (
            not candidate["disabled"]
            and latest_grants.get(candidate["grant_id"]) == candidate["grant_version"]
            and candidate["grant_id"] not in revoked)

    unarranged = [
        {"ticket_id": row["ticket_id"],
         "reason": row["rejected_reason"] or ("not_satisfied" if row["state"] == "unmatched"
                                              else row["state"])}
        for row in tickets if row["state"] in {"rejected", "unmatched", "skipped"}
    ]
    running = [{"position": row["position"], "asset": row["asset"], "score": row["score"]}
               for row in _running_order(db, list_id)]
    return {"list_id": list_id, "query": record["query"], "region": record["region"],
            "purpose": record["purpose"],
            "window": {"start": record["start"], "end": record["end"]},
            "candidates": candidates, "tickets": tickets, "unarranged": unarranged,
            "running_order": running,
            "arranged_count": sum(1 for row in tickets if row["state"] in {"matched", "claimed"})}

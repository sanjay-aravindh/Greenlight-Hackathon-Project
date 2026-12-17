"""SQLite storage for runs.

Tables:
  runs        one row per run: status, approval state, totals (cost, tokens, steps, time)
  steps       every event of the run, in order. Model calls carry their tokens and cost
              in their own columns, so SUM over steps gives the run total and
              GROUP BY agent gives the cost of each agent.
  tool_calls  every tool call: tool, arguments, ok/error, duration, output preview
  results     the outcome: findings, verified diff, test report, review, attempts

Each method opens its own short connection, so the API thread and the run
threads can use one Store safely.
"""

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id            TEXT PRIMARY KEY,
    case_id       TEXT,
    project       TEXT NOT NULL,
    status        TEXT NOT NULL,       -- running | fix_ready | escalated | nothing_to_fix | error
    reason        TEXT DEFAULT '',
    model         TEXT DEFAULT '',
    approval      TEXT,                -- NULL | pending | approved | rejected
    approval_note TEXT DEFAULT '',
    pr_url        TEXT DEFAULT '',
    pr_mode       TEXT DEFAULT '',     -- github | mock
    pr_body       TEXT DEFAULT '',
    pr_error      TEXT DEFAULT '',
    created_at    TEXT NOT NULL,
    finished_at   TEXT,
    cost_usd      REAL DEFAULT 0,
    input_tokens  INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    steps         INTEGER DEFAULT 0,
    duration_s    REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS steps (
    run_id        TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    seq           INTEGER NOT NULL,
    t             REAL,
    kind          TEXT NOT NULL,
    agent         TEXT,
    input_tokens  INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cost_usd      REAL DEFAULT 0,
    data          TEXT NOT NULL,       -- the full event as JSON
    PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS tool_calls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    agent       TEXT,
    tool        TEXT NOT NULL,
    args        TEXT,
    ok          INTEGER NOT NULL,
    error       TEXT DEFAULT '',
    duration_s  REAL,
    output      TEXT
);
CREATE TABLE IF NOT EXISTS results (
    run_id        TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    status        TEXT NOT NULL,
    reason        TEXT,
    findings      TEXT,
    diff          TEXT,
    investigation TEXT,
    attempts      TEXT,
    test_report   TEXT,
    review        TEXT,
    baseline      TEXT
);
"""

JSON_RESULT_FIELDS = ("investigation", "attempts", "test_report", "review", "baseline")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path):
        self.path = str(path)
        self._write_lock = threading.Lock()  # one writer at a time; sqlite also locks
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            # Databases made before the PR columns existed get them added.
            have = {row["name"] for row in db.execute("PRAGMA table_info(runs)")}
            for column in ("pr_mode", "pr_body", "pr_error"):
                if column not in have:
                    db.execute(f"ALTER TABLE runs ADD COLUMN {column} TEXT DEFAULT ''")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
            db.commit()
        finally:
            db.close()

    def _write(self, sql: str, params=()) -> int:
        """Run one statement; returns the number of rows changed."""
        with self._write_lock, self._connect() as db:
            return db.execute(sql, params).rowcount

    # ------------------------------------------------------------ writing

    def create_run(self, project: str, case_id: str | None = None, model: str = "") -> str:
        run_id = uuid.uuid4().hex[:12]
        self._write("INSERT INTO runs (id, case_id, project, status, model, created_at) "
                    "VALUES (?, ?, ?, 'running', ?, ?)", (run_id, case_id, project, model, _now()))
        return run_id

    def next_seq(self, run_id: str) -> int:
        with self._connect() as db:
            row = db.execute("SELECT COALESCE(MAX(seq), 0) FROM steps WHERE run_id = ?", (run_id,)).fetchone()
        return row[0] + 1

    def add_event(self, run_id: str, event: dict) -> None:
        """Store one event from the run (RunContext.emit) as a step."""
        cost = (event.get("input_tokens", 0), event.get("output_tokens", 0), event.get("cost_usd", 0.0)) \
            if event["kind"] == "model_call" else (0, 0, 0.0)
        with self._write_lock, self._connect() as db:
            db.execute("INSERT INTO steps (run_id, seq, t, kind, agent, input_tokens, output_tokens, cost_usd, data) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (run_id, event["seq"], event.get("t"), event["kind"], event.get("agent"), *cost,
                        json.dumps(event, default=str)))
            if event["kind"] == "tool_call":
                db.execute("INSERT INTO tool_calls (run_id, seq, agent, tool, args, ok, error, duration_s, output) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (run_id, event["seq"], event.get("agent"), event["tool"],
                            json.dumps(event.get("args"), default=str), int(event["ok"]),
                            event.get("error", ""), event.get("duration_s"),
                            json.dumps(event.get("output"), default=str)))

    def add_note(self, run_id: str, kind: str, **data) -> dict:
        """An event added after the run itself, such as a human decision."""
        event = {"seq": self.next_seq(run_id), "t": None, "kind": kind, "agent": "human", **data}
        self.add_event(run_id, event)
        return event

    def finish_run(self, run_id: str, result) -> None:
        """Save a loop.RunResult."""
        approval = "pending" if result.status == "fix_ready" else None
        with self._write_lock, self._connect() as db:
            db.execute("UPDATE runs SET status=?, reason=?, model=?, approval=?, finished_at=?, cost_usd=?, "
                       "input_tokens=?, output_tokens=?, steps=?, duration_s=? WHERE id=?",
                       (result.status, result.reason, result.model, approval, _now(), result.cost_usd,
                        result.input_tokens, result.output_tokens, result.steps, result.duration_s, run_id))
            db.execute("INSERT OR REPLACE INTO results (run_id, status, reason, findings, diff, investigation, "
                       "attempts, test_report, review, baseline) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (run_id, result.status, result.reason, result.findings, result.diff,
                        *(json.dumps(getattr(result, f), default=str) for f in JSON_RESULT_FIELDS)))

    def fail_run(self, run_id: str, reason: str) -> None:
        """The run crashed outside the loop's own error handling."""
        self._write("UPDATE runs SET status='error', reason=?, finished_at=? WHERE id=?", (reason, _now(), run_id))

    def set_approval(self, run_id: str, approval: str, note: str = "") -> bool:
        """Approve or reject a run waiting for a human. Returns False if it was not waiting."""
        changed = self._write("UPDATE runs SET approval=?, approval_note=? "
                              "WHERE id=? AND status='fix_ready' AND approval='pending'", (approval, note, run_id))
        return changed == 1

    def set_pr(self, run_id: str, url: str, mode: str, body: str) -> None:
        self._write("UPDATE runs SET pr_url=?, pr_mode=?, pr_body=?, pr_error='' WHERE id=?",
                    (url, mode, body, run_id))

    def set_pr_error(self, run_id: str, error: str) -> None:
        self._write("UPDATE runs SET pr_error=? WHERE id=?", (error, run_id))

    def reset(self) -> None:
        with self._write_lock, self._connect() as db:
            for table in ("tool_calls", "steps", "results", "runs"):
                db.execute(f"DELETE FROM {table}")

    def mark_interrupted(self) -> None:
        """Runs left 'running' by a previous server process can never finish."""
        self._write("UPDATE runs SET status='error', reason='interrupted: the server stopped during the run', "
                    "finished_at=? WHERE status='running'", (_now(),))

    # ------------------------------------------------------------ reading

    def get_run(self, run_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                return None
            run = dict(row)
            res = db.execute("SELECT * FROM results WHERE run_id=?", (run_id,)).fetchone()
            run["result"] = None
            if res is not None:
                run["result"] = {k: (json.loads(res[k]) if k in JSON_RESULT_FIELDS else res[k])
                                 for k in res.keys() if k != "run_id"}
        return run

    def list_runs(self, limit: int = 50) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM runs ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def events(self, run_id: str, after: int = 0) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("SELECT data FROM steps WHERE run_id=? AND seq>? ORDER BY seq",
                              (run_id, after)).fetchall()
        return [json.loads(r["data"]) for r in rows]

    def steps(self, run_id: str) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("SELECT seq, t, kind, agent, input_tokens, output_tokens, cost_usd "
                              "FROM steps WHERE run_id=? ORDER BY seq", (run_id,)).fetchall()
        return [dict(r) for r in rows]

    def tool_calls(self, run_id: str) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM tool_calls WHERE run_id=? ORDER BY seq", (run_id,)).fetchall()
        calls = []
        for r in rows:
            call = dict(r)
            call["args"], call["output"] = json.loads(call["args"]), json.loads(call["output"])
            call["ok"] = bool(call["ok"])
            calls.append(call)
        return calls

    def cost_by_agent(self, run_id: str) -> dict:
        with self._connect() as db:
            rows = db.execute("SELECT agent, SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens, "
                              "SUM(cost_usd) AS cost_usd, COUNT(*) AS calls FROM steps "
                              "WHERE run_id=? AND kind='model_call' GROUP BY agent", (run_id,)).fetchall()
        return {r["agent"]: {k: r[k] for k in ("input_tokens", "output_tokens", "cost_usd", "calls")} for r in rows}

    def active_run(self) -> str | None:
        with self._connect() as db:
            row = db.execute("SELECT id FROM runs WHERE status='running' LIMIT 1").fetchone()
        return row["id"] if row else None

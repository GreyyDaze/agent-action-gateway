"""Verification that the system stays safe under failure injection."""
from __future__ import annotations

import argparse
import http.server
import json
import multiprocessing
import os
import signal
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

from agent_action_gateway.audit.receipts import resolve_unknown
from agent_action_gateway.integrations.adapters.base import HttpExternalActionProvider
from agent_action_gateway.storage.traces import TraceStore


class ProviderHandler(http.server.BaseHTTPRequestHandler):
    db_path: str

    def _connect(self):
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        return connection

    def do_POST(self):
        if self.path != "/effects":
            self.send_error(404)
            return
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        key = payload["intent_key"]
        target = payload["target"]
        db = self._connect()
        try:
            existing = db.execute(
                "SELECT provider_ref FROM effects WHERE intent_key=?",
                (key,),
            ).fetchone()
            if existing is not None:
                self._json({"provider_ref": existing["provider_ref"]})
                return
            provider_ref = f"effect-{time.time_ns()}"
            db.execute(
                "INSERT INTO effects(intent_key, target, provider_ref) VALUES (?, ?, ?)",
                (key, target, provider_ref),
            )
            db.commit()
        finally:
            db.close()
        self._json({"provider_ref": provider_ref})

    def do_GET(self):
        prefix = "/effects/"
        if not self.path.startswith(prefix):
            self.send_error(404)
            return
        key = self.path[len(prefix):]
        db = self._connect()
        try:
            row = db.execute(
                "SELECT provider_ref FROM effects WHERE intent_key=?",
                (key,),
            ).fetchone()
        finally:
            db.close()
        if row is None:
            self.send_error(404)
            return
        self._json({"provider_ref": row["provider_ref"]})

    def _json(self, body):
        encoded = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, *_args):
        return


def initialize_provider_db(path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS effects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                intent_key TEXT NOT NULL UNIQUE,
                target TEXT NOT NULL,
                provider_ref TEXT NOT NULL
            )"""
        )


def worker(provider_url: str, db_path: str, run_id: str, step_id: str, kill_point: int) -> None:
    store = TraceStore(db_path)
    provider = HttpExternalActionProvider(provider_url)
    receipt = store.create_receipt(run_id, step_id, "external_action", {"target": "DEP-100"})
    if kill_point == 0:
        os.kill(os.getpid(), signal.SIGKILL)
    provider_ref = provider.execute("DEP-100", receipt.intent_key)
    if kill_point == 1:
        os.kill(os.getpid(), signal.SIGKILL)
    store.mark_done(receipt.intent_key, provider_ref)
    if kill_point == 2:
        os.kill(os.getpid(), signal.SIGKILL)


def count_provider_actions(path: str) -> int:
    with sqlite3.connect(path) as db:
        return db.execute("SELECT COUNT(*) FROM effects").fetchone()[0]


def run_proof(jobs: int) -> tuple[int, int]:
    context = multiprocessing.get_context("spawn")

    with tempfile.TemporaryDirectory(prefix="crash-proof-") as tmp:
        root = Path(tmp)
        receipt_db = root / "runtime.db"
        provider_db = root / "provider.db"
        initialize_provider_db(provider_db)

        ProviderHandler.db_path = str(provider_db)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ProviderHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            provider_url = f"http://127.0.0.1:{server.server_port}"
            store = TraceStore(receipt_db)

            import random
            rng = random.Random(1)

            for index in range(jobs):
                run_id = f"crash-{index}"
                step_id = "step-1"
                kill_point = rng.randrange(3)

                process = context.Process(
                    target=worker,
                    args=(provider_url, str(receipt_db), run_id, step_id, kill_point),
                )
                process.start()
                process.join()

                if process.exitcode != 0 and process.exitcode != -signal.SIGKILL:
                    raise RuntimeError(
                        f"crash worker failed: job={index} exitcode={process.exitcode}"
                    )

                resolve_unknown(store, HttpExternalActionProvider(provider_url))

            unknown = len(store.unknown_receipts())
            provider_actions = count_provider_actions(str(provider_db))
            return provider_actions, unknown
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


# -- duplicate suppression ------------------------------------------------


def dedupe_worker(db_path: str, effects_path: str, kill_point: str) -> None:
    """One attempt at the same action through a guarded session, then die.

    Every attempt uses the same `run_id`, which is what a restarted job looks
    like, and each has its own approval. The effects table accepts repeats, so
    only the effect claim stands between a retry and a second side effect.
    """
    from agent_action_gateway.runtime.session import SafetySession

    def act(target: str) -> None:
        with sqlite3.connect(effects_path, timeout=30) as db:
            db.execute("INSERT INTO effects(target) VALUES (?)", (target,))
        if kill_point == "after_effect":
            os.kill(os.getpid(), signal.SIGKILL)

    ctx = SafetySession(TraceStore(db_path), run_id="restarted-job")
    guarded = ctx.tool(act, action="external_action", risk="destructive")
    approval = ctx.request_approval("external_action", {"target": "DEP-100"})
    ctx.approve(approval.approval_id, "proof")
    if kill_point == "before_call":
        os.kill(os.getpid(), signal.SIGKILL)
    guarded(target="DEP-100", approval_id=approval.approval_id)
    os.kill(os.getpid(), signal.SIGKILL)


def run_dedupe_proof(jobs: int) -> tuple[int, int, int]:
    """Attempt one action `jobs` times and kill every attempt.

    The first attempt dies after the side effect and before it can record that
    it finished. Every later one dies before or after its call, at random.
    Returns `(side effects, receipts, attempts that crashed)`.
    """
    context = multiprocessing.get_context("spawn")

    with tempfile.TemporaryDirectory(prefix="dedupe-proof-") as tmp:
        root = Path(tmp)
        receipt_db = root / "runtime.db"
        effects_db = root / "effects.db"
        with sqlite3.connect(effects_db) as db:
            db.execute("CREATE TABLE effects (target TEXT NOT NULL)")

        import random
        rng = random.Random(1)
        crashed = 0

        for index in range(jobs):
            kill_point = (
                "after_effect" if index == 0 else rng.choice(("before_call", "after_call"))
            )
            process = context.Process(
                target=dedupe_worker, args=(str(receipt_db), str(effects_db), kill_point)
            )
            process.start()
            process.join()
            if process.exitcode != -signal.SIGKILL:
                raise RuntimeError(
                    f"dedupe worker did not crash as planned: job={index} "
                    f"exitcode={process.exitcode}"
                )
            crashed += 1

        with sqlite3.connect(effects_db) as db:
            actions = db.execute("SELECT COUNT(*) FROM effects").fetchone()[0]
        receipts = len(TraceStore(receipt_db).snapshot()["receipts"])
        return actions, receipts, crashed


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", type=int, default=1000)
    args = parser.parse_args()

    actions, unknown = run_proof(args.jobs)
    if actions != args.jobs or unknown != 0:
        raise SystemExit(
            f"CRASH SAFETY FAILED: provider_actions={actions} expected={args.jobs} unknown={unknown}"
        )
    print(
        f"CRASH SAFETY: 0 dupes / {args.jobs} crash jobs "
        "(the provider accepts an idempotency key)"
    )

    dedupe_actions, receipts, crashed = run_dedupe_proof(args.jobs)
    # One effect, claimed once, no matter how many runs tried. Anything above
    # one is a duplicate side effect, and more than one receipt row would mean
    # the claim itself is not holding.
    if dedupe_actions != 1 or receipts != 1:
        raise SystemExit(
            f"DEDUPLICATION FAILED: {crashed} attempts at one action produced "
            f"{dedupe_actions} side effects across {receipts} receipts"
        )
    print(
        f"DUPLICATE SUPPRESSION: 1 side effect / {crashed} crashed attempts"
    )


if __name__ == "__main__":
    main()

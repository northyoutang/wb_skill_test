"""Single UI dispatcher for WorkBuddy tasks that can finish in any order."""
import json
import time
from decimal import Decimal
from pathlib import Path

ACK_TIMEOUT = 55
TASK_TIMEOUT = 300
MAX_ATTEMPTS = 4
NETWORK_ERROR = "http_connection_failed"


def concurrency_of(config):
    value = config.get("concurrency", 1)
    if type(value) is not int or value < 1:
        raise ValueError("concurrency must be a positive integer")
    return value


def spending(rows):
    return sum((Decimal(str(r["credits"])) for r in rows if r["credits"] is not None),
               Decimal(0))


def check_paid(rows, budget):
    if any(not r["done"] for r in rows):
        raise RuntimeError("unsettled billing")
    if any(r["credits"] is None and not (r["error"] == NETWORK_ERROR and not r["count"])
           for r in rows):
        raise RuntimeError("missing bill")
    if spending(rows) >= budget - 100:
        raise RuntimeError("budget reserve")


def info(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


class Scheduler:
    def __init__(self, config, tag, path=Path("WB-active.json")):
        self.limit = concurrency_of(config)
        self.budget = config["budget"]
        self.tag = tag
        self.path = path
        self.active = {}
        self.retry_at = {}
        self.started = {}
        self.drain = False
        if path.exists():
            state = json.loads(path.read_text(encoding="utf-8"))
            if state["tag"] != tag:
                raise RuntimeError("Batch changed. Check batch.json and WB-active.json.")
            self.active = state["active"]
            self.retry_at = state["retry_at"]
        info("concurrency", self.limit, "resuming", list(self.active))

    def save(self):
        # Persist before clicking Send. A stop/crash before the first log must
        # never put an ambiguous submission back into the queue automatically.
        temp = self.path.with_suffix(".tmp")
        state = dict(tag=self.tag, active=self.active, retry_at=self.retry_at)
        temp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        temp.replace(self.path)

    def reserve(self, job, paid):
        key = job["id"]
        if key in self.active or len(self.active) >= self.limit or (paid and self.active):
            raise RuntimeError("No free slot for " + key)
        self.active[key] = dict(attempt=job["attempt"], paid=paid)
        self.retry_at.pop(key, None)
        self.started[key] = time.monotonic()
        self.save()
        info("submitting", key, "attempt", job["attempt"], "active",
             f"{len(self.active)}/{self.limit}")

    def observe(self, snapshot):
        if snapshot["tag"] != self.tag:
            raise RuntimeError("Batch changed while running")
        rows = snapshot["records"]
        by_attempt = {(r["id"], r["attempt"]): r for r in rows}
        now = time.monotonic()
        changed = False
        awaiting = False
        for row in rows:
            if row["done"]:
                continue
            key = row["id"]
            if key not in self.active:
                # Adopt unfinished conversations from a previous runner.
                self.active[key] = dict(attempt=row["attempt"], paid=False)
                changed = True
            elif self.active[key]["attempt"] != row["attempt"]:
                raise RuntimeError("Conflicting attempts for " + key)

        for key, state in list(self.active.items()):
            attempt = state["attempt"]
            row = by_attempt.get((key, attempt))
            elapsed = now - self.started.setdefault(key, now)
            if row is None:
                if elapsed >= ACK_TIMEOUT or state.get("ack"):
                    raise RuntimeError("missing log " + key + "，未重新发送。请运行 check-progress.bat，核对当前 Windows 用户的 WorkBuddy 日志及迁移批次。")
                awaiting = True
                continue
            if not state.get("ack"):
                state["ack"] = True
                changed = True
                info("confirmed", key, "attempt", attempt)
            if not row["done"]:
                if elapsed >= TASK_TIMEOUT:
                    raise RuntimeError("pending " + key)
                continue
            info(key, row["error"] or "completed", row["count"], row["credits"])
            if row["error"] == NETWORK_ERROR:
                if state["paid"] and row["credits"] is None:
                    raise RuntimeError("unsettled paid attempt " + key)
                if attempt >= MAX_ATTEMPTS:
                    raise RuntimeError("repeated failure " + key)
                self.retry_at[key] = time.time() + 30 * attempt
            elif row["error"] or (not row.get("imported") and not row["answer"]) or not row["count"] or row["credits"] is None:
                # The terminal log already excludes this ID from the queue.
                # Stop for inspection once and resume the other IDs on restart.
                del self.active[key]
                self.save()
                raise RuntimeError("inspect " + key)
            del self.active[key], self.started[key]
            changed = True
        if changed:
            self.save()
        if not self.active:
            self.drain = False
        return awaiting

    def plan(self, snapshot, submissions_left):
        """Return ('send', job), ('wait', None), or ('done', None)."""
        awaiting = self.observe(snapshot)
        queue = snapshot["remaining"]
        if not queue or submissions_left <= 0:
            return ("wait" if self.active else "done"), None
        if (awaiting or len(self.active) >= self.limit or self.drain
                or any(entry["paid"] for entry in self.active.values())):
            return "wait", None
        if spending(snapshot["records"]) >= self.budget:
            raise RuntimeError("budget reached")
        now = time.time()
        for job in queue:
            key = job["id"]
            if key in self.active or self.retry_at.get(key, 0) > now:
                continue
            if job["attempt"] > MAX_ATTEMPTS:
                raise RuntimeError("repeated failure " + key)
            return "send", job
        return "wait", None


def run(config, limit, refresh, guard, online, prepare, send):
    guard()
    snapshot = refresh()
    scheduler = Scheduler(config, snapshot["tag"])
    offline_until = 0
    while True:
        guard()
        action, job = scheduler.plan(snapshot, limit)
        if action == "done":
            info("runner finished", "remaining", len(snapshot["remaining"]))
            return
        if action == "send" and time.monotonic() >= offline_until:
            if not online():
                offline_until = time.monotonic() + 30
            else:
                rate = prepare(job, snapshot["records"])
                if rate is None:
                    # The selector now offers paid models only. Wait for bills.
                    scheduler.drain = True
                else:
                    # A different task may have finished while typing the draft.
                    if scheduler.active:
                        latest = refresh()
                        next_action, _ = scheduler.plan(latest, limit)
                        if next_action != "send" or job not in latest["remaining"]:
                            raise RuntimeError("Queue changed, inspect draft " + job["id"])
                    send(job, lambda: scheduler.reserve(job, bool(rate)))
                    limit -= 1
        guard()
        time.sleep(1 if action == "send" else 2)
        guard()
        snapshot = refresh()

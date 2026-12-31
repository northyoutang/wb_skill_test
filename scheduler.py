"""Single UI dispatcher for WorkBuddy tasks that can finish in any order."""
import json
import time
from decimal import Decimal
from pathlib import Path

ACK_TIMEOUT = 55
TASK_TIMEOUT = 300
MAX_ATTEMPTS = 4
NETWORK_ERROR = "http_connection_failed"


class CreditsExhausted(RuntimeError):
    """WorkBuddy explicitly refused a request because of its credit balance."""


class MissingLog(RuntimeError):
    """Run a final read-only search before pausing the reserved turn."""


def concurrency_of(config):
    value = config.get("concurrency", 1)
    if type(value) is not int or value < 1:
        raise ValueError("concurrency must be a positive integer")
    return value


def spending(rows):
    return sum((Decimal(str(r["credits"])) for r in rows if r["credits"] is not None),
               Decimal(0))


def quota_refusal(row):
    return (row.get("quotaToken") and row["done"] and row["error"] == "usage_limit_exceeded"
            and not row.get("creditsExhausted") and not row["count"] and row["credits"] in (None, 0))


def check_paid(rows, budget):
    if any(not r["done"] for r in rows):
        raise RuntimeError("unsettled billing")
    if any(r["credits"] is None and not quota_refusal(r) and not (r["error"] == NETWORK_ERROR and not r["count"])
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
        self.hy_credits = config.get("hy41UseCreditsOnLimit") is True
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
            # An unacknowledged reservation from an earlier process may have
            # already received a reply. Recover only the original conversation.
            for entry in self.active.values():
                if not entry.get("ack") and not entry.get("continuing"):
                    entry["originalOnly"] = True
        info("concurrency", self.limit, "resuming", list(self.active))

    def save(self):
        # Persist before clicking Send. A stop/crash before the first log must
        # never put an ambiguous submission back into the queue automatically.
        temp = self.path.with_suffix(".tmp")
        state = dict(tag=self.tag, active=self.active, retry_at=self.retry_at)
        temp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        temp.replace(self.path)

    def reserve(self, job, paid, *, hy=False, quota_token=None):
        key = job["id"]
        if key in self.active or len(self.active) >= self.limit or (paid and self.active):
            raise RuntimeError("No free slot for " + key)
        self.active[key] = dict(attempt=job["attempt"], paid=paid)
        if self.hy_credits and hy:
            self.active[key]["hy"] = True
        if quota_token:
            self.active[key]["continuing"] = quota_token
        self.retry_at.pop(key, None)
        self.started[key] = time.monotonic()
        self.save()
        info("submitting", key, "attempt", job["attempt"], "active",
             f"{len(self.active)}/{self.limit}")

    def draft_job(self, snapshot):
        """Only an explicitly requested, unacknowledged original send is eligible."""
        if snapshot["tag"] != self.tag or len(self.active) != 1:
            raise RuntimeError("批次不符或没有唯一待确认任务，未补发。")
        key, state = next(iter(self.active.items()))
        scan = snapshot.get("recovery")
        if not scan or scan["unreadable"] or key in scan["traces"]:
            raise RuntimeError("未能完整核对原会话或已有编号痕迹，未补发。请运行 check-progress.bat。")
        if (any(state.get(k) for k in ("ack", "continuing", "uiCredit", "draftRetry"))
                or any(not r["done"] or r["id"] == key for r in snapshot["records"])):
            raise RuntimeError("已有记录、补发登记或未结算的任务，未补发。")
        job = next((j for j in snapshot["remaining"] if j["id"] == key), None)
        if not job or job["attempt"] != 1 or state["attempt"] != 1:
            raise RuntimeError("未找到对应的首次任务，未补发。")
        marker = ("【"+job["qaId"]+"】" if job.get("qaId") else "")+"【"+key+"】"+self.tag+" "
        if not job["prompt"].startswith(marker):
            raise RuntimeError("草稿与批次不匹配，未补发。")
        return job

    def recover_draft(self, snapshot, refresh, ui):
        job = self.draft_job(snapshot)
        rate = ui.prepare_recovery(job, snapshot["records"])
        latest = refresh()
        if rate is None or self.draft_job(latest) != job:
            raise RuntimeError("任务或计费状态变化，未补发。")
        if spending(latest["records"]) >= self.budget:
            raise RuntimeError("budget reached")
        if rate:
            check_paid(latest["records"], self.budget)
        def reserve_retry():
            key = job["id"]
            self.active[key].update(draftRetry=True, paid=bool(rate))
            self.started[key] = time.monotonic()
            self.save()
            info(key, "已登记原草稿补发，本编号仅限一次")
        if not ui.send(job, reserve_retry, recovery=True):
            raise RuntimeError("额度状态变化，未补发。")

    def pending_credit(self, snapshot):
        """Only the single reserved Hy turn can be waiting for the UI
        confirmation before WorkBuddy has written its first terminal event."""
        if not self.hy_credits or len(self.active) != 1 or snapshot["tag"] != self.tag:
            return None
        key, state = next(iter(self.active.items()))
        if not state.get("hy") or state.get("continuing") or state.get("uiCredit"):
            return None
        attempt = state["attempt"]
        row = next((r for r in snapshot["records"] if r["id"] == key and r["attempt"] == attempt), None)
        if row is None:
            if state.get("ack"):
                return None
            job = next((j for j in snapshot["remaining"] if j["id"] == key), None)
        elif state.get("originalOnly") and quota_refusal(row):
            # Only the original conversation's own credit action is allowed.
            # A restored banner can show just a stale, rounded countdown.
            # Recheck the log deadline here and again when reserving the click.
            if row.get("quotaResetAt") and time.time() * 1000 >= row["quotaResetAt"]:
                return None
            retry = next((j for j in snapshot["remaining"] if j["id"] == key), None)
            if not retry or retry["attempt"] != attempt + 1 or row.get("input") != retry.get("prompt"):
                return None
            job = dict(retry, attempt=attempt)
        else:
            if (row["done"] or row.get("startedWork") or row.get("count") or row.get("error")
                    or row.get("credits") is not None):
                return None
            job = snapshot.get("pendingJob")
            if not job or row.get("input") != job.get("prompt"):
                return None
        if not job or job["id"] != key or job["attempt"] != attempt:
            return None
        marker = ("【"+job["qaId"]+"】" if job.get("qaId") else "")+"【"+key+"】"+self.tag+" "
        if not job.get("prompt", "").startswith(marker):
            return None
        if any(not r["done"] and r is not row for r in snapshot["records"]):
            return None
        return job

    def reserve_pending_credit(self, job, snapshot):
        if self.pending_credit(snapshot) != job:
            raise RuntimeError("限额确认期间任务已改变，未点击。")
        check_paid([r for r in snapshot["records"] if r["done"]], self.budget)
        key = job["id"]
        self.active[key].update(paid=True, uiCredit=True)
        self.started[key] = time.monotonic()
        self.save()  # The existing reservation owns this click, even after a crash.

    def observe(self, snapshot):
        if snapshot["tag"] != self.tag:
            raise RuntimeError("Batch changed while running")
        rows = snapshot["records"]
        by_attempt = {(r["id"], r["attempt"]): r for r in rows}
        now = time.monotonic()
        changed = False
        awaiting = False
        # A credit confirmation can append to the failed turn or create
        # another log with the same job number. Never click twice for either.
        for key, state in self.active.items():
            if state.get("uiCredit") and not state.get("continuing"):
                delayed = by_attempt.get((key, state["attempt"]))
                if delayed and quota_refusal(delayed):
                    # The original refusal can appear after the UI click.
                    state["continuing"] = delayed["quotaToken"]
                    changed = True
            if state.get("continuing"):
                old = by_attempt.get((key, state["attempt"]))
                newer = by_attempt.get((key, state["attempt"] + 1))
                if newer:
                    if (not old or old.get("quotaToken") != state["continuing"]
                            or newer.get("input") != old.get("input")):
                        raise RuntimeError("积分续用时出现冲突的任务记录 " + key)
                    state["attempt"] += 1
                    del state["continuing"]
                    state.pop("uiCredit", None)
                    changed = True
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

        # Check all concurrent turns first. A simultaneous generic error must
        # not hide the credit refusal, or cause another send on this account.
        for key, state in self.active.items():
            row = by_attempt.get((key, state["attempt"]))
            if row and row["done"] and row.get("creditsExhausted"):
                raise CreditsExhausted(key)

        for key, state in list(self.active.items()):
            attempt = state["attempt"]
            row = by_attempt.get((key, attempt))
            elapsed = now - self.started.setdefault(key, now)
            if row is None:
                if elapsed >= ACK_TIMEOUT or state.get("ack"):
                    if state.get("uiCredit"):
                        raise RuntimeError("积分续用已登记，尚无日志，为避免重复扣费已暂停 " + key +
                                           "。请运行 check-progress.bat 核对，勿重复点击。")
                    state["originalOnly"] = True
                    hint = ("已登记补发，请核对会话和账单，勿重复发送。" if state.get("draftRetry") else
                            "已保留原任务，未重发。已有回复时请勿补发或点击积分按钮。"
                            "仅在确认原草稿未发出时按使用说明恢复。")
                    raise MissingLog("missing log " + key + "，请运行 check-progress.bat。" + hint)
                awaiting = True
                continue
            if state.get("continuing") and state["continuing"] == row.get("quotaToken"):
                if elapsed >= ACK_TIMEOUT:
                    raise RuntimeError("已点击积分续用但未看到新回执，为防止重复扣费已暂停 " + key)
                awaiting = True
                continue
            if not state["paid"] and row["credits"] is not None and Decimal(str(row["credits"])) > 0:
                raise RuntimeError("免费模型出现积分扣费，已停止新任务，请检查 WorkBuddy 账单 " + key)
            if not state.get("ack"):
                state["ack"] = True
                changed = True
                info("confirmed", key, "attempt", attempt, f"等待日志 {elapsed:.2f}s")
            if not row["done"]:
                # Keep the current conversation visible until the model accepts
                # this request. A user-message log alone precedes the 429.
                if state.get("hy") and not row.get("startedWork"):
                    awaiting = True
                if elapsed >= TASK_TIMEOUT:
                    raise RuntimeError("pending " + key)
                continue
            if state.get("originalOnly") and quota_refusal(row):
                if elapsed >= ACK_TIMEOUT:
                    raise RuntimeError(key + " 原任务限额中断，请打开原会话核对续用提示，未新建任务。")
                awaiting = True
                continue
            info(key, row["error"] or "completed", row["count"], row["credits"])
            if state.get("originalOnly") and (row.get("retryIncomplete") or row["error"] == NETWORK_ERROR):
                self.save()
                raise RuntimeError(key + " 找到原会话，但缺少完整回执。已保留进度，未重新发送。")
            if (quota_refusal(row) and self.hy_credits and
                    (not state["paid"] or (state.get("hy") and not state.get("continuing")))):
                info(key, "免费限额中断，等待核对 Hy4.1 flash 续用按钮")
                self.drain = True
            elif row.get("retryIncomplete"):
                # Only the log parser can distinguish an incomplete but fully
                # settled attempt from a missing acknowledgement or bill.
                info(key, "已结算但缺少有效技能回执或回复，保留原编号补测", attempt)
                self.retry_at[key] = time.time() + 2
            elif row["error"] == NETWORK_ERROR:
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
                reason = (row["error"] or ("缺少目标技能调用回执" if not row["count"] else
                          "缺少有效回复" if not row["answer"] else "缺少计费回执"))
                raise RuntimeError(f"{key} {reason}，本次积分 {row['credits']}。请核对 WB700-live.csv，未自动重发。")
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
            if not self.active and not queue and snapshot.get("incomplete"):
                raise RuntimeError("批次尚未完成，以下编号缺少有效结果，请核对日志：" +
                                   "、".join(snapshot["incomplete"][:10]))
            return ("wait" if self.active else "done"), None
        if (awaiting or len(self.active) >= self.limit or self.drain
                or any(entry["paid"] for entry in self.active.values())):
            return "wait", None
        if spending(snapshot["records"]) >= self.budget:
            raise RuntimeError("budget reached")
        now = time.time()
        exhausted = []
        for job in queue:
            key = job["id"]
            if key in self.active or self.retry_at.get(key, 0) > now:
                continue
            if job["attempt"] > MAX_ATTEMPTS:
                exhausted.append(key)
                continue
            if job["attempt"] > 1 and self.active and self.hy_credits and any(
                    r["id"] == key and quota_refusal(r) for r in snapshot["records"]):
                return "wait", None
            return "send", job
        if exhausted and not self.active and len(exhausted) == len(queue):
            raise RuntimeError("repeated failure 反复失败，批次暂停，未计为完成：" + "、".join(exhausted[:10]))
        return "wait", None

    def settle(self, refresh, check_stop, timeout=60):
        """Stop dispatching. Keep missing or unfinished reservations for safe recovery."""
        end = time.monotonic() + timeout
        while True:
            check_stop()
            snapshot = refresh()
            if snapshot["tag"] != self.tag:
                raise RuntimeError("Batch changed while settling")
            finished = set()
            for row in snapshot["records"]:
                key = row["id"]
                if row["done"] and self.active.get(key, {}).get("attempt") == row["attempt"]:
                    finished.add(key)
                    # Keep network failures for observe() to schedule on resume.
                    if row["error"] != NETWORK_ERROR or row.get("creditsExhausted"):
                        del self.active[key]
            self.save()
            if not self.active.keys() - finished:
                break
            if time.monotonic() >= end:
                info("仍有任务未结束或未写入日志，只处理已完成项。")
                break
            time.sleep(2)
        check_stop()


def run(config, limit, refresh, guard, online, prepare, send, check_stop=lambda: None, *,
        credit_ui=None, recover=None, retry_draft=False):
    check_stop()
    snapshot = refresh()
    scheduler = Scheduler(config, snapshot["tag"])
    try:
        if retry_draft:
            if limit <= 0 or not online():
                raise RuntimeError("无法确认发送条件，未补发。")
            guard()
            scheduler.recover_draft(snapshot, recover or refresh, credit_ui)
            limit -= 1
            snapshot = refresh()
        return dispatch(scheduler, limit, refresh, guard, online, prepare, send, snapshot, credit_ui, recover)
    except CreditsExhausted as exc:
        info("WorkBuddy 积分不足，停止创建任务，等待在途任务结束，最多 60 秒。", str(exc))
        scheduler.settle(refresh, check_stop)
        return "credits"


def dispatch(scheduler, limit, refresh, guard, online, prepare, send, snapshot, credit_ui=None, recover=None):
    offline_until = 0
    online_until = 0
    while True:
        guard()
        try:
            action, job = scheduler.plan(snapshot, limit)
        except MissingLog:
            if recover is None:
                raise
            info("未确认原任务，扩大本机日志查找范围，不重复发送")
            snapshot = recover()
            guard()
            action, job = scheduler.plan(snapshot, limit)
        if action == "done":
            info("runner finished", "remaining", len(snapshot["remaining"]))
            return "finished" if not snapshot["remaining"] else None
        if action == "wait" and credit_ui is not None:
            pending = scheduler.pending_credit(snapshot)
            if pending and credit_ui.pending_offer(pending) is not None:
                # A late log may already show a charge or a completed turn.
                # Re-read both sources before reserving the original click.
                latest = refresh()
                if scheduler.pending_credit(latest) != pending:
                    snapshot = latest
                    continue
                if credit_ui.continue_pending(pending, lambda:
                        scheduler.reserve_pending_credit(pending, latest)):
                    snapshot = refresh()
                    continue
        if action == "send" and time.monotonic() >= offline_until:
            if time.monotonic() >= online_until:
                if online():
                    online_until = time.monotonic() + 20
                else:
                    offline_until = time.monotonic() + 30
            if time.monotonic() < online_until:
                previous = None
                if scheduler.hy_credits and credit_ui is not None and job["attempt"] > 1:
                    previous = next((r for r in snapshot["records"] if r["id"] == job["id"]
                                     and r["attempt"] == job["attempt"] - 1 and quota_refusal(r)), None)
                if previous:
                    def reserve_credit():
                        scheduler.reserve(previous, True, hy=True, quota_token=previous["quotaToken"])
                    if credit_ui.continue_quota(job, previous, snapshot["records"], reserve_credit):
                        # The button itself can restart the request. Do not send
                        # a second question while waiting for the new terminal.
                        snapshot = refresh()
                        continue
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
                    hy = scheduler.hy_credits and credit_ui is not None and credit_ui.using_hy()
                    sent = send(job, lambda: scheduler.reserve(job, bool(rate), hy=hy))
                    if sent is False:
                        # A new quota badge appeared before reservation. Recheck
                        # the draft only after existing turns have settled.
                        scheduler.drain = bool(scheduler.active)
                    else:
                        limit -= 1
        guard()
        # Wait only for the initial log before filling the next slot. When
        # the pool is full, check for a completed task at a lower frequency.
        awaiting = any(not state.get("ack") for state in scheduler.active.values())
        delay = .20 if awaiting else (.60 if scheduler.active else 2)
        time.sleep(delay)
        guard()
        snapshot = refresh()

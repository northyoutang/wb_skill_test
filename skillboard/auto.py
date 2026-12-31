"""Submit each verified execution once, keeping repeat trials distinct from new questions."""
from collections import Counter
import time

from .evidence import check, make_report
from .integration import read, write, review_data
from .reporter import Rejected


def completion(monitor, snapshot):
    jobs = monitor.jobs
    enabled = [s["id"].strip() for s in read(monitor.root/"skills.json") if s.get("enabled", True)]
    times = monitor.config["times"]
    check(enabled and times > 0 and Counter(j["skill"] for j in jobs.values()) ==
          Counter({key: times for key in enabled}), "测试计划与配置不一致")
    # Count successful task IDs, not sends, attempts or distinct SkillBoard reports.
    completed = set()
    for row in snapshot["records"]:
        job = jobs.get(row["id"])
        if (job and row["done"] and not row["error"] and row["count"] and row["answer"].strip()
                and not row.get("imported") and row["skill"] == job["skill"]
                and job["prompt"] in row["input"]):
            completed.add(row["id"])
    return len(completed), len(jobs)


def trigger(snapshot, reason, count, target):
    if reason == "credits":
        return "WorkBuddy 积分耗尽"
    if reason not in ("finished", "check"):
        return None
    rows = snapshot["records"]
    if count == target and not snapshot["remaining"] and all(r["done"] for r in rows):
        return "已完成指定测试数量"
    if reason == "check":
        # Upgrade path for batches stopped by an older runner. Do not use a
        # historical failure if any later request has succeeded.
        last = next((r for r in reversed(rows) if r.get("creditsExhausted")), None)
        if last and not any(r["time"] > last["time"] and r["done"] and not r["error"] for r in rows):
            return "WorkBuddy 积分耗尽"
    return None


def prepare(monitor, row, item):
    job = monitor.jobs[row["id"]]
    # Use the result of the same JS regex as WB700-live.csv, from a fresh
    # snapshot. Never infer human approval from a successful skill call.
    labels = {"初检符合，待复核": "初检符合", "初检异常，待复核": "初检异常"}
    result = labels.get(row["result"])
    check(job.get("re", "").strip() and result, "缺少自动初检规则或结果")
    data, ev, case = review_data(monitor.root, monitor.config, monitor.home, row, job, monitor.book)
    check(ev == item["evidence"], "核验期间原始记录发生变化")
    actual = "已匹配" if result == "初检符合" else "未匹配"
    number = int(job['id'].rsplit('-',1)[1])
    summary = (f"同题循环测试，本批该技能第{number}次（计划{monitor.config['times']}次），本条计1次。"
               f"自动初检，预期回复匹配该题预设文本规则。实测回复共{len(row['answer'])}个字符，"
               f"{actual}该规则。内容仍待复核。")
    payload = make_report(data, ev, monitor.book[job["skill"]], result, summary, monitor.client.key)
    return payload, case, ev


def finalize(monitor, snapshot, reason):
    """Called by the launcher after the last snapshot, never by report.bat."""
    entries = monitor.collect(snapshot)
    count, target = completion(monitor, snapshot)
    cause = trigger(snapshot, reason, count, target)
    if not cause:
        stats = Counter(item["status"] for item in entries)
        return (f"有效完成 {count}/{target}，未达到自动提交条件。本轮未提交。"
                f"待验收 {stats['待验收']} 条，待核验 {stats['待核验']} 条。"), 0

    reports, items = _prepare_reports(monitor, snapshot, entries)
    return _deliver(monitor, snapshot, entries, count, target, cause, reports, items)


def _prepare_reports(monitor, snapshot, entries):
    rows = {(r["id"], r["attempt"]): r for r in snapshot["records"]}
    reports, items = [], []
    for item in entries:
        if item["status"] != "待验收" or item["id"] not in monitor.jobs:
            continue
        try:
            report = prepare(monitor, rows[item["id"], item["n"]], item)
        except (ValueError, KeyError, TypeError, AttributeError, OSError, IndexError):
            print("SkillBoard", item["id"], "自动核验条件不足，留在本机人工验收。")
            continue
        reports.append(report)
        items.append(item)
    return reports, items


def submit_completed(monitor, snapshot, confirm):
    """Manual submission always requires explicit approval of this preview."""
    root, client = monitor.root, monitor.client
    skills = read(root / 'skills.json')
    entries = monitor.collect(snapshot, verbose=False)
    count, target = completion(monitor, snapshot)
    stats = Counter(item['status'] for item in entries)
    print(f"执行端 {client.agent}，批次 {snapshot['tag']}，有效完成 {count}/{target}。")
    print(f"待验收 {stats['待验收']} 条，待核验 {stats['待核验']} 条，已提交 {stats['已提交']} 条，"
          f"已保存的手工草稿 {stats['已保存']} 条。")
    status = client.status()
    if status['pending']:
        hint = ('请先用 skillboard.bat 查询拒收原因。' if status['errors'] else
                '请先运行 flush.bat 补报，完成后再运行 submit.bat。')
        return f"本机已有 {status['pending']} 条待补报，未新增提交。"+hint, 2
    reports, items = _prepare_reports(monitor, snapshot, entries)
    if not reports:
        return "本次可提交 0 条，未发送。可在 SB-evidence.json 中查看各条状态和原因。", 0
    results = Counter(payload['result'] for payload, _, _ in reports)
    skills_to_send = Counter(payload['skill'] for payload, _, _ in reports)
    for name, total in skills_to_send.items():
        print(f"  {name}  {total} 条")
    print(f"本次可提交 {len(reports)} 条，其中初检符合 {results['初检符合']} 条，"
          f"初检异常 {results['初检异常']} 条。其余记录不会发送。")
    if not confirm():
        return "已取消，未发送报告，原批次可继续测试。", 0

    # A preview may have been left open for some time. Do not silently
    # change what was approved or enqueue reports under a different key.
    check(read(root/'config.json') == monitor.config and read(root/'skills.json') == skills
          and read(root/'batch.json') == monitor.batch, "配置或批次发生变化，未提交。请重新预览。")
    check(_prepare_reports(monitor, snapshot, entries)[0] == reports,
          "原始证据发生变化，未提交。请重新预览。")
    client.ping()
    return _deliver(monitor, snapshot, entries, count, target, '手动批量提交', reports, items, manual=True)


def _submission_progress(sent, total, duplicates):
    if sent == 1 or sent % 10 == 0 or sent == total:
        print(f"平台回执 {sent}/{total}，新增 {sent-duplicates} 条，重复 {duplicates} 条。", flush=True)


def _deliver(monitor, snapshot, entries, count, target, cause, reports, items, *, manual=False):
    root, client = monitor.root, monitor.client

    # Keep the same local redacted report format as manual review.
    added=duplicates=0
    if reports:
        folder = root/"reports"
        check(folder.resolve() == folder and not folder.is_symlink(), "报告目录不能为链接")
        folder.mkdir(exist_ok=True)
        for payload, _, _ in reports:
            write(folder / f"{payload['id']}-{payload['n']}.json", payload)
        keys = client.enqueue_batch(reports)
        try:
            delivery=client.flush(only_keys=keys,progress=_submission_progress if manual else None)
            added,duplicates=delivery['added'],delivery['duplicates']
        except (OSError, Rejected) as exc:
            print("SkillBoard 提交前连接或身份检查失败，已保留队列。", type(exc).__name__)
        for item, (payload, case, ev) in zip(items, reports):
            item["status"] = client.delivery_state(payload["id"], payload["n"], case, ev)
            if item['status']=='已提交':
                item['ack']=client.acknowledgement(payload["id"],payload["n"])
            item["result"] = payload["result"]
            if not manual:
                print("SkillBoard", item["id"], item["result"], item["status"])

    write(monitor.path, entries)
    stats = Counter(item["status"] for item in entries)
    pending = stats["待补报"]
    review_count = stats["待核验"] + stats["待验收"] + stats["已保存"]
    by_skill=Counter(monitor.jobs[e['id']]['name'] for e in entries
                     if e['status']=='已提交' and e['id'] in monitor.jobs)
    status = dict(tag=snapshot["tag"], trigger=cause, completed=count, target=target,
                  prepared=len(items), confirmed=stats["已提交"], pending=pending, statuses=dict(stats),
                  addedThisRun=added, duplicateThisRun=duplicates, confirmedBySkill=dict(by_skill))
    write(root/"SB-auto.json", status)
    action = cause if manual else cause+'，已触发 SkillBoard 自动提交'
    message = (f"{action}。有效完成 {count}/{target}，"
               f"此次新建报告 {len(items)} 条，本批已确认 {stats['已提交']} 条，待补报 {pending} 条，"
               f"本次新增 {added} 次，平台重复回执 {duplicates} 条，调用失败 {stats['调用失败']} 条，需人工处理 {review_count} 条。")
    if pending:
        message += " 请检查网络和身份后运行 flush.bat，拒收项用 skillboard.bat 查询。"
    with (root/"SB.log").open("a", encoding="utf8") as log:
        print(time.strftime("%Y-%m-%d %H:%M:%S"), snapshot["tag"], message, file=log)
    return message, 2 if pending else 0

"""Use a synthetic WorkBuddy home and test only configuration and reports."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

SOURCE = Path(__file__).resolve().parent


def skill(n):
    return dict(name=f"示例技能 ({n})", id=f"skill-{n}", input=f"第{n}项的固定问题")


class SkillsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = dict(os.environ, HOME=temp.name, USERPROFILE=temp.name)
        home = subprocess.check_output(["node","-p","require('os').homedir()"], env=self.env)
        self.assertEqual(Path(home.decode().strip()), self.root)
        self.logs = self.root / time.strftime(".workbuddy/projects/demo-WorkBuddy-%Y-%m-%d-test")
        self.logs.mkdir(parents=True)
        for name in ("WB700.cjs","WB-report.cjs","WB700-check.cjs","skill-config.cjs"):
            shutil.copy(SOURCE/name, self.root/name)
        self.write("WB700-reviewed.json", [])
        self.write("config.json", dict(times=2))

    def write(self, name, data):
        (self.root/name).write_text(json.dumps(data,ensure_ascii=False),encoding="utf8")

    def read(self, name):
        return json.loads((self.root/name).read_text(encoding="utf8"))

    def invoke(self, *args, valid=True):
        result = subprocess.run(["node","WB700.cjs",*args], cwd=self.root, env=self.env,
                                capture_output=True,encoding="utf8",timeout=15)
        if valid:
            self.assertEqual(result.returncode,0,result.stderr)
            return result.stdout
        self.assertNotEqual(result.returncode,0)
        self.assertIn("skills.json",result.stderr)

    def test_single_skill_preview(self):
        self.write("skills.json", [dict(skill(0),enabled=False),skill(1)])
        self.assertIn("第1项的固定问题",self.invoke("--check-skills"))
        self.invoke("--test")
        self.assertFalse((self.root/"batch.json").exists())
        self.invoke()
        self.assertEqual(len(self.read("jobs.json")),2)
        self.assertIn("共 2 次",(self.root/"进度.md").read_text(encoding="utf-8-sig"))

    def test_500_rounds(self):
        self.write("skills.json", [skill(i) for i in range(5)])
        self.write("config.json", dict(times=500,concurrency=10))
        self.invoke()
        jobs = self.read("jobs.json")
        self.assertEqual(len(jobs), 2500)
        self.assertEqual(len({j["id"] for j in jobs}), 2500)
        self.assertEqual(jobs[-1]["id"], "CXE-500")
        self.assertIn("共 2500 次",(self.root/"进度.md").read_text(encoding="utf-8-sig"))
        event = dict(type="message",role="user",timestamp=int(time.time()*1000),
                     content=[dict(text=jobs[-1]["prompt"])])
        (self.logs/"last.jsonl").write_text(json.dumps(event,ensure_ascii=False),encoding="utf8")
        self.invoke()
        self.assertEqual(self.read("records.json")[0]["id"],"CXE-500")
        self.assertEqual(len(self.read("remaining.json")),2499)

    def test_times_upper_bound_and_transfer(self):
        self.write("skills.json", [skill(i) for i in range(5)])
        for invalid in [0, 1001, -1, 1.5, True, "1000"]:
            self.write("config.json", dict(times=invalid))
            cmd = subprocess.run(["node","WB700.cjs","--check-skills"],cwd=self.root,
                                 env=self.env, capture_output=True,encoding="utf8")
            self.assertNotEqual(cmd.returncode,0)
            self.assertIn("1000",cmd.stderr)
        self.write("config.json",dict(times=1))
        self.assertEqual(len(json.loads(self.invoke("--snapshot"))["remaining"]),5)
        self.write("config.json",dict(times=1000,concurrency=10))
        jobs=json.loads(self.invoke("--snapshot"))["remaining"]
        self.assertEqual(len({j["id"] for j in jobs}),5000)
        self.assertEqual([jobs[i]["id"] for i in [0,-6,-1]],["CXA-001","CXE-999","CXE-1000"])
        job=jobs[-1]
        ev=[dict(type="message",role="user",timestamp=int(time.time()*1000),content=[dict(text=job["prompt"])]),
            dict(type="function_call",name="Skill",callId="a",arguments=dict(skill=job["skill"])),
            dict(type="function_call_result",name="Skill",callId="a",id="b",status="completed",
                 output=dict(text="Base directory for this skill: C:/skills/"+job["skill"])),
            dict(type="message",role="assistant",content=[dict(text="ok")],providerData=dict(rawUsage=dict(credit=0))),
            dict(type="acp-terminal-state",stopReason="end_turn")]
        path=self.logs/"last.jsonl"
        path.write_text("\n".join(json.dumps(e,ensure_ascii=False) for e in ev),encoding="utf8")
        snap=json.loads(self.invoke("--snapshot"))
        self.assertEqual(snap["records"][0]["id"],"CXE-1000")
        self.assertEqual(len(snap["remaining"]),4999)
        self.invoke("--handoff")
        path.rename(self.root/"moved.jsonl")
        self.write("batch.json",self.read("batch-transfer.json"))
        moved=json.loads(self.invoke("--snapshot"))
        self.assertEqual(moved["records"][0]["id"],"CXE-1000")
        self.assertEqual(len(moved["remaining"]),4999)

    def test_poll_matches_snapshot_without_regenerating_reports(self):
        self.write("skills.json",[skill(1),skill(2)])
        task=json.loads(self.invoke("--snapshot"))["remaining"][0]
        checked=["jobs.json","remaining.json","records.json","进度.md","WB700-live.csv"]
        before=[(self.root/name).read_bytes() for name in checked]
        entry=dict(type="message",role="user",timestamp=int(time.time()*1000),
                   content=[dict(text=task["prompt"])])
        path=self.logs/"new.jsonl"
        path.write_text(json.dumps(entry,ensure_ascii=False),encoding="utf8")
        poll=json.loads(self.invoke("--snapshot","--poll"))
        self.assertEqual(poll["records"][0]["id"],task["id"])
        self.assertEqual(before,[(self.root/name).read_bytes() for name in checked])
        self.assertEqual(poll,json.loads(self.invoke("--snapshot")))
        self.assertNotEqual(self.read("records.json"),[])

    def test_repeat_one_question_per_skill(self):
        items = [skill(1),skill(2)]
        self.write("skills.json",items)
        self.write("config.json",dict(times=10,concurrency=2))
        self.invoke()
        jobs = self.read("jobs.json")
        self.assertEqual(len(jobs),20)
        self.assertEqual(len({j["id"] for j in jobs}),20)
        tag = self.read("batch.json")["tag"]
        for item in items:
            group = [j for j in jobs if j["skill"] == item["id"]]
            self.assertEqual(len(group),10)
            for j in group:
                self.assertEqual(j["prompt"],"【"+j["id"]+"】"+tag+" "+item["input"]+"仅聊天回复，不写文件、不联网。")

    def test_invalid_does_not_overwrite_queue(self):
        self.write("skills.json",[skill(1)])
        self.invoke()
        queue=self.read("remaining.json")
        for entries in [[],[skill(1),skill(1)],[dict(skill(1),enabled=False)],
                        [dict(skill(1),re="[")],[dict(skill(1),input="{{wrong}}")],
                        [dict(skill(1),input="one\ntwo")], [dict(skill(1),id="")]]:
            self.write("skills.json",entries)
            self.invoke(valid=False)
            self.assertEqual(queue,self.read("remaining.json"))

    def test_more_than_26_and_reorder(self):
        skills=[skill(i) for i in range(27)]
        self.write("skills.json",skills)
        self.invoke()
        jobs=self.read("jobs.json")
        self.assertEqual(len(jobs),54)
        last=jobs[26]
        self.assertEqual(last["id"],"CXAA-001")
        events=[
            dict(type="message",role="user",timestamp=int(time.time()*1000),
                 content=[dict(text=last["prompt"])]),
            dict(type="function_call",name="Skill",arguments=dict(skill=last["skill"]),callId="x"),
            dict(type="function_call_result",callId="x",id="r",status="completed",
                 output=dict(text="Base directory for this skill: C:/skills/"+last["skill"])),
            dict(type="message",role="assistant",content=[dict(text="ok")]),
            dict(type="acp-terminal-state",stopReason="end_turn")]
        (self.logs/"test.jsonl").write_text("\n".join(json.dumps(e,ensure_ascii=False)
            for e in events),encoding="utf8")
        self.write("skills.json",[skills[26],skills[1],skill(95)])
        self.invoke()
        self.assertEqual(self.read("records.json")[0]["result"],"待人工复核")
        self.assertEqual(self.read("WB700-summary.json")[0]["calls"],1)
        remaining=self.read("remaining.json")
        self.assertEqual(len(remaining),5)
        self.assertEqual(remaining[0]["id"],"CXB-001")
        self.assertEqual(remaining[1]["id"],"CXAB-001")
        self.assertNotIn("CXAA-001",[r["id"] for r in remaining])

    def test_migrate_v3(self):
        self.write("batch.json",dict(tag="test",start=0))
        self.write("jobs.json",[dict(id="CXA-001",skill="old",prompt="【CXA-001】test old")])
        self.write("skills.json",[skill(1)])
        self.invoke()
        self.assertEqual(self.read("jobs.json")[0]["id"],"CXB-001")
        self.assertEqual(self.read("batch.json")["tag"],"test")

    def test_handoff_without_old_logs(self):
        self.write("skills.json",[skill(1)])
        self.write("config.json",dict(times=18))
        self.write("batch.json",dict(tag="move",start=0,skillIds=["old"+str(i) for i in range(7)]+["skill-1"]))
        self.invoke()
        j=self.read("jobs.json")[16]
        self.assertEqual(j["id"],"CXH-017")
        log=self.logs/"one.jsonl"
        events=[
            dict(type="message",role="user",timestamp=int(time.time()*1000),content=[dict(text=j["prompt"])]),
            dict(type="function_call",name="Skill",arguments=dict(skill=j["skill"]),callId="x"),
            dict(type="function_call_result",callId="x",id="r",status="completed",
                 output=dict(text="Base directory for this skill: C:/skills/"+j["skill"])),
            dict(type="message",role="assistant",content=[dict(text="private test answer")],
                 providerData=dict(rawUsage=dict(credit=2),model="test")),
            dict(type="acp-terminal-state",stopReason="end_turn")]
        log.write_text("\n".join(json.dumps(e,ensure_ascii=False) for e in events),encoding="utf8")
        self.invoke()
        self.write("WB-active.json",dict(tag="move",active={j["id"]:dict(attempt=1,ack=True,paid=False)},retry_at={}))
        self.invoke("--handoff")
        exported=self.read("batch-transfer.json")
        self.assertNotIn("private test answer",json.dumps(exported))
        self.assertNotIn("one.jsonl",json.dumps(exported))
        log.rename(self.root/"saved-one.jsonl")
        blocked=subprocess.run(["node","WB700.cjs","--snapshot"],cwd=self.root,env=self.env,
                               capture_output=True,encoding="utf8")
        self.assertNotEqual(blocked.returncode,0)
        self.assertIn("CXH-017",blocked.stderr)
        self.write("batch.json",exported)
        snapshot=json.loads(self.invoke("--snapshot"))
        self.assertEqual(len(snapshot["remaining"]),17)
        self.assertNotIn("CXH-017",[s["id"] for s in snapshot["remaining"]])
        self.assertTrue(snapshot["records"][0]["imported"])
        self.assertEqual(snapshot["records"][0]["credits"],2)
        (self.root/"saved-one.jsonl").rename(log)
        self.invoke()
        local=self.read("records.json")
        self.assertEqual(len(local),1)
        self.assertEqual(local[0]["answer"],"private test answer")


if __name__=="__main__":
    unittest.main()

"""Offline integration tests. No real WorkBuddy account, keys or API calls."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

import launcher
from launcher import reset, TEXT_OUTPUTS, JSON_OUTPUTS
from skillboard.auto import finalize
from skillboard.evidence import extract, make_report
from skillboard.integration import (Monitor, catalog, local_context, preflight, read,
                                    review_data, write)
from skillboard.reporter import Client, Rejected

SOURCE=Path(__file__).resolve().parent


class BoardTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.home=self.root/'home'
        self.home.mkdir()
        self.env=dict(os.environ,HOME=str(self.home),USERPROFILE=str(self.home))
        self.assertEqual(Path(subprocess.check_output(['node','-p','require("os").homedir()'],
                  env=self.env).decode().strip()),self.home)
        self.cfg=dict(times=2,concurrency=2,budget=2000,allowPaid=False,
                      SB_AGENT='模拟端',SB_KEY='test-only-secret-do-not-use')
        self.skill=next(iter(catalog().values()))
        skill_path=self.home/'.workbuddy/skills'/self.skill['key']
        skill_path.mkdir(parents=True)
        (skill_path/'SKILL.md').write_text('local test')
        self.meta=skill_path/'_skillhub_meta.json'
        write(self.meta,self.skill)
        self.logs=self.home/'.workbuddy/projects/test-workbuddy'
        self.logs.mkdir(parents=True)
        for name in ['WB700.cjs','WB-report.cjs','skill-config.cjs']:
            shutil.copy(SOURCE/name,self.root/name)
        write(self.root/'config.json',self.cfg)
        write(self.root/'skills.json',[dict(id=self.skill['key'],name=self.skill['name'],
                                          input='固定问题',expected='测试预期',re='答案')])
        self.batch=reset(self.root,self.cfg['SB_AGENT'],self.home)

    def snapshot(self):
        return json.loads(subprocess.check_output(['node','WB700.cjs','--snapshot'],cwd=self.root,env=self.env))

    def generate(self,job,seq=1):
        t=int(time.time()*1000)
        log=self.logs/f'{seq}.jsonl'
        session='session-'+str(seq)
        events=[
            dict(type='message',role='user',content=[dict(text='<user_query>@skill#demo:'+job['prompt']+'</user_query>')]),
            dict(type='function_call',name='Skill',arguments=dict(skill=self.skill['key']),callId='c'+str(seq)),
            dict(type='function_call_result',name='Skill',status='completed',id='receipt'+str(seq),
                 callId='c'+str(seq),output=dict(text='Base directory for this skill: C:/skills/'+self.skill['key'])),
            dict(type='message',status='completed',role='assistant',content=[dict(text='本机测试答案')],
                 providerData=dict(rawUsage=dict(credit=0),model='test-free')),
            dict(type='acp-terminal-state',stopReason='end_turn')]
        for n,event in enumerate(events):
            event.update(timestamp=t+n,sessionId=session)
        log.write_text('\n'.join(json.dumps(e,ensure_ascii=False) for e in events),encoding='utf8')
        return events

    def test_reset_whitelist_and_fresh_ids(self):
        first=self.snapshot()['remaining'][0]
        self.generate(first)
        self.assertEqual(len(self.snapshot()['records']),1)
        for name in (*TEXT_OUTPUTS,*JSON_OUTPUTS):
            (self.root/name).write_text('OLD STATE')
        folder=self.root/'reports'
        folder.mkdir()
        (folder/'my-note.txt').write_text('unchanged')
        report=folder/(first['qaId']+'-1.json')
        report.write_text('OLD')
        new=reset(self.root,self.cfg['SB_AGENT'],self.home)
        self.assertNotEqual(self.batch['tag'],new['tag'])
        self.assertFalse(report.exists())
        self.assertEqual((folder/'my-note.txt').read_text(),'unchanged')
        for name in TEXT_OUTPUTS:
            self.assertEqual((self.root/name).read_bytes(),b'')
        for name,value in JSON_OUTPUTS.items():
            self.assertEqual(read(self.root/name),value)
        self.assertEqual(read(self.root/'config.json'),self.cfg)
        self.assertEqual(read(self.root/'WB-active.json')['active'],{})
        snap=self.snapshot()
        self.assertEqual(snap['records'],[])
        self.assertEqual(snap['remaining'][0]['id'],'CXA-001')
        self.assertNotEqual(first['qaId'],snap['remaining'][0]['qaId'])
        self.assertTrue((self.logs/'1.jsonl').exists())

    def test_start_preflight(self):
        with patch.object(Client,'call',return_value={'agent':'其他端'}):
            with self.assertRaises(Rejected):
                preflight(self.root,self.cfg,self.home)
        with patch.object(Client,'call',return_value={'agent':'模拟端'}):
            self.assertEqual(preflight(self.root,self.cfg,self.home),'模拟端')
        write(self.meta,dict(self.skill,version='0.0.1'))
        with self.assertRaisesRegex(ValueError,'version'):
            preflight(self.root,self.cfg,self.home)
        with self.assertRaises(ValueError):
            local_context(self.root,dict(self.cfg,SB_AGENT='不同设备'),self.home)

    def test_repeated_question_and_limited_payload(self):
        jobs=self.snapshot()['remaining']
        for i,j in enumerate(jobs,1):
            self.generate(j,i)
        snap=self.snapshot()
        self.assertEqual(len(snap['records']),2)
        self.assertTrue(all(r['result'].startswith('初检符合') for r in snap['records']))
        monitor=Monitor(self.root,self.cfg,self.home)
        self.addCleanup(monitor.close)
        self.assertEqual([e['status'] for e in monitor.collect(snap)],['待验收','重复测试'])
        r=snap['records'][0]
        data,ev,case=review_data(self.root,self.cfg,self.home,r,jobs[0],catalog())
        with self.assertRaises(ValueError):
            make_report(data,ev,self.skill,'初检符合',self.cfg['SB_KEY'],self.cfg['SB_KEY'])
        payload=make_report(data,ev,self.skill,'初检异常','预期一项，实测两项',self.cfg['SB_KEY'])
        raw=json.dumps(payload,ensure_ascii=False)
        self.assertIn('inputHash',raw)
        self.assertIn(self.skill['skillId'],raw)
        for term in ('固定问题','本机测试答案',self.cfg['SB_KEY'],str(self.home)):
            self.assertNotIn(term,raw)
        monitor.client.save(payload,case,ev)
        with self.assertRaises(ValueError):
            monitor.client.save(payload,case,ev)
        self.assertEqual(monitor.client.status()['confirmed'],0)

    def test_invalid_receipts(self):
        j=self.snapshot()['remaining'][0]
        events=self.generate(j)
        for bad in (events[:1]+events[3:],events[:-1],events+events[:1],
                    events[:2]+[dict(events[2],callId='wrong')]+events[3:],
                    events[:2]+[dict(events[2],sessionId='wrong')]+events[3:],
                    events[:2]+[dict(events[2],status='failed')]+events[3:],
                    events[:1]+[dict(events[1],name='Read')]+events[2:],
                    events[:3]+events[1:],events[:3]+events[4:]):
            with self.assertRaises(ValueError):
                extract(bad,j['qaId'],self.skill)
        r=self.snapshot()['records'][0]
        with self.assertRaises(ValueError):
            review_data(self.root,self.cfg,self.home,dict(r,imported=True),j,catalog())

    def test_offline_queue_identity_reject_retry(self):
        j=self.snapshot()['remaining'][0]
        self.generate(j)
        r=self.snapshot()['records'][0]
        data,ev,case=review_data(self.root,self.cfg,self.home,r,j,catalog())
        payload=make_report(data,ev,self.skill,'初检符合','预期一项，实测一项',self.cfg['SB_KEY'])
        agent={'agent':self.cfg['SB_AGENT']}
        c=Client(self.cfg,self.home)
        c.save(payload,case,ev)
        with patch.object(c,'call',side_effect=[agent,OSError('offline')]):
            self.assertEqual(c.report(j['qaId'],1)['pending'],1)
        c.db.close()
        reset(self.root,self.cfg['SB_AGENT'],self.home)
        c=Client(self.cfg,self.home)
        self.addCleanup(c.db.close)
        other=Client(dict(self.cfg,SB_KEY='another-test-only'),self.home)
        self.assertEqual(other.status()['pending'],0)
        other.db.close()
        self.assertEqual(c.status()['pending'],1)
        with patch.object(c,'call',return_value={'agent':'other'}) as call:
            with self.assertRaises(Rejected):c.flush()
            self.assertEqual(call.call_count,1)
        with patch.object(c,'call',side_effect=[agent,Rejected('HTTP 403')]):
            self.assertEqual(c.flush()['errors'],1)
        with patch.object(c,'call',side_effect=[agent,{'id':j['qaId']},agent]):
            self.assertEqual(c.flush(retry=True)['confirmed'],1)
            self.assertEqual(c.flush()['sent'],0)
        with self.assertRaises(ValueError):c.report(j['qaId'],1)

    def finish(self,reason):
        snap=self.snapshot()
        monitor=Monitor(self.root,self.cfg,self.home)
        try:
            return finalize(monitor,snap,reason)
        finally:
            monitor.close()

    def fake_api(self,op,data):
        if op=='ping':
            return dict(agent=self.cfg['SB_AGENT'])
        self.assertEqual(op,'report')
        return dict(id=data['id'],n=data['n'])

    def make_plan(self, times):
        self.cfg['times']=times
        write(self.root/'config.json',self.cfg)
        skills=read(SOURCE/'skills.json')
        write(self.root/'skills.json',skills)
        for skill in skills:
            entry=catalog()[skill['id']]
            path=self.home/'.workbuddy/skills'/skill['id']
            path.mkdir(parents=True,exist_ok=True)
            (path/'SKILL.md').write_text('test')
            write(path/'_skillhub_meta.json',entry)
        return self.snapshot()['remaining']

    def make_turns(self,jobs):
        for i,job in enumerate(jobs,1):
            self.skill=catalog()[job['skill']]
            self.generate(job,i)

    def write_failure(self,job,seq,detail,code='usage_limit_exceeded'):
        events=self.generate(job,seq)
        events[-1].update(stopReason='error',error=dict(code=code,additionalDetails=detail))
        (self.logs/f'{seq}.jsonl').write_text(
            '\n'.join(json.dumps(e,ensure_ascii=False) for e in (events[0],events[-1])),encoding='utf8')

    def test_automatic_completion_exactly_once_no_plaintext(self):
        jobs=self.snapshot()['remaining']
        self.make_turns(jobs[:1])
        with patch.object(Client,'call',side_effect=self.fake_api) as api:
            self.assertIn('1/2',self.finish('finished')[0])
            api.assert_not_called()
            self.generate(jobs[1],2)
            self.assertIn('未达到',self.finish(None)[0])
            api.assert_not_called()
            self.assertEqual(self.finish('finished')[1],0)
            self.assertEqual(api.call_count,2)
            payload=api.call_args.args[1]
            self.assertEqual(payload['result'],'初检符合')
            for secret in ('固定问题','本机测试答案',self.cfg['SB_KEY'],str(self.home)):
                self.assertNotIn(secret,json.dumps(payload,ensure_ascii=False))
            self.assertEqual(self.finish('check')[1],0)
            self.assertEqual(api.call_count,2)
        stats=read(self.root/'SB-auto.json')
        self.assertEqual(stats['statuses'],{'已提交':1,'重复测试':1})
        self.assertEqual(stats['completed'],2)
        self.assertEqual(len(list((self.root/'reports').glob('QA-*.json'))),1)

    def test_43_completed_then_credit_exhaustion(self):
        jobs=self.make_plan(10)
        self.make_turns(jobs[:43])
        with patch.object(Client,'call',side_effect=self.fake_api) as api:
            self.assertIn('43/50',self.finish('check')[0])
            api.assert_not_called()
            for detail in ('429 您的使用量已超出频率限制','免费额度已用完','免费次数已用尽','可用积分：0.5'):
                self.write_failure(jobs[43],44,detail)
                self.assertIn('未达到',self.finish('check')[0])
                api.assert_not_called()
            self.write_failure(jobs[43],44,'当前账户积分已用完，请充值。')
            self.assertTrue(self.snapshot()['records'][-1]['creditsExhausted'])
            self.assertIn('积分耗尽',self.finish('check')[0])
            self.assertEqual(api.call_count,6)
            self.assertTrue(all(x.args[1]['result']=='初检异常' for x in api.call_args_list[1:]))
        stats=read(self.root/'SB-auto.json')
        self.assertEqual(stats['statuses'],{'已提交':5,'重复测试':38,'调用失败':1})
        self.assertEqual(stats['completed'],43)
        self.assertEqual(stats['confirmed'],5)

    def test_credit_code_and_queue_survive_ping_failure(self):
        jobs=self.make_plan(3)
        self.make_turns(jobs[:5])
        self.write_failure(jobs[5],6,'','INSUFFICIENT_CREDITS')
        snap=self.snapshot()
        self.assertTrue(snap['records'][-1]['creditsExhausted'])
        self.assertEqual(snap['remaining'][0]['attempt'],2)
        with patch.object(Client,'call',side_effect=OSError('offline')) as api:
            self.assertEqual(self.finish('credits')[1],2)
            self.assertEqual(api.call_count,1)
        self.assertEqual(read(self.root/'SB-auto.json')['pending'],5)
        reset(self.root,self.cfg['SB_AGENT'],self.home)
        with patch.object(Client,'call',side_effect=self.fake_api) as api:
            c=Client(self.cfg,self.home)
            self.addCleanup(c.db.close)
            self.assertEqual(c.status()['pending'],5)
            self.assertEqual(c.flush()['confirmed'],5)
            self.assertEqual(api.call_count,6)

    def test_missing_rule_or_invalid_evidence_is_not_submitted(self):
        settings=read(self.root/'skills.json')
        settings[0].pop('re')
        write(self.root/'skills.json',settings)
        jobs=self.snapshot()['remaining']
        self.make_turns(jobs)
        with patch.object(Client,'call') as api:
            self.finish('finished')
            self.assertEqual(read(self.root/'SB-auto.json')['statuses']['待验收'],1)
            write(self.meta,dict(self.skill,version='wrong'))
            self.finish('finished')
            self.assertEqual(read(self.root/'SB-auto.json')['statuses'],{'待核验':2})
            api.assert_not_called()

    def test_launch_stop_resume_and_finish_without_real_client(self):
        self.make_turns(self.snapshot()['remaining'])
        self.addCleanup(os.chdir,Path.cwd())
        fake_windows={'win32event':SimpleNamespace(CreateMutex=lambda *a:object()),
                      'win32api':SimpleNamespace(GetLastError=lambda:0)}
        with patch.dict(os.environ,self.env), patch.dict(sys.modules,fake_windows), \
             patch.object(launcher,'ROOT',self.root), patch.object(Path,'home',return_value=self.home), \
             patch.object(Client,'call',side_effect=self.fake_api) as api, \
             patch.object(launcher.runpy,'run_path',side_effect=[SystemExit(),{'finish_reason':'finished'}]) as runner:
            with patch.object(sys,'argv',['launcher.py','--resume']):
                self.assertEqual(launcher.main(),0)
            self.assertEqual([x.args[0] for x in api.call_args_list],['ping'])
            with patch.object(sys,'argv',['launcher.py','--resume']):
                self.assertEqual(launcher.main(),0)
            with patch.object(sys,'argv',['launcher.py','--finish']):
                self.assertEqual(launcher.main(),0)
            self.assertEqual(runner.call_count,2)
            self.assertEqual([x.args[0] for x in api.call_args_list].count('report'),1)

    def test_manual_draft_is_not_sent_and_rejection_stops_batch(self):
        jobs=self.make_plan(1)
        self.make_turns(jobs)
        row=self.snapshot()['records'][0]
        job=next(j for j in jobs if j['id']==row['id'])
        data,ev,case=review_data(self.root,self.cfg,self.home,row,job,catalog())
        payload=make_report(data,ev,catalog()[job['skill']],'初检符合','手工草稿',self.cfg['SB_KEY'])
        client=Client(self.cfg,self.home)
        self.addCleanup(client.db.close)
        client.save(payload,case,ev)
        with patch.object(Client,'call',side_effect=[{'agent':self.cfg['SB_AGENT']},Rejected('HTTP 400')]) as api:
            self.assertEqual(self.finish('finished')[1],2)
            self.assertNotEqual(api.call_args.args[1]['id'],payload['id'])
            self.assertEqual(api.call_count,2)
        self.assertEqual(client.status(),dict(prepared=5,confirmed=0,pending=4,errors=1))
        with patch.object(Client,'call',side_effect=self.fake_api) as api:
            self.assertEqual(client.flush()['sent'],0)
            self.assertEqual(client.flush(retry=True)['sent'],4)
            self.assertEqual(client.status()['confirmed'],4)
            self.assertEqual(self.finish('check')[1],0)
            self.assertEqual(api.call_count,6)
        self.assertEqual(read(self.root/'SB-auto.json')['statuses'],{'已提交':4,'已保存':1})

    def test_wrong_response_id(self):
        c=Client(self.cfg,self.home)
        self.addCleanup(c.db.close)
        with patch('skillboard.reporter.build_opener') as op:
            op.return_value.open.return_value.__enter__.return_value.read.return_value=b'{"id":"wrong"}'
            with self.assertRaises(OSError):c.call('report',{'id':'known'})


if __name__=='__main__':
    unittest.main()

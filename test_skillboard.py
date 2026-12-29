"""Offline integration tests. No real WorkBuddy account, keys or API calls."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from launcher import reset, TEXT_OUTPUTS, JSON_OUTPUTS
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

    def test_wrong_response_id(self):
        c=Client(self.cfg,self.home)
        self.addCleanup(c.db.close)
        with patch('skillboard.reporter.build_opener') as op:
            op.return_value.open.return_value.__enter__.return_value.read.return_value=b'{"id":"wrong"}'
            with self.assertRaises(OSError):c.call('report',{'id':'known'})


if __name__=='__main__':
    unittest.main()

"""Offline integration tests. No real WorkBuddy account, keys or API calls."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import ssl
import subprocess
import tempfile
import sys
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import board
import launcher
from wb_log_status import describe
from launcher import reset, TEXT_OUTPUTS, JSON_OUTPUTS
from skillboard.auto import finalize
from skillboard.evidence import extract, make_report
from skillboard.integration import (Monitor, catalog, local_context, preflight, read,
                                    review_data, write)
from skillboard.reporter import Client, Rejected, ServiceError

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

    def launch_for_check(self,*args,online=False):
        self.addCleanup(os.chdir,Path.cwd())
        fake_windows={'win32event':SimpleNamespace(CreateMutex=lambda *a:object()),
                      'win32api':SimpleNamespace(GetLastError=lambda:0)}
        output=io.StringIO()
        with patch.dict(os.environ,self.env), patch.dict(sys.modules,fake_windows), \
             patch.object(launcher,'ROOT',self.root), patch.object(Path,'home',return_value=self.home), \
             patch.object(Client,'call',side_effect=self.fake_api if online else OSError('offline')) as api, \
             patch.object(launcher.runpy,'run_path',side_effect=SystemExit()) as runner, \
             patch.object(sys,'argv',['launcher.py',*args]), redirect_stdout(output):
            rc=launcher.main()
        self.assertNotIn(self.cfg['SB_KEY'],output.getvalue())
        return rc,output.getvalue(),api,runner

    def test_json_hints_and_secret_redaction(self):
        path=self.root/'config.json'
        key=self.cfg['SB_KEY']
        for source,hint in [
            ('', '文件为空'),
            ('{\n"SB_KEY":"'+key+'",\n}', '多余的逗号'),
            ('{\n"SB_KEY":"'+key+'"\n"times":2}', '缺英文逗号'),
            ('{"SB_KEY":"'+key+'，', '结束双引号'),
            ('{"times"：2}', '半角'),
            ('{\n<<<<<<< HEAD\n=======\n>>>>>>> main\n}', '合并冲突'),
        ]:
            with self.subTest(hint=hint):
                path.write_text(source,encoding='utf-8-sig')
                rc,msg,api,runner=self.launch_for_check()
                self.assertEqual(rc,1)
                self.assertRegex(msg,r'config\.json 第 \d+ 行，第 \d+ 列')
                self.assertIn(hint,msg)
                self.assertNotIn('JSONDecodeError',msg)
                api.assert_not_called()
                runner.assert_not_called()
                self.assertEqual(path.read_text(encoding='utf-8-sig'),source)
        path.write_bytes(b'\xff\xfe{\x00')
        self.assertIn('UTF-8',self.launch_for_check('--check-config')[1])
        self.assertEqual(read(self.root/'batch.json'),self.batch)

    def test_invalid_start_does_not_clear_results(self):
        files=[self.root/'run.log',self.root/'records.json',self.root/'WB700-live.csv']
        for f in files:
            f.write_bytes(b'previous')
        for path,args in [(self.root/'skills.json',()),(self.meta,()),(self.root/'batch.json',('--resume',))]:
            original=path.read_bytes()
            path.write_text('{\n"bad":\n}',encoding='utf-8')
            rc,msg,api,runner=self.launch_for_check(*args)
            self.assertEqual(rc,1)
            self.assertIn(path.name+' 第 3 行，第 1 列',msg)
            self.assertEqual(path.read_text(encoding='utf-8'),'{\n"bad":\n}')
            api.assert_not_called()
            runner.assert_not_called()
            path.write_bytes(original)
        rc,_,api,runner=self.launch_for_check()
        self.assertEqual(rc,1)
        api.assert_called_once_with('ping',{})
        runner.assert_not_called()
        self.assertEqual(read(self.root/'batch.json'),self.batch)
        for f in files:
            self.assertEqual(f.read_bytes(),b'previous')

    def test_check_start_is_non_destructive_and_never_runs_workbuddy(self):
        files=[self.root/n for n in (*TEXT_OUTPUTS,*JSON_OUTPUTS,'WB-active.json','batch.json','config.json')]
        (self.root/'run.log').write_bytes(b'previous')
        (self.root/'WB.stop').touch()
        before=[f.read_bytes() for f in files]
        rc,msg,api,runner=self.launch_for_check('--check-start',online=True)
        self.assertEqual(rc,0,msg)
        self.assertIn('启动自检通过',msg)
        api.assert_called_once_with('ping',{})
        runner.assert_not_called()
        self.assertTrue((self.root/'WB.stop').exists())
        self.assertEqual([f.read_bytes() for f in files],before)

    def test_io_errors_name_safe_target_and_stop_before_reset(self):
        (self.root/'run.log').write_bytes(b'previous')
        with patch.object(launcher,'check_outputs',side_effect=PermissionError(
                13,self.cfg['SB_KEY'],str(self.root/'WB700-live.csv'))):
            rc,msg,_,runner=self.launch_for_check(online=True)
        self.assertEqual(rc,1)
        self.assertIn('WB700-live.csv',msg)
        self.assertIn('访问被拒绝',msg)
        self.assertNotIn(str(self.root),msg)
        runner.assert_not_called()
        self.assertEqual((self.root/'run.log').read_bytes(),b'previous')
        self.assertEqual(read(self.root/'batch.json'),self.batch)
        self.assertIn('空间不足',launcher.io_hint(OSError(28,'private')))

    def test_ping_recovers_from_service_outage_and_timeout_only(self):
        client=Client(self.cfg,self.home)
        self.addCleanup(client.db.close)
        response=io.BytesIO(json.dumps({'agent':self.cfg['SB_AGENT']}).encode())
        error=HTTPError('https://example.invalid',503,'private',{'Retry-After':'3'},None)
        output=io.StringIO()
        with patch('skillboard.reporter.build_opener') as op, patch('skillboard.reporter.time.sleep') as sleep, \
                redirect_stdout(output):
            op.return_value.open.side_effect=[URLError(TimeoutError(self.cfg['SB_KEY'])),error,response]
            self.assertEqual(client.ping(),self.cfg['SB_AGENT'])
            self.assertEqual([x.args[0] for x in sleep.call_args_list],[1,3])
            self.assertEqual(op.return_value.open.call_count,3)
            self.assertTrue(all(x.args[0].full_url.endswith('/ping') for x in op.return_value.open.call_args_list))
            self.assertIn('超时',output.getvalue())
            self.assertIn('503',output.getvalue())
            self.assertNotIn(self.cfg['SB_KEY'],output.getvalue())
            op.return_value.open.side_effect=TimeoutError('uncertain')
            with self.assertRaisesRegex(ServiceError,'超时'):
                client.call('report',{'id':'test'})
            self.assertEqual(op.return_value.open.call_count,4)

    def test_dns_failure_stops_after_three_checks_and_never_discloses_key(self):
        client=Client(self.cfg,self.home)
        self.addCleanup(client.db.close)
        with patch('skillboard.reporter.build_opener') as op, patch('skillboard.reporter.time.sleep') as sleep:
            op.return_value.open.side_effect=URLError(socket.gaierror(11001,self.cfg['SB_KEY']))
            with self.assertRaisesRegex(ServiceError,'DNS') as caught:
                client.ping()
            self.assertNotIn(self.cfg['SB_KEY'],str(caught.exception))
            self.assertEqual(op.return_value.open.call_count,3)
            self.assertEqual(sleep.call_count,2)
        with patch.object(Client,'ping',side_effect=caught.exception):
            rc,msg,_,runner=self.launch_for_check()
        self.assertEqual(rc,1)
        self.assertIn('SkillBoard 身份检查失败',msg)
        self.assertIn('DNS',msg)
        self.assertIn('原批次未清空',msg)
        runner.assert_not_called()
        self.assertEqual(read(self.root/'batch.json'),self.batch)

    def test_permanent_ping_errors_are_not_retried(self):
        client=Client(self.cfg,self.home)
        self.addCleanup(client.db.close)
        private=self.cfg['SB_KEY']
        cases=[
            (URLError(ssl.SSLCertVerificationError(private)),ServiceError,'证书'),
            (HTTPError('https://example.invalid',401,private,{},None),Rejected,'401'),
            (HTTPError('https://example.invalid',429,private,{'Retry-After':'120'},None),ServiceError,'429'),
            (io.BytesIO(private.encode()),ServiceError,'JSON'),
            (io.BytesIO(b'{"ok":false}'),ServiceError,'有效回执'),
            (io.BytesIO(b'{"agent":"other"}'),Rejected,'身份不符'),
        ]
        for reply,kind,hint in cases:
            with self.subTest(hint=hint),patch('skillboard.reporter.build_opener') as op, \
                    patch('skillboard.reporter.time.sleep') as sleep:
                op.return_value.open.side_effect=[reply]
                with self.assertRaisesRegex(kind,hint) as caught:
                    client.ping()
                self.assertNotIn(private,str(caught.exception))
                sleep.assert_not_called()
                op.return_value.open.assert_called_once()

    def test_offline_check_and_fresh_start_ignore_damaged_old_batch(self):
        (self.root/'batch.json').write_bytes(b'{')
        (self.root/'run.log').write_bytes(b'previous')
        rc,msg,api,runner=self.launch_for_check('--check-config')
        self.assertEqual(rc,0)
        self.assertIn('离线检查通过',msg)
        api.assert_not_called()
        runner.assert_not_called()
        self.assertEqual((self.root/'batch.json').read_bytes(),b'{')
        self.assertEqual((self.root/'run.log').read_bytes(),b'previous')
        rc,msg,api,runner=self.launch_for_check(online=True)
        self.assertEqual(rc,0,msg)
        api.assert_called_once_with('ping',{})
        runner.assert_called_once()
        self.assertNotEqual(read(self.root/'batch.json')['tag'],self.batch['tag'])
        self.assertNotIn(b'previous',(self.root/'run.log').read_bytes())

    def test_repeated_question_and_limited_payload(self):
        jobs=self.snapshot()['remaining']
        for i,j in enumerate(jobs,1):
            self.generate(j,i)
        snap=self.snapshot()
        self.assertEqual(len(snap['records']),2)
        self.assertTrue(all(r['result'].startswith('初检符合') for r in snap['records']))
        monitor=Monitor(self.root,self.cfg,self.home)
        self.addCleanup(monitor.close)
        self.assertEqual([e['status'] for e in monitor.collect(snap)],['待验收','待验收'])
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
        with patch.object(c,'call',side_effect=[agent,{'id':j['qaId'],'duplicate':True},agent]):
            received=c.flush(retry=True)
            self.assertEqual((received['confirmed'],received['added'],received['duplicates']),(1,0,1))
            self.assertTrue(c.acknowledgement(j['qaId'],1)['duplicate'])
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
        return dict(id=data['id'],n=data['n'],duplicate=False)

    def make_plan(self, times):
        self.cfg['times']=times
        write(self.root/'config.json',self.cfg)
        # These scenarios simulate five skills regardless of the local test plan.
        skills=[dict(id=s['key'],name=s['name'],input='固定问题'+s['name'],
                     expected='预期答案',re='预期答案') for s in list(catalog().values())[:5]]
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

    def test_quota_reset_with_parenthesized_utc_offset(self):
        job=self.snapshot()['remaining'][0]
        self.write_failure(job,1,'用量已超出频率限制，但不用担心，将于 2027-01-01 09:35:33 (UTC+8) 重置')
        snap=self.snapshot()
        failed=snap['records'][0]
        self.assertEqual(failed['quotaResetAt'],1798767333000)
        self.assertFalse(failed['creditsExhausted'])
        self.assertEqual(snap['remaining'][0]['attempt'],2)

    def test_quota_same_session_continuation_and_real_bill(self):
        job=self.snapshot()['remaining'][0]
        events=self.generate(job)
        refused=dict(events[-1],stopReason='error',timestamp=events[0]['timestamp']+1,
                     id='terminal-1',error=dict(code='usage_limit_exceeded',
                     additionalDetails='429 您的使用量已超出频率限制，将在 2026-12-30 21:31:21 UTC+8 重置'))
        log=self.logs/'1.jsonl'
        def save(seq):
            log.write_text('\n'.join(json.dumps(e,ensure_ascii=False) for e in seq)+'\n',encoding='utf8')
        save([events[0],refused])
        snap=self.snapshot()
        failed=snap['records'][0]
        self.assertEqual((failed['quotaToken'],failed['quotaResetAt']),('terminal-1',1798637481000))
        self.assertFalse(failed['creditsExhausted'])
        self.assertEqual((snap['remaining'][0]['id'],snap['remaining'][0]['attempt']),(job['id'],2))
        watch=Monitor(self.root,self.cfg,self.home)
        self.addCleanup(watch.close)
        self.assertEqual(watch.collect(snap)[0]['status'],'免费限额中断')
        retry=dict(events[0],timestamp=refused['timestamp'],content=[dict(text='请继续执行任务')])
        events[-2]['providerData']=dict(model="hy4.1-flash",rawUsage=dict(credit=1.5))
        # Some clients append a tool call before producing a new terminal.
        save([events[0],refused,events[1]])
        pending=self.snapshot()['records'][0]
        self.assertFalse(pending['done'])
        self.assertTrue(pending['startedWork'])
        self.assertFalse(pending['error'])
        save([events[0],refused]+events[1:])
        self.assertEqual(self.snapshot()['records'][0]['count'],1)
        save([events[0],refused,retry]+events[1:])
        updated=self.snapshot()
        done=updated['records'][0]
        self.assertEqual((done['done'],done['credits'],done['count'],done['answer']),(True,1.5,1,'本机测试答案'))
        self.assertNotIn('quotaToken',done)
        self.assertEqual(watch.collect(updated)[0]['status'],'待验收')
        self.assertNotIn(job['id'],[j['id'] for j in updated['remaining']])
        # Never retry a refusal after a tool call or a recorded charge.
        save(events[:-1]+[refused])
        self.assertNotIn('quotaToken',self.snapshot()['records'][0])
        other=dict(refused,error=dict(code='other_error',message='429'))
        save([events[0],other])
        self.assertNotIn('quotaToken',self.snapshot()['records'][0])

    def test_pending_marker_split_across_blocks_and_nested_log(self):
        job=self.snapshot()['remaining'][0]
        write(self.root/'WB-active.json',dict(tag=self.batch['tag'],active={
            job['id']:dict(attempt=1,paid=True,hy=True)},retry_at={}))
        events=self.generate(job)
        (self.logs/'1.jsonl').unlink()
        folder=self.logs/'sessions'
        folder.mkdir()
        path=folder/'turn.jsonl'
        # An unrelated marker in the context must never identify the user turn.
        body=events[0]['content'][0]['text']
        cut=body.index('【CX')+4
        events[0]['content']=[dict(text='【CXB-001】'+self.batch['tag']+' unrelated'),
                              dict(text=body[:cut]),dict(text=body[cut:])]
        def save(seq):
            path.write_text('\n\n'.join(json.dumps(e,ensure_ascii=True) for e in seq)+'\n',
                            encoding='utf-8-sig')
        save(events[:1])
        partial=self.snapshot()
        self.assertEqual(partial['pendingJob'],job)
        self.assertEqual(partial['records'][0]['input'],job['prompt'])
        self.assertFalse(partial['records'][0]['startedWork'])
        save(events)
        finished=self.snapshot()
        self.assertNotIn('pendingJob',finished)
        self.assertEqual(len(finished['records']),1)
        data,ev,case=review_data(self.root,self.cfg,self.home,finished['records'][0],job,catalog())
        self.assertEqual(data['id'],job['qaId'])
        self.assertEqual(ev['receiptId'],'receipt1')

    def test_missing_progress_explains_credit_state_and_preserves_reservation(self):
        job=self.snapshot()['remaining'][0]
        for clicked in (False,True):
            state=dict(tag=self.batch['tag'],active={job['id']:dict(
                attempt=1,paid=True,hy=True,uiCredit=clicked)},retry_at={})
            write(self.root/'WB-active.json',state)
            result=subprocess.run(['node','WB700.cjs','--check-progress'],cwd=self.root,
                                  env=self.env,capture_output=True,encoding='utf8')
            self.assertEqual(result.returncode,1)
            self.assertIn('JSONL 文件 0 个',result.stderr)
            self.assertIn('勿重复点击' if clicked else '打开原会话',result.stderr)
            self.assertNotIn(job['prompt'],result.stderr)
            self.assertEqual(read(self.root/'WB-active.json'),state)

    def reserved_log(self):
        job=self.snapshot()['remaining'][0]
        write(self.root/'WB-active.json',dict(tag=self.batch['tag'],active={
            job['id']:dict(attempt=1,paid=True,hy=True)},retry_at={}))
        return job

    def recover_logs(self):
        return json.loads(subprocess.check_output(['node','WB700.cjs','--snapshot','--recover-logs'],
                                                  cwd=self.root,env=self.env))

    def test_recover_finished_deep_old_log_and_keep_on_normal_polls(self):
        job=self.reserved_log()
        self.generate(job)
        folder=self.logs.parent/'test-WorkBuddy-2000-01-01-demo'/'sessions'/'nested'/'messages'
        folder.mkdir(parents=True)
        log=folder/'case.JSONL'
        (self.logs/'1.jsonl').rename(log)
        os.utime(log,(946684800,946684800))
        before=read(self.root/'WB-active.json')
        self.assertFalse(self.snapshot()['records'])
        out=subprocess.check_output(['node','WB700.cjs','--check-progress'],cwd=self.root,
                                    env=self.env,encoding='utf8')
        self.assertIn('找回旧时间日志 1 条',out)
        self.assertIn('已核验技能调用 1 次',out)
        self.assertNotIn(job['prompt'],out)
        self.assertEqual(read(self.root/'WB-active.json'),before)
        recovered=self.recover_logs()
        self.assertEqual(len(recovered['records']),1)
        self.assertNotIn(job['id'],[j['id'] for j in recovered['remaining']])
        row=recovered['records'][0]
        self.assertEqual(row['log'],str(log))
        self.assertEqual(row['qaId'],job['qaId'])
        self.assertEqual(self.snapshot()['records'],[row])
        data,ev,case=review_data(self.root,self.cfg,self.home,row,job,catalog())
        self.assertEqual(ev['receiptId'],'receipt1')
        self.assertEqual(data['id'],job['qaId'])

    def test_recover_does_not_accept_old_wrong_qa_or_unrelated_response(self):
        job=self.reserved_log()
        self.generate(dict(job,prompt=job['prompt'].replace(job['qaId'],'QA-'+'0'*32)))
        self.generate(dict(job,prompt=job['prompt'].replace(self.batch['tag'],'other')),2)
        for file in self.logs.glob('*.jsonl'):
            os.utime(file,(946684800,946684800))
        snap=self.recover_logs()
        self.assertFalse(snap['records'])
        self.assertIn(job['id'],snap['recovery']['traces'])
        self.assertIn(job['id'],read(self.root/'WB-active.json')['active'])

    def test_profile_log_recovery_keeps_original_evidence_checks(self):
        job=self.reserved_log()
        self.generate(job)
        folder=self.home/'.workbuddy'/('user-'+'a'*36+'-personal')/'projects'/'demo'
        folder.mkdir(parents=True)
        log=folder/'case.jsonl'
        (self.logs/'1.jsonl').rename(log)
        row=self.recover_logs()['records'][0]
        data,ev,case=review_data(self.root,self.cfg,self.home,row,job,catalog())
        self.assertEqual(data['id'],job['qaId'])
        outside=self.home/'.workbuddy'/'other'/'projects'/'case.jsonl'
        outside.parent.mkdir(parents=True)
        shutil.copyfile(log,outside)
        with self.assertRaisesRegex(ValueError,'仅接受当前用户'):
            review_data(self.root,self.cfg,self.home,row,job,catalog(),outside)

    def test_index_diagnostic_is_read_only_and_never_a_receipt(self):
        job=self.reserved_log()
        db=self.home/'.workbuddy'/'workbuddy.db'
        self.assertIn('未找到',describe(self.home,self.batch['start']))
        self.assertFalse(db.exists())
        conn=sqlite3.connect(db)
        with conn:
            conn.execute('CREATE TABLE sessions (created_at INTEGER, transport TEXT, status TEXT, title TEXT)')
            conn.executemany("INSERT INTO sessions VALUES (?,?,'completed',?)",
                             [(0,'local','old'),(self.batch['start'],'cloud',job['prompt'])])
        conn.close()
        before=db.read_bytes()
        result=describe(self.home,self.batch['start'])
        self.assertIn('云端 1',result)
        self.assertIn('本地 0',result)
        self.assertNotIn(job['prompt'],result)
        self.assertEqual(db.read_bytes(),before)
        self.assertFalse(self.recover_logs()['records'])

    def test_5142_linked_clock_is_not_an_extra_question(self):
        job=self.snapshot()['remaining'][0]
        first,*later=self.generate(job)
        first.update(id='question',providerData=dict(conversationRequestId='request'))
        meta=dict(isMeta=True,startsNewUserRequest=False,conversationRequestId='request',
                  __codebuddyAttachedContext=True,__codebuddyPromptContextFor='question')
        clock=dict(type='input_text',text='<system-reminder>\n<additional-data>\n'
                   '<current_time>\nThursday, December 31, 2026 at 09:03:47 GMT+8\n</current_time>\n'
                   '</additional-data>\n</system-reminder>')
        extra=dict(first,id='clock',parentId='question',providerData=meta,content=[clock])
        def replay(seq):
            (self.logs/'1.jsonl').write_text('\n'.join(json.dumps(e) for e in seq),encoding='utf8')
            return self.snapshot()
        for invalid in (dict(extra,parentId='wrong'),dict(extra,sessionId='other'),
                        dict(extra,providerData=dict(meta,startsNewUserRequest=True)),
                        dict(extra,content=[clock,dict(text='另一问题')]),
                        dict(extra,content=[dict(clock,text=clock['text']+'新问题')])):
            seq=[first,invalid,*later]
            self.assertEqual(replay(seq)['records'][0]['count'],0)
            with self.assertRaises(ValueError):
                extract(seq,job['qaId'],self.skill)
        refusal=dict(later[-1],stopReason='error',id='refusal',error=dict(code='usage_limit_exceeded'))
        self.assertEqual(replay([first,extra,refusal])['records'][0]['quotaToken'],'refusal')
        snap=replay([first,extra,*later])
        row=snap['records'][0]
        self.assertEqual((row['count'],row['receipt'],row['answer']),(1,'receipt1','本机测试答案'))
        self.assertNotIn(job['id'],[j['id'] for j in snap['remaining']])
        self.assertFalse(snap['incomplete'])
        review_data(self.root,self.cfg,self.home,row,job,catalog())

    def test_credit_button_appends_workbuddy_5132_query_after_refusal(self):
        job=self.snapshot()['remaining'][0]
        events=self.generate(job)
        refused=dict(type='acp-terminal-state',stopReason='error',id='limit',
                     error=dict(code='usage_limit_exceeded'),timestamp=events[0]['timestamp']+1)
        msg='<user_query>请继续完成未完成的任务。</user_query>'
        extra=dict(type='input_text',text='<system-reminder data-role="additional-data">\n<current_time>10:18</current_time>\n</system-reminder>')
        retry=dict(events[0],timestamp=refused['timestamp'],content=[extra,dict(type='input_text',text=msg)])
        events[1]['providerData']=dict(model='hy4.1-flash',rawUsage=dict(credit=0.64))
        events[-2]['providerData']=dict(model='hy4.1-flash',rawUsage=dict(credit=0.07))
        def replay(user,terminal):
            log=self.logs/'1.jsonl'
            seq=[events[0],terminal,user]+events[1:]
            log.write_text('\n'.join(json.dumps(e,ensure_ascii=False) for e in seq)+'\n',encoding='utf8')
            return self.snapshot()
        for other in (dict(retry,sessionId='unrelated'),
                      dict(retry,content=[dict(text=msg+'另一个问题')]),
                      dict(retry,content=[dict(text=msg),dict(text='另一个问题')])):
            self.assertEqual(replay(other,refused)['records'][0]['count'],0)
        self.assertEqual(replay(retry,events[-1])['records'][0]['count'],0)
        snap=replay(retry,refused)
        # Force the previously cached bad row to be reparsed on upgrade.
        cache=read(self.root/'WB700-cache.json')
        for entry in cache.values():
            entry['stamp']='skills-v4-'+entry['stamp'].split('-',2)[2]
            entry['row'].update(count=0,answer='',receipt='')
        write(self.root/'WB700-cache.json',cache)
        snap=self.snapshot()
        row=snap['records'][0]
        self.assertEqual((row['count'],row['receipt'],row['answer'],row['credits']),(1,'receipt1','本机测试答案',0.71))
        self.assertNotIn(row['id'],[x['id'] for x in snap['remaining']])
        watch=Monitor(self.root,self.cfg,self.home)
        self.addCleanup(watch.close)
        self.assertEqual(watch.collect(snap)[0]['status'],'待验收')
        from skillboard.auto import completion
        self.assertEqual(completion(watch,snap)[0],1)
        for invalid in (dict(retry,sessionId='wrong'),dict(retry,timestamp=1),
                        dict(retry,content=[dict(text=msg+'附加问题')])):
            with self.assertRaises(ValueError):
                extract([events[0],refused,invalid]+events[1:],job['qaId'],self.skill)
        with self.assertRaises(ValueError):
            extract([events[0],events[1],refused,retry]+events[1:],job['qaId'],self.skill)
        with self.assertRaisesRegex(ValueError,'计费'):
            review_data(self.root,self.cfg,self.home,dict(row,credits=0),job,catalog())

    def test_billed_turn_with_no_skill_does_not_use_a_planned_slot(self):
        jobs=self.snapshot()['remaining']
        events=self.generate(jobs[0])
        events[-2]['providerData']=dict(model='hy4.1-flash',rawUsage=dict(credit=0.5))
        log=self.logs/'1.jsonl'
        missed=[events[0],events[-2],events[-1]]
        log.write_text('\n'.join(json.dumps(e,ensure_ascii=False) for e in missed)+'\n',encoding='utf8')
        self.generate(jobs[1],2)
        snap=self.snapshot()
        self.assertTrue(snap['records'][0].get('retryIncomplete'))
        self.assertEqual([(j['id'],j['attempt']) for j in snap['remaining']],[(jobs[0]['id'],2)])
        with patch.object(Client,'call',side_effect=self.fake_api) as api:
            self.assertIn('1/2',self.finish('finished')[0])
            api.assert_not_called()
            self.generate(jobs[0],3)
            self.assertIn('2/2',self.finish('finished')[0])
            self.assertEqual(self.snapshot()['remaining'],[])
            self.assertEqual(self.snapshot()['incomplete'],[])
        self.assertEqual(read(self.root/'SB-auto.json')['completed'],2)

    def run_manual(self,answer='SEND',service=None,busy=False):
        windows={'win32event':SimpleNamespace(CreateMutex=lambda *args:object()),
                 'win32api':SimpleNamespace(GetLastError=lambda:183 if busy else 0)}
        output=io.StringIO()
        with patch.dict(os.environ,self.env),patch.dict(sys.modules,windows), \
                patch.object(board,'ROOT',self.root),patch.object(Path,'home',return_value=self.home), \
                patch.object(sys,'argv',['board.py','submit-completed']), \
                patch('builtins.input',side_effect=answer if callable(answer) else lambda _:answer) as prompt, \
                patch.object(Client,'call',side_effect=service or self.fake_api) as api,redirect_stdout(output):
            rc=board.cli()
        text=output.getvalue()
        self.assertNotIn(self.cfg['SB_KEY'],text)
        self.assertNotIn('本机测试答案',text)
        return rc,text,prompt,api

    def test_submit_interrupted_359_ready_and_8_unverified(self):
        jobs=self.make_plan(75)
        self.make_turns(jobs[:359])
        for i,job in enumerate(jobs[359:367],360):
            self.skill=catalog()[job['skill']]
            events=self.generate(job,i)
            events[1].update(name='Read',arguments={'file_path':'C:/.workbuddy/skills/'+job['skill']+'/SKILL.md'})
            events[2].update(name='Read',output={'text':job['skill']})
            (self.logs/f'{i}.jsonl').write_text('\n'.join(json.dumps(e) for e in events),encoding='utf8')
        (self.root/'WB.stop').write_text('stop')
        (self.root/'run.log').write_text('interrupted')
        keep=['batch.json','WB-active.json','WB.stop','run.log','config.json','skills.json']
        before=[(self.root/f).read_bytes() for f in keep]
        rc,msg,prompt,api=self.run_manual()
        self.assertEqual(rc,0,msg)
        prompt.assert_called_once()
        self.assertIn('待验收 359 条，待核验 8 条',msg)
        self.assertIn('本次可提交 359 条',msg)
        self.assertIn('平台回执 359/359',msg)
        reports=[c.args[1] for c in api.call_args_list if c.args[0]=='report']
        self.assertEqual(len(reports),359)
        self.assertEqual({p['id'] for p in reports},{j['qaId'] for j in jobs[:359]})
        self.assertTrue(all(p['n']==1 for p in reports))
        self.assertEqual(read(self.root/'SB-auto.json')['statuses'],{'已提交':359,'待核验':8})
        self.assertEqual([ (self.root/f).read_bytes() for f in keep],before)
        rc,msg,prompt,api=self.run_manual()
        self.assertIn('本次可提交 0 条',msg)
        prompt.assert_not_called()
        api.assert_not_called()

    def test_submit_cancel_busy_and_changed_preview_never_upload(self):
        self.generate(self.snapshot()['remaining'][0])
        rc,msg,prompt,api=self.run_manual(answer='')
        api.assert_not_called()
        self.assertIn('已取消',msg)
        self.assertFalse((self.root/'reports').exists())
        with self.assertRaisesRegex(ValueError,'仍在运行'):
            self.run_manual(busy=True)
        def change(_):
            (self.logs/'1.jsonl').write_text('',encoding='utf8')
            return 'SEND'
        with self.assertRaisesRegex(ValueError,'原始证据发生变化'):
            self.run_manual(answer=change,service=self.fail)
        self.assertFalse((self.root/'reports').exists())

    def test_submit_partial_then_resume_automatic_only_submits_new_records(self):
        jobs=self.snapshot()['remaining']
        self.generate(jobs[0])
        def duplicate(op,data):
            ack=self.fake_api(op,data)
            if op=='report':ack['duplicate']=True
            return ack
        rc,msg,_,_=self.run_manual(service=duplicate)
        self.assertIn('本次新增 0 次，平台重复回执 1 条',msg)
        self.assertEqual(self.snapshot()['remaining'],jobs[1:])
        self.generate(jobs[1],2)
        with patch.object(Client,'call',side_effect=self.fake_api) as api:
            self.assertEqual(self.finish('finished')[1],0)
        self.assertEqual([c.args[1]['id'] for c in api.call_args_list if c.args[0]=='report'],[jobs[1]['qaId']])

    def test_submit_interrupted_upload_requires_flush_and_does_not_repeat(self):
        jobs=self.snapshot()['remaining']
        self.make_turns(jobs)
        def fail_second(op,data):
            if op=='report' and data['id']==jobs[1]['qaId']:
                raise OSError('interrupted')
            return self.fake_api(op,data)
        rc,msg,_,_=self.run_manual(service=fail_second)
        self.assertEqual(rc,2)
        self.assertIn('待补报 1 条',msg)
        rc,msg,prompt,api=self.run_manual()
        self.assertIn('flush.bat',msg)
        prompt.assert_not_called()
        api.assert_not_called()
        client=Client(self.cfg,self.home)
        self.addCleanup(client.db.close)
        with patch.object(client,'call',side_effect=self.fake_api) as api:
            self.assertEqual(client.flush()['confirmed'],2)
        self.assertEqual([c.args[1]['id'] for c in api.call_args_list if c.args[0]=='report'],[jobs[1]['qaId']])

    def test_submit_wrong_identity_and_hand_saved_report_never_upload(self):
        jobs=self.snapshot()['remaining']
        self.generate(jobs[0])
        with self.assertRaisesRegex(Rejected,'身份不符'):
            self.run_manual(service=lambda op,data:{'agent':'other'})
        client=Client(self.cfg,self.home)
        self.addCleanup(client.db.close)
        self.assertEqual(client.status()['pending'],0)
        row=self.snapshot()['records'][0]
        data,ev,case=review_data(self.root,self.cfg,self.home,row,jobs[0],catalog())
        client.save(make_report(data,ev,self.skill,'初检符合','人工保存',client.key),case,ev)
        rc,msg,prompt,api=self.run_manual()
        self.assertIn('已保存的手工草稿 1 条',msg)
        prompt.assert_not_called()
        api.assert_not_called()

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
            self.assertEqual(api.call_count,3)
            payload=api.call_args.args[1]
            self.assertEqual(payload['result'],'初检符合')
            self.assertEqual(payload['n'],1)
            self.assertIn('第2次（计划2次）',payload['note'])
            self.assertEqual(read(self.root/'SB-auto.json')['addedThisRun'],2)
            for secret in ('固定问题','本机测试答案',self.cfg['SB_KEY'],str(self.home)):
                self.assertNotIn(secret,json.dumps(payload,ensure_ascii=False))
            self.assertEqual(self.finish('check')[1],0)
            self.assertEqual(api.call_count,3)
        stats=read(self.root/'SB-auto.json')
        self.assertEqual(stats['statuses'],{'已提交':2})
        self.assertEqual(stats['addedThisRun'],0)
        self.assertEqual(stats['completed'],2)
        self.assertEqual(len(list((self.root/'reports').glob('QA-*.json'))),2)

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
            self.assertEqual(api.call_count,44)
            self.assertTrue(all(x.args[1]['result']=='初检异常' for x in api.call_args_list[1:]))
        stats=read(self.root/'SB-auto.json')
        self.assertEqual(stats['statuses'],{'已提交':43,'调用失败':1})
        self.assertEqual(stats['completed'],43)
        self.assertEqual(stats['confirmed'],43)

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
            self.assertEqual(read(self.root/'SB-auto.json')['statuses']['待验收'],2)
            write(self.meta,dict(self.skill,version='wrong'))
            self.finish('finished')
            self.assertEqual(read(self.root/'SB-auto.json')['statuses'],{'待核验':2})
            api.assert_not_called()

    def test_bounded_launch_preserves_batch_and_never_submits(self):
        self.addCleanup(os.chdir,Path.cwd())
        fake_windows={'win32event':SimpleNamespace(CreateMutex=lambda *a:object()),
                      'win32api':SimpleNamespace(GetLastError=lambda:0)}
        with patch.dict(os.environ,self.env), patch.dict(sys.modules,fake_windows), \
             patch.object(launcher,'ROOT',self.root), patch.object(Path,'home',return_value=self.home), \
             patch.object(Client,'call',side_effect=self.fake_api) as api, \
             patch.object(launcher,'reset',side_effect=AssertionError), \
             patch.object(launcher.runpy,'run_path',return_value={'finish_reason':'finished'}) as runner:
            for option,limit in [('--test-one',1),('--test-two',2),('--retry-draft',1)]:
                with patch.object(sys,'argv',['launcher.py',option]):
                    self.assertEqual(launcher.main(),0)
                options=runner.call_args.kwargs['init_globals']
                self.assertEqual(options['_limit'],limit)
                self.assertEqual(options['_retry_draft'],option=='--retry-draft')
            for invalid in [('--test-tow',),('--test-one','--finish')]:
                with patch.object(sys,'argv',['launcher.py',*invalid]):
                    self.assertEqual(launcher.main(),1)
            self.assertEqual([x.args[0] for x in api.call_args_list],['ping']*3)
            self.assertEqual(runner.call_count,3)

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
            self.assertEqual([x.args[0] for x in api.call_args_list].count('report'),2)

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

    def test_paid_repeats_keep_one_real_id_each_and_separate_ack_counts(self):
        jobs=self.make_plan(2)
        for i,job in enumerate(jobs,1):
            self.skill=catalog()[job['skill']]
            events=self.generate(job,i)
            events[-2]['providerData']=dict(model='hy4.1-flash',rawUsage=dict(credit=0.65))
            (self.logs/f'{i}.jsonl').write_text('\n'.join(json.dumps(e,ensure_ascii=False)
                                               for e in events)+'\n',encoding='utf8')
        posted={}
        def reply(op,data):
            if op=='ping':return {'agent':self.cfg['SB_AGENT']}
            self.assertNotIn(data['id'],posted)
            posted[data['id']]=data
            return {'id':data['id'],'duplicate':len(posted)==1}
        with patch.object(Client,'call',side_effect=reply):
            self.assertEqual(self.finish('check')[1],0)
            status=read(self.root/'SB-auto.json')
            self.assertEqual((status['confirmed'],status['addedThisRun'],status['duplicateThisRun']),(10,9,1))
            self.assertEqual(list(status['confirmedBySkill'].values()),[2]*5)
            for j in jobs:
                p=posted[j['qaId']]
                self.assertEqual((p['n'],p['credits'],p['model']),(1,0.65,'hy4.1-flash'))
                self.assertIn(f"第{int(j['id'][-3:])}次（计划2次）",p['note'])
            self.assertEqual(self.finish('check')[1],0)
        self.assertEqual(len(posted),10)
        self.assertEqual(sum(e['ack']['duplicate'] for e in read(self.root/'SB-evidence.json')),1)
        self.assertEqual(read(self.root/'SB-auto.json')['addedThisRun'],0)

    def test_incomplete_ack_stays_pending_and_reuses_original_request(self):
        self.make_turns(self.snapshot()['remaining'])
        requests=[]
        def send(op,data):
            if op=='ping':return {'agent':self.cfg['SB_AGENT']}
            requests.append(data)
            if len(requests)==1:return {'id':data['id']}
            return {'id':data['id'],'duplicate':len(requests)==2}
        with patch.object(Client,'call',side_effect=send):
            self.assertEqual(self.finish('check')[1],2)
            self.assertEqual(read(self.root/'SB-auto.json')['pending'],2)
            client=Client(self.cfg,self.home)
            self.addCleanup(client.db.close)
            r=client.flush()
            self.assertEqual((r['added'],r['duplicates'],r['pending']),(1,1,0))
            self.assertEqual(requests[0],requests[1])

    def test_legacy_question_key_does_not_hide_a_new_execution(self):
        jobs=self.snapshot()['remaining']
        self.make_turns(jobs)
        r=self.snapshot()['records'][0]
        data,ev,case=review_data(self.root,self.cfg,self.home,r,jobs[0],catalog())
        client=Client(self.cfg,self.home)
        self.addCleanup(client.db.close)
        payload=make_report(data,ev,self.skill,'初检符合','已验收',self.cfg['SB_KEY'])
        client.save(payload,'legacy-question-key',ev)
        with patch.object(Client,'call',side_effect=self.fake_api) as api:
            self.assertEqual(self.finish('check')[1],0)
            self.assertEqual(api.call_count,2)
            self.assertEqual(api.call_args.args[1]['id'],jobs[1]['qaId'])
        self.assertEqual(read(self.root/'SB-auto.json')['statuses'],{'已提交':1,'已保存':1})

    def test_wrong_response_id(self):
        c=Client(self.cfg,self.home)
        self.addCleanup(c.db.close)
        with patch('skillboard.reporter.build_opener') as op:
            op.return_value.open.return_value.__enter__.return_value.read.return_value=b'{"id":"wrong"}'
            with self.assertRaises(OSError):c.call('report',{'id':'known'})


if __name__=='__main__':
    unittest.main()

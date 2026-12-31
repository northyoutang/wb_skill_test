"""SkillBoard client adapted from the supplied package. Queue survives batch resets."""
import hashlib
from http.client import HTTPException
import json
import socket
import sqlite3
import ssl
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, Request, HTTPRedirectHandler

URL = "https://mingchuanboshi.xin/skillboard"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args):
        return None


class Rejected(Exception):
    pass


class ServiceError(OSError):
    """Only fixed diagnostic text and numeric codes may reach the console."""
    def __init__(self, message, *, transient=False, retry_after=0):
        super().__init__("SkillBoard "+message)
        self.transient=transient
        self.retry_after=retry_after


def connection_error(exc):
    cause=exc.reason if isinstance(exc,URLError) else exc
    code=getattr(cause,'winerror',None) or getattr(cause,'errno',None)
    if isinstance(cause,ssl.SSLCertVerificationError):
        return ServiceError("HTTPS 证书验证失败，请核对系统日期时间、证书及代理设置。")
    if isinstance(cause,ssl.SSLError):
        return ServiceError("HTTPS 握手失败，请检查系统代理和网络。")
    if isinstance(cause,socket.gaierror) or code in (11001,11002,11004):
        return ServiceError("域名解析失败，请检查 DNS 和代理地址。",transient=True)
    if isinstance(cause,TimeoutError) or code==10060:
        return ServiceError("连接或读取超时，请检查网络和系统代理。",transient=True)
    if isinstance(cause,ConnectionRefusedError) or code==10061:
        return ServiceError("连接被拒绝，请检查代理端口和服务可用性。",transient=True)
    if isinstance(cause,ConnectionResetError) or code==10054:
        return ServiceError("连接被重置，请检查网络和代理。",transient=True)
    if "Tunnel connection failed" in str(cause):
        return ServiceError("代理隧道连接失败，请检查代理地址和认证。")
    suffix=f"（错误码 {code}）" if isinstance(code,int) else ""
    return ServiceError("连接中断"+suffix+"，请检查网络或稍后再试。",transient=True)


def identity(config, optional=False):
    url=config.get("SB_URL",URL)
    agent=config.get("SB_AGENT","")
    key=config.get("SB_KEY","")
    if not all(isinstance(v,str) for v in (url,agent,key)):
        raise ValueError("config.json 的 SB_URL、SB_AGENT 和 SB_KEY 必须为字符串")
    agent,key=agent.strip(),key.strip()
    if optional and not agent and not key:
        return None
    if not agent or not key or not key.isascii() or not key.isprintable() or not agent.isprintable():
        raise ValueError("请在 config.json 填写同一设备的 SB_AGENT 和 SB_KEY")
    if url.rstrip('/')!=URL:
        raise ValueError("SB_URL 必须是填报包指定的 HTTPS 服务地址")
    return agent,key


class Client:
    def __init__(self, config, home=None):
        self.agent,self.key=identity(config)
        self.url=URL
        path=(home or Path.home())/".skillboard"
        path.mkdir(mode=0o700,parents=True,exist_ok=True)
        device=hashlib.sha256((self.url+" "+self.key).encode()).hexdigest()[:24]
        self.db=sqlite3.connect(path/(device+".sqlite3"),timeout=10)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS queue(k text primary key,payload text,err text);
            CREATE TABLE IF NOT EXISTS evidence_reports(
                k TEXT PRIMARY KEY, agent TEXT NOT NULL, ident TEXT NOT NULL, attempt INTEGER NOT NULL,
                case_key TEXT UNIQUE NOT NULL, receipt TEXT UNIQUE NOT NULL, call_id TEXT UNIQUE NOT NULL,
                payload TEXT NOT NULL, confirmed INTEGER DEFAULT 0, UNIQUE(ident,attempt));
            CREATE TABLE IF NOT EXISTS report_acks(
                k TEXT PRIMARY KEY, duplicate INTEGER NOT NULL CHECK(duplicate IN (0,1)),
                confirmed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        """)

    def call(self,op,data):
        if op not in ("ping","report"):
            raise ValueError("不支持的接口")
        request=Request(self.url+"/v1/"+op,data=json.dumps(data).encode(),
                        headers={"Content-Type":"application/json","Authorization":"Bearer "+self.key})
        try:
            with build_opener(NoRedirect).open(request,timeout=10) as response:
                try:
                    result=json.load(response)
                except ValueError:
                    raise ServiceError("返回内容不是有效 JSON，请检查网络登录页、代理或服务状态。") from None
                if not isinstance(result,dict) or result.get("ok") is False or result.get("error"):
                    raise ServiceError("服务未返回有效回执，请核对执行端配置和服务状态。")
                if op=="report":
                    self.validate_ack(data,result)
                return result
        except HTTPError as exc:
            if exc.code>=500 or exc.code in (408,429):
                wait=(exc.headers or {}).get("Retry-After","").strip()
                # Do not loop on long or date-based server cooldowns.
                delay=int(wait) if wait.isascii() and wait.isdecimal() and len(wait)<=3 else None
                retry=not wait or (delay is not None and delay<=10)
                hint="请求过于频繁" if exc.code==429 else "服务暂时不可用"
                raise ServiceError(f"HTTP {exc.code}，{hint}，请稍后再试。",
                                   transient=retry,retry_after=delay or 0) from None
            if exc.code in (401,403):
                raise Rejected(f"HTTP {exc.code}，请核对本机 SB_AGENT 和 SB_KEY 是否配套且有效。") from None
            raise Rejected("HTTP "+str(exc.code)) from None
        except ServiceError:
            raise
        except ValueError:
            raise ServiceError("连接参数无效，请检查系统代理设置。") from None
        except (OSError,HTTPException) as exc:
            raise connection_error(exc) from None

    @staticmethod
    def validate_ack(data,result):
        if (not isinstance(result,dict) or result.get("id")!=data["id"] or
                type(result.get("duplicate")) is not bool or
                ("n" in result and (type(result["n"]) is not int or result["n"]!=data.get("n")))):
            raise ServiceError("无有效上报回执")

    def ping(self):
        # Only the read-only identity probe may be repeated. A report may
        # already have reached the service even when its response is lost.
        for attempt in range(1,4):
            try:
                result=self.call("ping",{})
            except ServiceError as exc:
                if not exc.transient or attempt==3:
                    raise
                delay=max(2**(attempt-1),exc.retry_after)
                print(f"身份检查第 {attempt}/3 次失败，{exc} {delay} 秒后重试。",flush=True)
                time.sleep(delay)
                continue
            if result.get("agent")!=self.agent:
                raise Rejected("SB_AGENT 与服务端身份不符，未发送报告")
            return self.agent

    def status(self):
        pending=self.db.execute("SELECT count(*) FROM queue").fetchone()[0]
        errors=self.db.execute("SELECT count(*) FROM queue WHERE err IS NOT NULL").fetchone()[0]
        counts=self.db.execute("SELECT count(*),coalesce(sum(confirmed),0) FROM evidence_reports WHERE agent=?",
                               (self.agent,)).fetchone()
        return dict(prepared=counts[0],confirmed=counts[1],pending=pending,errors=errors)

    def duplicate(self,case,ev,ident,n):
        return self.db.execute("""SELECT ident FROM evidence_reports
                                  WHERE case_key=? OR receipt=? OR call_id=? OR (ident=? AND attempt=?)""",
                               (case,ev["receiptId"],ev["callId"],ident,n)).fetchone()

    def acknowledgement(self,ident,n):
        ack=self.db.execute("""SELECT a.duplicate,a.confirmed_at FROM report_acks a
            JOIN evidence_reports r ON r.k=a.k WHERE r.agent=? AND r.ident=? AND r.attempt=?""",
            (self.agent,ident,n)).fetchone()
        if ack:
            return dict(duplicate=bool(ack[0]),confirmedAtUTC=ack[1])

    def delivery_state(self,ident,n,case,ev):
        # Older databases indexed the question text. Keep their confirmed
        # deliveries and manual drafts attached to the original ID and receipt.
        row=self.db.execute("""SELECT r.confirmed,q.k,r.case_key,r.payload FROM evidence_reports r
                               LEFT JOIN queue q ON r.k=q.k
                               WHERE r.agent=? AND r.ident=? AND r.attempt=?
                               AND r.receipt=? AND r.call_id=?""",
                            (self.agent,ident,n,ev['receiptId'],ev['callId'])).fetchone()
        if row:
            if row[2]!=case and json.dumps(ev,separators=(',',':'),ensure_ascii=False) not in json.loads(row[3])['note']:
                raise ValueError("旧报告证据与当前会话不一致")
            return '已提交' if row[0] else ('待补报' if row[1] else '已保存')

    def _insert(self,payload,case,ev,enqueue):
        k=json.dumps([payload['account'],payload['skill'],payload['id'],payload['n']],ensure_ascii=False)
        raw=json.dumps(payload,ensure_ascii=False,sort_keys=True,allow_nan=False)
        if self.key in raw:
            raise ValueError("报告可能含密钥")
        self.db.execute("""INSERT INTO evidence_reports
            (k,agent,ident,attempt,case_key,receipt,call_id,payload) VALUES(?,?,?,?,?,?,?,?)""",
            (k,self.agent,payload['id'],payload['n'],case,ev['receiptId'],ev['callId'],raw))
        if enqueue:
            self.db.execute("INSERT INTO queue VALUES(?,?,NULL)",(k,raw))
        return k

    def save(self,payload,case,ev):
        try:
            with self.db:
                self._insert(payload,case,ev,False)
        except sqlite3.IntegrityError:
            raise ValueError("此会话、编号或回执已生成过报告，请从本机记录中查找") from None

    def enqueue_batch(self,reports):
        # Commit the entire group before the first network operation.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.status()['pending']:
                raise ValueError("已有待补报项，请先处理队列")
            return [self._insert(payload,case,ev,True) for payload,case,ev in reports]

    def reports(self):
        return self.db.execute("""SELECT ident,attempt,payload,confirmed FROM evidence_reports
                                  WHERE agent=? ORDER BY rowid DESC""",(self.agent,)).fetchall()

    def report(self,ident,n):
        row=self.db.execute("""SELECT k,payload,confirmed FROM evidence_reports
                               WHERE agent=? AND ident=? AND attempt=?""",(self.agent,ident,n)).fetchone()
        if not row or row[2]:
            raise ValueError("找不到未确认的本机报告")
        if self.status()['pending']:
            raise ValueError("已有待补报项，请先处理队列")
        with self.db:
            self.db.execute("INSERT INTO queue VALUES(?,?,NULL)",row[:2])
        return self.flush()

    def flush(self,retry=False,only_keys=None,*,progress=None):
        self.ping()
        if retry:
            with self.db:
                self.db.execute("UPDATE queue SET err=null")
        sent=duplicates=0
        keys=only_keys if only_keys is not None else [
            r[0] for r in self.db.execute("SELECT k FROM queue ORDER BY rowid")]
        for k in keys:
            # The manual retry tool and a finishing runner can share this queue.
            # Recheck the entry under an exclusive writer lock before sending it.
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                row=self.db.execute("SELECT payload,err FROM queue WHERE k=?",(k,)).fetchone()
                if not row:
                    continue
                raw,err=row
                if err:
                    break
                owner=self.db.execute("SELECT agent FROM evidence_reports WHERE k=?",(k,)).fetchone()
                if owner and owner[0]!=self.agent:
                    raise Rejected("待报记录不属于本机身份")
                try:
                    payload=json.loads(raw)
                    ack=self.call("report",payload)
                    self.validate_ack(payload,ack)
                except Rejected as exc:
                    self.db.execute("UPDATE queue SET err=? WHERE k=?",(str(exc),k))
                    break
                except OSError:
                    break
                self.db.execute("UPDATE evidence_reports SET confirmed=1 WHERE k=? AND payload=?",(k,raw))
                self.db.execute("INSERT OR IGNORE INTO report_acks(k,duplicate) VALUES(?,?)",(k,int(ack['duplicate'])))
                self.db.execute("DELETE FROM queue WHERE k=?",(k,))
                sent+=1
                duplicates+=int(ack['duplicate'])
            if progress:
                progress(sent,len(keys),duplicates)
        return dict(sent=sent,added=sent-duplicates,duplicates=duplicates,**self.status())


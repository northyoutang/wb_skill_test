import uiautomation as u,win32gui as g,win32api as api,time,sys,json,os,subprocess
from pathlib import Path
from scheduler import check_paid, concurrency_of, info, run
from wb_window import wait_for_window, clean_editor
if not __debug__:raise RuntimeError('Python optimization must be off')
os.chdir(Path(__file__).resolve().parent)
config=json.loads(Path('config.json').read_text('utf-8-sig'))
cap=config['budget']
if type(cap)!=int or not 1<=cap<=2000:raise ValueError('budget: 1..2000')
concurrency_of(config)
u.SetGlobalSearchTimeout(1)
import win32event
if '_launcher_lock' not in globals():
 raise SystemExit('请双击 start.bat 新建批次，或用 resume.bat 续跑。')
from skillboard.integration import Monitor,read
monitor=Monitor(Path.cwd(),config) if read(Path('batch.json')).get('board') else None
w=wait_for_window()
h=w.NativeWindowHandle
print(h,g.GetWindowRect(h),flush=True)
time.sleep(.4)
def tree():
 return [x for x,d in u.WalkControl(w,maxDepth=40)]
def dump():
 for x in tree():
  if x.ControlTypeName in ('EditControl','TabItemControl','ButtonControl','ListItemControl'): print(x.ControlTypeName,x.Name[:45],x.BoundingRectangle)



def guard():
 while g.GetForegroundWindow()!=h:
  if Path('WB.stop').exists():sys.exit()
  if not g.IsWindow(h):raise SystemExit('WorkBuddy 主窗口已关闭，请重新打开后再启动脚本。')
  time.sleep(.5)
 if api.GetAsyncKeyState(27)&32768 or Path('WB.stop').exists():sys.exit()
def click(x):
 guard();x.Click(simulateMove=False,waitTime=.17)
def key(s):
 guard();u.SendKeys(s,interval=.001,waitTime=.12)
def type_text(text):
 # User-defined questions are literal text, never SendKeys shortcuts.
 key(text.translate(str.maketrans({'{':'{{}', '}':'{}}'})))
def menu():
 global ed
 ed=wait_editor()
 click(ed);key('/')
def showmenu():
 print([(x.Name[:23],str(x.BoundingRectangle)) for x in tree() if x.ControlTypeName=='ListItemControl'][:10])

def value():return ed.GetValuePattern().Value
def compact_input():
 return value().translate(str.maketrans('','','\ufeff\u200b\n\r')).strip()

def select(j):
 name=j['name']
 # Filter before choosing. The opening menu changes as recent skills load.
 pattern='^'+re.escape(name)+r'(?:\s|$)'
 for _ in range(3):
  guard()
  if compact_input()=='/':
   type_text(name)
  time.sleep(.45)
  for _ in range(12):
   guard()
   current=compact_input()
   if current==name and w.ButtonControl(Name=name).Exists(.3):return
   if current not in ('/','/'+name):break
   item=w.ListItemControl(RegexName=pattern)
   if item.Exists(.25,.1) and item.BoundingRectangle.width()>0:
    time.sleep(.2)
    if item.BoundingRectangle.width()>0 and re.match(pattern,item.Name):
     click(item)
     for _ in range(12):
      if compact_input()==name and w.ButtonControl(Name=name).Exists(.25):return
      time.sleep(.15)
     break
   time.sleep(.15)
  if compact_input() not in ('/','/'+name):break
 raise SystemExit(f"未确认选中技能「{name}」({j['skill']})，已保留输入框并停止发送。")

import re
from decimal import Decimal
def wait_editor():
 diagnostic={}
 for _ in range(40):
  guard()
  try:
   editor=clean_editor(w,diagnostic)
   if editor is not None:return editor
  except (LookupError,OSError):diagnostic["reason"]="页面控件正在刷新。"
  time.sleep(.2)
 raise SystemExit("未确认空白任务页，已停止，未发送本条任务。"+diagnostic.get("reason","请检查任务页。"))
def choose(rows):
 global selected
 button=lambda:w.ButtonControl(RegexName='^Select model:')
 click(button());time.sleep(.4)
 options=[]
 for x in tree():
  if x.ControlTypeName!='ListItemControl':continue
  label=x.Name
  m=re.search(r'([0-9.]+)x$',label)
  if not m:continue
  rate=Decimal(m[1])
  if not rate and '免费' not in label:continue
  options.append((rate,label,x))
 assert options
 blocked=w.TextControl(RegexName='.*(免费额度已用完|免费次数已用尽|已达免费上限).*').Exists(.18)
 if blocked:options=[o for o in options if o[0]>0]
 rate,label,item=min(options,key=lambda o:(o[0],0 if 'Hy4.1 flash' in o[1] or 'MiniMax-M3.1-Flash' in o[1] else 1))
 print(time.strftime('%T'),label,flush=True)
 if rate:
  if config.get("allowPaid") is not True:
   key("{Esc}");raise RuntimeError("Free model unavailable. Paid mode disabled.")
  if any(not r['done'] for r in rows):
   key('{Esc}');return None
  check_paid(rows,cap)
 current=button().Name.split(': ',1)[1]
 if label.startswith(current+' ') and current not in ['快速','均衡','极致']:key('{Esc}')
 else:
  if item.BoundingRectangle.width()==0:item.GetScrollItemPattern().ScrollIntoView()
  click(item)
 time.sleep(.3)
 selected=button().Name
 assert selected.split(': ',1)[1] in label
 return rate
def fill(j):
 assert j['name'] in value() and '【' not in value()
 click(ed);key('{Ctrl}{End}');type_text(j['prompt'])

def send(j,reserve):
 for _ in range(24):
  if value().endswith(j['prompt']):break
  time.sleep(.12)
 assert value().translate(str.maketrans('','','\ufeff\u200b\n\r'))==j['name']+j['prompt'],repr(value())
 assert w.ButtonControl(Name=j['name']).Exists(.5) and w.ButtonControl(Name=selected).Exists(.5)
 button=w.ButtonControl(Name='发送')
 guard()
 reserve()
 button.Click(simulateMove=False,waitTime=.17)
 info(j['id'],'submitted')

def refresh():
 result=subprocess.run(['node','WB700.cjs','--snapshot'],stdout=subprocess.PIPE)
 if result.returncode:raise SystemExit('读取进度失败，已停止。请运行 check-progress.bat 检查日志和批次。')
 snapshot=json.loads(result.stdout)
 if monitor:monitor.collect(snapshot)
 return snapshot

import socket,ssl
def online():
 try:
  with socket.create_connection(('wb.tencentbuddy.com',443),timeout=6) as sock:
   with ssl.create_default_context().wrap_socket(sock,server_hostname='wb.tencentbuddy.com'):return True
 except OSError as e:print(time.strftime('%T'),'network unavailable',repr(e),flush=True);return False
def prepare(j,rows):
 info('start',j['id'],'attempt',j['attempt'])
 click(w.TabItemControl(Name='新建任务'));wait_editor()
 rate=choose(rows)
 if rate is not None:
  menu();time.sleep(.4)
  select(j);fill(j)
 return rate

if __name__=='__main__':
 try:run(config,sys.maxsize,refresh,guard,online,prepare,send)
 finally:
  if monitor:monitor.close()

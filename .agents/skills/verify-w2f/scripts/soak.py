#!/usr/bin/env python3
"""Explicitly authorized Mac observation window; real collection and Feishu sends."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import resource
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone

import live
import recipient
from client.collector import outbox_event
from w2f_protocol.ingest import identifier

ROOT=live.ROOT

# Only configuration switches and independent reads. Source events always enter
# the cloud through the product's authenticated HTTPS uploader.
CONTROL="""import json,os,sys
from cloud.app import Settings
from cloud.store import Store
from cloud.delivery import Delivery
s=json.load(sys.stdin)
if s['operation']!='pause':assert os.environ['W2F_RELEASE']==s['release']
store=Store(Settings.from_env());delivery=Delivery(store)
with store.connection(write=True) as db:
 if s['operation']=='resume':assert float(db.execute('SELECT extract(epoch FROM clock_timestamp()) now').fetchone()['now'])<s['deadline']
 d=db.execute('SELECT d.*,u.enabled user_enabled FROM w2f_devices d JOIN w2f_users u ON u.id=d.user_id WHERE d.id=%s',(s['device_id'],)).fetchone()
 assert d and str(d['user_id'])==s['user_id'] and d['source_account']==s['source_account']
 if s['operation']!='pause':assert d['enabled'] and d['user_enabled'] and d['auth_version']==s['auth_version']
 for g in s['groups']:
  b=db.execute('SELECT * FROM w2f_bindings WHERE id=%s',(g['binding_id'],)).fetchone()
  assert b and str(b['device_id'])==s['device_id'] and str(b['stream_id'])==g['stream_id'] and b['talker']==g['talker']
  assert b['target_app_id']==s['app_id'] and b['target_chat_id']==s['chat_id']
  if s['operation']!='pause':assert b['enabled']
  if s['operation']=='resume':
   assert not b['delivery_enabled'] and b['pause_reason']!='unknown_expired'
   assert not db.execute("SELECT 1 FROM w2f_delivery_jobs WHERE binding_id=%s AND state<>'sent' LIMIT 1",(g['binding_id'],)).fetchone()
 for g in s['groups']:
  if s['operation']=='resume':
   db.execute('UPDATE w2f_bindings SET delivery_enabled=true,pause_reason=NULL WHERE id=%s',(g['binding_id'],))
  elif s['operation']=='pause':
   db.execute("UPDATE w2f_bindings SET delivery_enabled=false,pause_reason=COALESCE(pause_reason,'observation_finished') WHERE id=%s",(g['binding_id'],))
result=[]
with store.connection() as db:
 for g in s['groups']:
  b=db.execute('SELECT delivery_enabled,pause_reason FROM w2f_bindings WHERE id=%s',(g['binding_id'],)).fetchone()
  jobs=db.execute('''SELECT j.state,count(*) count FROM w2f_messages m JOIN w2f_delivery_jobs j USING(event_id)
   WHERE m.binding_id=%s AND m.sequence>%s GROUP BY j.state''',(g['binding_id'],s['after_sequence'])).fetchall()
  counts={r['state']:r['count'] for r in jobs}
  samples=[]
  if s['operation']=='samples':
   rows=db.execute('''SELECT m.event_id,m.sequence,m.stream_id,m.message FROM w2f_messages m
    JOIN w2f_delivery_jobs j USING(event_id) WHERE m.binding_id=%s AND m.sequence>%s AND j.state='sent'
    ORDER BY m.sequence DESC LIMIT 3''',(g['binding_id'],s['after_sequence'])).fetchall()
   for row in rows:
    parts=db.execute('''SELECT event_id,part,state,message_id,attempts FROM w2f_delivery_parts
     WHERE event_id=%s ORDER BY part''',(row['event_id'],)).fetchall()
    samples.append({'event_id':row['event_id'],'parts':parts,'sequence':row['sequence']})
  result.append({'binding_id':g['binding_id'],'delivery_enabled':b['delivery_enabled'],
   'pause_reason':b['pause_reason'],'jobs':counts,'samples':samples})
print(json.dumps(result,default=str))
"""


def validate(plan):
    if set(plan)!={'anchor_config','anchor_state','client_state','device_id','source_account','profile','expected_receiver','groups'}:
        raise ValueError('Use the explicit private observation plan')
    for key in ('anchor_config','anchor_state','client_state'):
        p=Path(plan[key])
        if p.is_symlink() or not p.is_absolute() or not p.resolve().is_relative_to(ROOT/'.v040-live'):
            raise ValueError('Observation must use this checkout private runtime')
    identifier(plan['device_id'])
    groups=plan['groups']
    if not isinstance(groups,list) or not 1<=len(groups)<=100:
        raise ValueError('Select the authorized groups explicitly')
    for key in ('binding_id','stream_id','talker'):
        if len({g[key] for g in groups})!=len(groups):raise ValueError('Duplicate source or binding')
    for g in groups:
        identifier(g['binding_id']);identifier(g['stream_id'])
        if not g['talker'].strip():raise ValueError('Missing source identity')


class Observation:
    def __init__(self,plan_path,state,seconds):
        self.plan=live.private_json(plan_path);validate(self.plan)
        self.state=Path(state).resolve()
        if self.state.parent!=ROOT/'.v040-live' or not self.state.name.startswith('soak-') or not 1<=seconds<=86400:
            raise ValueError('Use an independent private observation state and bounded duration')
        self.state.mkdir(mode=0o700,exist_ok=False)
        self.operator=live.Live(self.plan['anchor_config'],self.plan['anchor_state'])
        if self.operator.client_state!=Path(self.plan['client_state']):raise ValueError('Different client state')
        self.started=time.time();self.deadline=self.started+seconds
        self.token=uuid.uuid4().hex[:12];self.master=None;self.guard=None
        self.report=dict(phase='starting',pid=os.getpid(),token=self.token,started_at=self.started,
            deadline=self.deadline,cycles=0,delivery_paused=None,guard_armed=False,groups=[])
        self.source={name:hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in
            ('client/collector.py','client/upload.py','client/__main__.py','w2f_protocol/ingest.py',
             'w2f_protocol/text.py','agents/scan_schedule.py','.agents/skills/verify-w2f/scripts/soak.py',
             '.agents/skills/verify-w2f/scripts/live.py','.agents/skills/verify-w2f/scripts/recipient.py')}
        self.report['client_release']=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
        self.report['cloud_release']=self.operator.config['expected_release']
        self.report['source']=self.source
        self.checkpoint()
        credentials=live.private_json(Path(self.plan['client_state'])/'cloud.json')['credentials']
        self.spec=dict(release=self.operator.config['expected_release'],user_id=self.operator.config['user_id'],
            device_id=self.plan['device_id'],source_account=self.plan['source_account'],auth_version=credentials['auth_version'],
            app_id=self.operator.config['app_id'],chat_id=self.operator.config['chat_id'],groups=self.plan['groups'])
        with sqlite3.connect(Path(self.plan['client_state'])/'collector.sqlite3') as db:
            self.after=db.execute('SELECT COALESCE(MAX(sequence),0) FROM outbox').fetchone()[0]
        self.spec['after_sequence']=self.after
        self.spec['deadline']=self.deadline
        self.report['after_sequence']=self.after;self.checkpoint()

    def checkpoint(self):
        self.report['updated_at']=time.time()
        usage=resource.getrusage(resource.RUSAGE_SELF);children=resource.getrusage(resource.RUSAGE_CHILDREN)
        self.report['cpu_seconds']=usage.ru_utime+usage.ru_stime+children.ru_utime+children.ru_stime
        self.report['max_rss_native_units']=max(usage.ru_maxrss,children.ru_maxrss)
        live.save(self.state/'status.json',self.report)

    def connect(self):
        c=self.operator.config;sock=str(self.state/'s')
        if len(sock.encode())>100:raise ValueError('Use a short observation directory name')
        args=['ssh','-T','-M','-S',sock,'-p',str(c['ssh_port']),'-o','BatchMode=yes','-o','StrictHostKeyChecking=yes',
            '-o','ConnectTimeout=12','-o','ControlMaster=yes','-o','ControlPersist=no',
            '-o','ServerAliveInterval=15','-o','ServerAliveCountMax=2','-N',c['ssh_host']]
        # The translated SSH port can intermittently reject a new handshake.
        # Retry only before any cloud switches have been changed.
        for attempt in range(3):
            self.report.update(last_action='ssh_connect',ssh_connect_attempt=attempt+1);self.checkpoint()
            with (self.state/'ssh.log').open('ab') as diagnostic:
                os.chmod(self.state/'ssh.log',0o600)
                self.master=subprocess.Popen(args,stdout=subprocess.DEVNULL,stderr=diagnostic,start_new_session=True)
            until=time.monotonic()+15
            while self.master.poll() is None and not Path(sock).exists() and time.monotonic()<until:
                time.sleep(.1)
            if self.master.poll() is None and Path(sock).exists():break
            if self.master.poll() is None:
                os.killpg(self.master.pid,signal.SIGTERM);self.master.wait(timeout=3)
            self.master=None
            if attempt==2:raise RuntimeError('SSH observation session unavailable')
            time.sleep(2*(attempt+1))
        # Live.ssh keeps its trusted host/port/argument handling; select only our
        # exact socket by passing it through a separate, bound implementation.
        def ssh(args,stdin=None,ok=True):
            import shlex
            r=live.bounded_run(['ssh','-T','-S',sock,'-p',str(c['ssh_port']),'-o','BatchMode=yes',
                '-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=12',c['ssh_host'],shlex.join(args)],input=stdin,timeout=60)
            if ok and r.returncode:raise RuntimeError('Remote observation operation unavailable')
            return r
        self.operator.ssh=ssh

    def control(self,operation):
        self.report['last_action']='cloud_'+operation;self.checkpoint()
        return json.loads(self.operator.remote('app',['python','-c',CONTROL],json.dumps(dict(self.spec,operation=operation))).stdout)

    def arm_guard(self):
        if time.time()>=self.deadline-5:raise ValueError('Insufficient preparation time before the deadline')
        # A server-side deadline still pauses these exact bindings if the Mac
        # sleeps, is switched off, loses SSH or the observation process crashes.
        unit='w2f-v040-observe-'+self.token
        self.report['guard_unit']=unit;self.checkpoint()
        expire=datetime.fromtimestamp(self.deadline,timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
        root=self.operator.config['remote_root']
        payload=dict(root=root,unit=unit,expiry=expire,spec=dict(self.spec,operation='pause'),code=CONTROL)
        outer=r'''import json,os,pathlib,subprocess,sys
s=json.load(sys.stdin)
root=pathlib.Path(s['root']);directory=root/'state'/'observations';directory.mkdir(mode=0o700,exist_ok=True)
path=directory/(s['unit']+'.py')
base=['docker','compose','--env-file',str(root/'state/compose.env'),'-f',str(root/'compose.yaml'),'exec','-T','app','python','-c',s['code']]
script='\n'.join(['import json,os,subprocess,tempfile,time',
 'p=subprocess.run('+repr(base)+',input='+repr(json.dumps(s['spec']))+',text=True,capture_output=True,timeout=60)',
 'rows=json.loads(p.stdout) if p.returncode==0 else []',
 'paused=p.returncode==0 and bool(rows) and all(not r["delivery_enabled"] for r in rows)',
 'record={"at":time.time(),"exit_code":p.returncode,"paused":paused,"bindings":rows}',
 'fd,name=tempfile.mkstemp(dir='+repr(str(directory))+')',
 'with os.fdopen(fd,"w") as out:json.dump(record,out);out.flush();os.fsync(out.fileno())',
 'os.replace(name,'+repr(str(path.with_suffix('.result.json')))+')',
 'assert paused',''])
with os.fdopen(os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'w') as f:f.write(script)
p=subprocess.run(['systemd-run','--quiet','--collect','--unit='+s['unit'],'--on-calendar='+s['expiry'],
 '--timer-property=AccuracySec=1s','--property=Restart=on-failure','--property=RestartSec=15s',
 '/usr/bin/python3',str(path)],capture_output=True,text=True,timeout=15)
assert p.returncode==0
assert subprocess.run(['systemctl','is-active','--quiet',s['unit']+'.timer']).returncode==0
print(json.dumps({'unit':s['unit'],'armed':True}))
'''
        self.guard=json.loads(self.operator.ssh(['python3','-c',outer],json.dumps(payload)).stdout)
        self.report.update(guard_armed=True,guard_unit=self.guard['unit']);self.checkpoint()

    def local_snapshot(self):
        with sqlite3.connect(Path(self.plan['client_state'])/'collector.sqlite3') as db:
            db.row_factory=sqlite3.Row;groups=[]
            for g in self.plan['groups']:
                s=dict(db.execute('SELECT * FROM streams WHERE id=?',(g['stream_id'],)).fetchone())
                counts=db.execute('''SELECT COUNT(*) total,COALESCE(SUM(acknowledged_at IS NOT NULL),0) acknowledged
                    FROM outbox WHERE stream_id=? AND sequence>?''',(g['stream_id'],self.after)).fetchone()
                deferred=db.execute('SELECT COUNT(*) FROM deferred_source WHERE stream_id=? AND first_seen>=?',(g['stream_id'],self.started)).fetchone()[0]
                deferred_total=db.execute('SELECT COUNT(*) FROM deferred_source WHERE stream_id=?',(g['stream_id'],)).fetchone()[0]
                groups.append(dict(name=g['name'],binding_id=g['binding_id'],read_cursor=s['read_cursor'],
                    collection_error=s['error_code'],upload_error=s['upload_error'],text_collected=counts['total'],
                    acknowledged=counts['acknowledged'],pending=counts['total']-counts['acknowledged'],
                    deferred=deferred,deferred_total=deferred_total))
        return groups

    def record_cloud(self,cloud):
        self.report['groups']=self.local_snapshot()
        for g,c in zip(self.report['groups'],cloud):
            g.update(cloud_jobs=c['jobs'],delivery_enabled=c['delivery_enabled'],pause_reason=c['pause_reason'])
        self.checkpoint()

    def require_active(self,cloud):
        paused=[dict(name=g['name'],pause_reason=c['pause_reason'])
            for g,c in zip(self.plan['groups'],cloud) if not c['delivery_enabled']]
        if paused and time.time()<self.deadline:
            self.report.update(failure_reason='sender_paused',sender_pauses=paused)
            raise ValueError('Cloud delivery paused; review before continuing')

    def samples(self,cloud):
        self.report['recipient_samples']=[]
        for group,current in zip(self.plan['groups'],cloud):
            if not current['samples']:continue
            child=self.state/('proof-'+group['stream_id'][:8]);child.mkdir(mode=0o700)
            meta=dict(prepared=True,mode='wechat',binding_id=group['binding_id'],stream_id=group['stream_id'],talker=group['talker'],
                config=dict(self.operator.config,source_talker=group['talker']))
            live.save(child/'run.json',meta)
            events=[];parts=[];readbacks=[]
            with sqlite3.connect(Path(self.plan['client_state'])/'collector.sqlite3') as db:
                db.row_factory=sqlite3.Row
                for sample in current['samples']:
                    row=db.execute('SELECT * FROM outbox WHERE event_id=? AND stream_id=?',(sample['event_id'],group['stream_id'])).fetchone()
                    if not row or row['acknowledged_at'] is None:raise ValueError('Missing original source receipt')
                    events.append(outbox_event(row));parts.extend(sample['parts'])
            for event in events:
                readbacks.append(json.loads(self.operator.remote('sender',['python','-m','cloud.verify','--binding',group['binding_id'],'--event',event['event_id']]).stdout))
            if not all(r.get('verified') for r in readbacks):raise ValueError('Sender readback failed')
            evidence=dict(result='api_verified',paused=True,mode='wechat',cloud_release=self.operator.config['expected_release'],
                events=events,readbacks=readbacks,cloud=dict(binding_id=group['binding_id'],target_chat_id=self.spec['chat_id'],
                target_app_id=self.spec['app_id'],jobs=[dict(event_id=e['event_id'],state='sent') for e in events],parts=parts))
            path=child/'delivery.json';live.save(path,evidence)
            proof=recipient.Recipient(child,self.plan['profile'],'user')
            result=proof.verify(path)
            if result['receiver']['open_id']!=self.plan['expected_receiver']:raise ValueError('Different receiving user')
            live.save(child/'recipient.json',result)
            self.report['recipient_samples'].append(dict(name=group['name'],result=result['result'],events=len(events),parts=len(result['messages'])))

    def run(self):
        from agents.scan_schedule import ScanSchedule
        schedule=ScanSchedule(10,60)
        try:
            self.connect();health=self.operator.doctor();self.report['health']=health
            local=self.operator.client('status')
            if (local['device_id']!=self.plan['device_id'] or local['source_account']!=self.plan['source_account']
                    or local['pending_count'] or local['quarantined_count'] or local['recovery_required']):
                raise ValueError('Inspect existing pending data and client authorization first')
            actual={(s['id'],s['talker']) for s in local['streams']}
            if not {(g['stream_id'],g['talker']) for g in self.plan['groups']}<=actual:raise ValueError('Missing authorized local stream')
            self.control('snapshot');self.arm_guard();self.control('resume')
            self.report.update(phase='observing',delivery_paused=False);self.checkpoint()
            while time.time()<self.deadline and not (self.state/'stop.requested').exists():
                if any(hashlib.sha256((ROOT/n).read_bytes()).hexdigest()!=v for n,v in self.source.items()):raise ValueError('Observed client source changed')
                now=time.monotonic()
                if not schedule.ready(now):time.sleep(min(1,max(0,self.deadline-time.time())));continue
                schedule.begin(now)
                cloud=self.control('snapshot');self.record_cloud(cloud);self.require_active(cloud)
                if time.time()>=self.deadline:break
                args=['collect','--defer-unsupported']
                for g in self.plan['groups']:args+=['--talker',g['talker']]
                # Each selected source may legitimately spend 60 seconds in its
                # reader. The outer process budget must cover the whole batch.
                budget=min(75*len(self.plan['groups']),max(1,self.deadline-time.time()))
                self.report['last_action']='collect';self.checkpoint()
                collection_timeout=False
                try:local=self.operator.client(*args,ok=False,timeout=budget)
                except subprocess.TimeoutExpired:
                    collection_timeout=True
                    self.report['collection_timeouts']=self.report.get('collection_timeouts',0)+1
                    self.checkpoint()
                    if time.time()>=self.deadline:break
                    # Completed pages remain durable; interrupted pages roll
                    # back. Inspect status and retry instead of abandoning the
                    # entire observation on a temporarily slow source.
                    local=self.operator.client('status')
                fatal=[s['error_code'] for s in local['streams'] if s['id'] in {g['stream_id'] for g in self.plan['groups']}
                    and s['error_code'] in {'queue_full','source_changed','recovery_required','reader_contract'}]
                if fatal:raise ValueError('Collection needs review: '+fatal[0])
                if time.time()>=self.deadline:break
                self.report['last_action']='upload';self.checkpoint()
                upload=self.operator.client('upload',ok=False)
                error=(upload.get('error') or {}).get('code')
                if error and error!='cloud_retryable':raise ValueError('Upload authorization or recovery needs review')
                if any(e['code']!='cloud_retryable' for e in upload.get('errors',[])):raise ValueError('A stream upload needs review')
                cloud=self.control('snapshot');self.record_cloud(cloud);self.require_active(cloud)
                self.report['cycles']+=1;self.checkpoint()
                reader_unavailable=any(s['error_code']=='reader_unavailable' for s in local['streams']
                    if s['id'] in {g['stream_id'] for g in self.plan['groups']})
                if collection_timeout or reader_unavailable or error or upload.get('errors'):schedule.fail(time.monotonic())
                else:schedule.finish(time.monotonic(),delivered=upload.get('pending_count',0))
            self.report['phase']='completed'
        except BaseException as exc:
            self.report.update(phase='stopped' if isinstance(exc,live.VerificationStopped) else 'failed',
                error_type=type(exc).__name__,failure_action=self.report.get('last_action'))
        finally:
            try:
                cloud=self.control('pause');self.report['delivery_paused']=all(not g['delivery_enabled'] for g in cloud)
                if self.report['delivery_paused'] and self.report.get('guard_unit'):
                    self.operator.ssh(['systemctl','stop',self.report['guard_unit']+'.timer'],ok=False)
                self.record_cloud(cloud)
                self.samples(self.control('samples'))
            except BaseException as exc:
                self.report['final_check_error']=type(exc).__name__
            finally:
                if self.master is not None:
                    try:live.bounded_run(['ssh','-S',str(self.state/'s'),'-O','exit','-p',str(self.operator.config['ssh_port']),self.operator.config['ssh_host']],timeout=5)
                    except BaseException:pass
                    try:self.master.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        os.killpg(self.master.pid,signal.SIGTERM);self.master.wait(timeout=3)
                self.report['finished_at']=time.time();self.checkpoint();self.operator.lock.close()
        return self.report


def main():
    signal.signal(signal.SIGTERM,live.interrupted);signal.signal(signal.SIGINT,live.interrupted)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan',required=True);parser.add_argument('--state',required=True)
    parser.add_argument('--seconds',type=int,default=7200)
    args=parser.parse_args()
    try:
        result=Observation(args.plan,args.state,args.seconds).run()
        print(json.dumps(dict(phase=result['phase'],delivery_paused=result['delivery_paused'],cycles=result['cycles'])))
        return int(result['phase']=='failed' or not result['delivery_paused'] or bool(result.get('final_check_error')))
    except Exception as exc:
        print(json.dumps(dict(phase='failed',error_type=type(exc).__name__)));return 1


if __name__=='__main__':raise SystemExit(main())

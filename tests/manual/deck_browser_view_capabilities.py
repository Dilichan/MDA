"""Explicit native Steam BrowserView inspection through the normal runner.

Run with MDA_DECK_NATIVE_CAPABILITY_CHECK=1 and scripts/test.ps1 -OnlyPytest
tests/manual/deck_browser_view_capabilities.py -s. The existing SSH alias and
system Python/aiohttp are used; no file, package or application is installed.
The alpha opt-in briefly shows two owned patterns with bounded CEF cleanup.
Only compositor crops inside the verified owned underlay leave the device.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

_PROBE = r'''
import asyncio,base64,glob,hashlib,json,os,re,select,shutil,socket,stat,struct,subprocess,sys,tempfile,time,urllib.parse,uuid,zlib
import aiohttp
API_VERSION=int(sys.argv[2]) if len(sys.argv)>2 else 3
CAPTURE_DIAGNOSTIC={}

def process_start(pid):
    with open('/proc/%d/stat'%pid) as stream:
        return stream.read().rsplit(')',1)[1].split()[19]

def identity_live(pid,started):
    try: return process_start(pid)==started
    except FileNotFoundError: return False
    except OSError: return True  # Unverifiable is never an orphan.

def cleanup_orphan_captures():
    removed=[]
    uid=os.getuid()
    for path in glob.glob('/tmp/mda-alpha-capture-*'):
        name=os.path.basename(path)
        if not re.fullmatch(r'mda-alpha-capture-[0-9a-f]{32}',name): continue
        entry=os.lstat(path)
        if not stat.S_ISDIR(entry.st_mode) or entry.st_uid!=uid or stat.S_IMODE(entry.st_mode)!=0o700: continue
        marker=os.path.join(path,'.owner')
        try:
            entry=os.lstat(marker)
            if not stat.S_ISREG(entry.st_mode) or entry.st_uid!=uid or stat.S_IMODE(entry.st_mode)!=0o600: continue
            fd=os.open(marker,os.O_RDONLY|os.O_NOFOLLOW)
            try: owner=json.loads(os.read(fd,2048))
            finally: os.close(fd)
            if owner.get('signature')!='MDA_ALPHA_CAPTURE_V2' or owner.get('uid')!=uid or \
                owner.get('nonce')!=name.removeprefix('mda-alpha-capture-'): continue
            if any(not isinstance(owner.get(key),int) or owner[key]<=0 for key in ['pid','watchdogPid']): continue
            if any(not isinstance(owner.get(key),str) or not owner[key].isdigit()
                for key in ['started','watchdogStarted']): continue
            if identity_live(owner['pid'],owner['started']) or identity_live(owner['watchdogPid'],owner['watchdogStarted']): continue
            entries=os.listdir(path)
            if set(entries)-{'.owner','capture.png'}: continue
            target=os.path.join(path,'capture.png')
            if 'capture.png' in entries:
                entry=os.lstat(target)
                if not stat.S_ISREG(entry.st_mode) or entry.st_uid!=uid or stat.S_IMODE(entry.st_mode)!=0o600: continue
                os.unlink(target)
            os.unlink(marker)
            os.rmdir(path)
            removed.append(name)
        except (OSError,ValueError,TypeError): continue
    return removed

class CaptureTarget:
    def __init__(self):
        self.mode=sys.argv[3] if len(sys.argv)>3 else 'memfd'
        self.watchdog=None
        if self.mode=='memfd':
            self.descriptor=os.memfd_create('mda-alpha-compositor-png',os.MFD_CLOEXEC)
            self.path='/proc/%d/fd/%d'%(os.getpid(),self.descriptor)
            return
        if self.mode!='png-file': raise RuntimeError('invalid_capture_path_mode')
        nonce=uuid.uuid4().hex
        self.directory=os.path.join(tempfile.gettempdir(),'mda-alpha-capture-'+nonce)
        if os.path.lexists(self.directory): raise RuntimeError('capture_temp_collision')
        # This independent process is ready BEFORE mkdir. Parent death closes
        # its pipe; the deadline also cleans if SSH/CDP stops making progress.
        watchdog=r"""
import json,os,select,stat,sys
path,uid,nonce=sys.argv[1],int(sys.argv[2]),sys.argv[3]
if os.path.dirname(path)!='/tmp' or os.path.basename(path)!='mda-alpha-capture-'+nonce: sys.exit(2)
print('ready',flush=True)
select.select([sys.stdin],[],[],15)
if not os.path.lexists(path): sys.exit(0)
entry=os.lstat(path)
if not stat.S_ISDIR(entry.st_mode) or entry.st_uid!=uid or stat.S_IMODE(entry.st_mode)!=0o700: sys.exit(3)
marker=os.path.join(path,'.owner')
if os.path.lexists(marker):
    entry=os.lstat(marker)
    if not stat.S_ISREG(entry.st_mode) or entry.st_uid!=uid: sys.exit(4)
    owner=json.loads(open(marker).read())
    if owner.get('signature')!='MDA_ALPHA_CAPTURE_V2' or owner.get('uid')!=uid or owner.get('nonce')!=nonce: sys.exit(5)
    target=os.path.join(path,'capture.png')
    if os.path.lexists(target):
        entry=os.lstat(target)
        if not stat.S_ISREG(entry.st_mode) or entry.st_uid!=uid: sys.exit(6)
        os.unlink(target)
    os.unlink(marker)
if os.listdir(path): sys.exit(7)
os.rmdir(path)
"""
        self.watchdog=subprocess.Popen([sys.executable,'-c',watchdog,self.directory,str(os.getuid()),nonce],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,start_new_session=True)
        try:
            ready=select.select([self.watchdog.stdout],[],[],2)[0]
            if not ready or self.watchdog.stdout.readline()!=b'ready\n':
                raise RuntimeError('capture_watchdog_not_ready')
            os.mkdir(self.directory,0o700)
            marker=os.open(os.path.join(self.directory,'.owner'),os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            owner={'signature':'MDA_ALPHA_CAPTURE_V2','uid':os.getuid(),'nonce':nonce,
                'pid':os.getpid(),'started':process_start(os.getpid()),
                'watchdogPid':self.watchdog.pid,'watchdogStarted':process_start(self.watchdog.pid)}
            try: os.write(marker,json.dumps(owner).encode())
            finally: os.close(marker)
            self.path=os.path.join(self.directory,'capture.png')
            self.descriptor=os.open(self.path,os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_CLOEXEC,0o600)
            CAPTURE_DIAGNOSTIC.update(physicalFilesCreated=2,pngFilesCreated=1,capturePathMode=self.mode,
                temporaryDirectoriesCreated=1,cleanupWatchdogRegisteredBeforeMkdir=True)
        except BaseException:
            self.cleanup_directory()
            raise
    def cleanup_directory(self):
        if self.watchdog is None: return
        self.watchdog.stdin.close()
        code=self.watchdog.wait(timeout=3)
        self.watchdog.stdout.close()
        CAPTURE_DIAGNOSTIC.update(cleanupWatchdogReaped=True,captureTargetRemoved=not os.path.lexists(self.directory))
        if code or os.path.lexists(self.directory): raise RuntimeError('capture_temp_cleanup_refused')
    def close(self):
        os.close(self.descriptor)
        CAPTURE_DIAGNOSTIC['captureDescriptorClosed']=True
        if self.mode=='memfd': CAPTURE_DIAGNOSTIC['memfdClosed']=True
        else: self.cleanup_directory()

class CompositorCapture:
    # Valve gamescope-control.xml: bind v3, request2 take_screenshot,
    # event2 screenshot_taken, type4 screen_buffer. No input/settings request.
    def __init__(self):
        self.client=socket.socket(socket.AF_UNIX)
        self.control=None
        self.version=None
        self.ack=False
        try:
            CAPTURE_DIAGNOSTIC['phase']='registry'
            self.client.settimeout(4)
            self.client.connect('/run/user/%d/gamescope-0'%os.getuid())
            self.send(1,1,self.uint(2))  # wl_display.get_registry
            self.sync(3)
            if self.control is None: raise RuntimeError('gamescope_control_unavailable')
            if self.version<3: raise RuntimeError('gamescope_control_version_below3')
            CAPTURE_DIAGNOSTIC.update(advertisedControlVersion=self.version,boundVersion=3,phase='bind')
            self.send(2,0,self.uint(self.control)+self.string('gamescope_control')+self.uint(3)+self.uint(4))
            self.sync(5)
            CAPTURE_DIAGNOSTIC['phase']='bound'
        except BaseException:
            self.client.close()
            raise
    @staticmethod
    def uint(value): return struct.pack('=I',value)
    @classmethod
    def string(cls,value):
        raw=value.encode()+b'\0'
        return cls.uint(len(raw))+raw+b'\0'*((-len(raw))%4)
    @staticmethod
    def read_string(payload,offset=0):
        size=struct.unpack_from('=I',payload,offset)[0]
        return payload[offset+4:offset+4+size-1].decode(),offset+4+((size+3)//4)*4
    def send(self,object_id,opcode,payload):
        self.client.sendall(self.uint(object_id)+self.uint(((8+len(payload))<<16)|opcode)+payload)
    def receive(self,deadline):
        def read(size):
            raw=b''
            while len(raw)<size:
                remaining=deadline-time.monotonic()
                if remaining<=0: raise TimeoutError('capture_deadline')
                self.client.settimeout(remaining)
                part=self.client.recv(size-len(raw))
                if not part: raise RuntimeError('wayland_closed')
                raw+=part
            return raw
        object_id,header=struct.unpack('=II',read(8))
        size,opcode=header>>16,header&65535
        if size<8 or size>1048576: raise RuntimeError('wayland_invalid_frame')
        payload=read(size-8)
        if object_id==1 and opcode==0: raise RuntimeError('wayland_protocol_refused')
        return object_id,opcode,payload
    def sync(self,callback):
        self.send(1,0,self.uint(callback))
        deadline=time.monotonic()+4
        while True:
            object_id,opcode,payload=self.receive(deadline)
            if object_id==2 and opcode==0:
                name=struct.unpack_from('=I',payload)[0]
                interface,offset=self.read_string(payload,4)
                if interface=='gamescope_control':
                    self.control=name
                    self.version=struct.unpack_from('=I',payload,offset)[0]
            if object_id==callback and opcode==0: return
    def capture(self):
        target=CaptureTarget()
        descriptor,path=target.descriptor,target.path
        try:
            CAPTURE_DIAGNOSTIC.update(phase='waiting_screenshot_taken',screenshotType=4,requestSent=True)
            self.send(4,2,self.string(path)+self.uint(4)+self.uint(0))
            deadline=time.monotonic()+5
            while True:
                object_id,opcode,payload=self.receive(deadline)
                if object_id==4 and opcode==2:
                    returned,_=self.read_string(payload)
                    if returned==path:
                        self.ack=True
                        CAPTURE_DIAGNOSTIC['screenshotTakenAck']=True
                        break
            os.lseek(descriptor,0,os.SEEK_SET)
            raw=os.read(descriptor,32*1024*1024)
            if not raw.startswith(b'\x89PNG\r\n\x1a\n'): raise RuntimeError('screenshot_ack_without_png')
            return raw
        finally:
            CAPTURE_DIAGNOSTIC['captureBytes']=os.fstat(descriptor).st_size
            target.close()
            CAPTURE_DIAGNOSTIC['completedCaptureCleanups']=CAPTURE_DIAGNOSTIC.get('completedCaptureCleanups',0)+1
    def close(self): self.client.close()

def cleanup_recovery_control():
    # Emulate logind killing the whole SSH session: both the capture owner
    # and its watchdog physically exit, then the next-start collector runs.
    reader,writer=os.pipe()
    pid=None
    reaped=False
    try:
        pid=os.fork()
        if pid==0:
            os.close(reader)
            try:
                target=CaptureTarget()
                os.write(writer,target.directory.encode())
                os.close(target.descriptor)
                target.watchdog.kill()
                target.watchdog.wait(timeout=2)
                target.watchdog.stdin.close()
                target.watchdog.stdout.close()
                os._exit(0)
            except BaseException:
                os._exit(1)
        os.close(writer)
        writer=None
        if not select.select([reader],[],[],4)[0]: raise RuntimeError('orphan_control_not_ready')
        path=os.read(reader,1024).decode()
        deadline=time.monotonic()+4
        while time.monotonic()<deadline:
            done,status=os.waitpid(pid,os.WNOHANG)
            if done:
                reaped=True
                if status: raise RuntimeError('orphan_control_failed')
                break
            time.sleep(.01)
        if not reaped: raise RuntimeError('orphan_control_not_reaped')
        removed=cleanup_orphan_captures()
        if os.path.basename(path) not in removed or os.path.lexists(path):
            raise RuntimeError('orphan_control_cleanup_failed')
        return {'bothOwnersPhysicallyExited':True,'signedOrphanRemoved':True,'controlReaped':True}
    finally:
        os.close(reader)
        if writer is not None: os.close(writer)
        if pid and not reaped:
            try: os.kill(pid,9)
            except ProcessLookupError: pass
            os.waitpid(pid,0)

def state():
    client=socket.socket(socket.AF_UNIX)
    client.settimeout(4)
    client.connect('/run/user/%d/mda/control.sock'%os.getuid())
    try:
        client.sendall((json.dumps({'version':API_VERSION,'id':'native-capabilities',
            'method':'state','params':{}})+'\n').encode())
        raw=b''
        while b'\n' not in raw:
            block=client.recv(65536)
            if not block: raise RuntimeError('api_closed')
            raw+=block
        reply=json.loads(raw)
        if not reply.get('ok'): raise RuntimeError('api_refused')
        room=reply['result']['room']
        return {**{k:room.get(k) for k in ['inRoom','reserved','visible','playing']},
                'apiContract':reply['result'].get('api'),'coreVersion':reply['result'].get('version'),
                'activeDownloads':reply['result'].get('downloads',{}).get('active'),
                'playerUrlSha256':hashlib.sha256(room.get('playerUrl','').encode()).hexdigest(),
                'roomSha256':hashlib.sha256(json.dumps(room,sort_keys=True,separators=(',',':')).encode()).hexdigest()}
    finally:
        client.close()

def crop_pixels(png,bounds):
    width,height=struct.unpack('>II',png[16:24])
    x,y,w,h=bounds
    if min(x,y)<0 or min(w,h)<=0 or x+w>width or y+h>height:
        raise RuntimeError('owned_crop_outside_screen')
    completed=subprocess.run([shutil.which('ffmpeg'),'-v','error','-threads','1','-i','pipe:0',
        '-vf','crop=%d:%d:%d:%d'%(w,h,x,y),'-frames:v','1','-f','rawvideo','-pix_fmt','rgb24','pipe:1'],
        input=png,capture_output=True,timeout=4,check=False)
    if completed.returncode or len(completed.stdout)!=w*h*3: raise RuntimeError('owned_crop_decode_failed')
    return completed.stdout

def sample(raw,w,h,column,fraction_y=.5):
    x,y=round((column+.5)*w/4),round(h*fraction_y)
    values=[raw[(yy*w+xx)*3:(yy*w+xx)*3+3]
        for yy in range(y-2,y+3) for xx in range(x-2,x+3)]
    return [round(sum(pixel[channel] for pixel in values)/len(values),2) for channel in range(3)]

def distance(a,b): return max(abs(x-y) for x,y in zip(a,b))

def own_png(raw,w,h):
    def chunk(kind,payload):
        return struct.pack('>I',len(payload))+kind+payload+struct.pack('>I',zlib.crc32(kind+payload))
    filtered=b''.join(b'\0'+raw[row*w*3:(row+1)*w*3] for row in range(h))
    return b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',w,h,8,2,0,0,0))+\
        chunk(b'IDAT',zlib.compress(filtered))+chunk(b'IEND',b'')

_XID_SNAPSHOT = r"""
import ctypes as c,hashlib,json,os,sys,time
x=c.CDLL('libX11.so.6');U=c.c_ulong;P=c.c_void_p;I=c.c_int
class Attr(c.Structure):
    _fields_=[('x',I),('y',I),('width',I),('height',I),('border',I),('depth',I),
        ('visual',P),('root',U),('kind',I),('bit_gravity',I),('win_gravity',I),('backing_store',I),
        ('backing_planes',U),('backing_pixel',U),('save_under',I),('colormap',U),('map_installed',I),
        ('map_state',I),('all_event_masks',c.c_long),('your_event_mask',c.c_long),
        ('do_not_propagate_mask',c.c_long),('override_redirect',I),('screen',P)]
x.XOpenDisplay.argtypes=[c.c_char_p];x.XOpenDisplay.restype=P
x.XCloseDisplay.argtypes=[P];x.XDefaultRootWindow.argtypes=[P];x.XDefaultRootWindow.restype=U
x.XQueryTree.argtypes=[P,U,c.POINTER(U),c.POINTER(U),c.POINTER(c.POINTER(U)),c.POINTER(c.c_uint)]
x.XGetWindowAttributes.argtypes=[P,U,c.POINTER(Attr)]
x.XGetInputFocus.argtypes=[P,c.POINTER(U),c.POINTER(I)]
x.XTranslateCoordinates.argtypes=[P,U,U,I,I,c.POINTER(I),c.POINTER(I),c.POINTER(U)]
x.XInternAtom.argtypes=[P,c.c_char_p,I];x.XInternAtom.restype=U
x.XGetWindowProperty.argtypes=[P,U,U,c.c_long,c.c_long,I,U,c.POINTER(U),c.POINTER(I),
    c.POINTER(U),c.POINTER(U),c.POINTER(c.POINTER(c.c_ubyte))]
x.XFree.argtypes=[P]
errors=[0];handler_type=c.CFUNCTYPE(I,P,P)
@handler_type
def handler(display,event): errors[0]+=1;return 0
x.XSetErrorHandler.argtypes=[handler_type];x.XSetErrorHandler(handler)
nonce=sys.argv[1].encode();deadline=time.monotonic()+1.5;opened=[];out={'displays':{}}
names=['WM_NAME','_NET_WM_NAME','WM_CLASS','_NET_WM_PID','STEAM_OVERLAY','STEAM_BIGPICTURE',
    'STEAM_GAME','STEAM_INPUT_FOCUS','GAMESCOPE_EXTERNAL_OVERLAY','_NET_WM_WINDOW_OPACITY']
def check():
    if time.monotonic()>deadline: raise RuntimeError('inventory_deadline')
def prop(display,window,atom):
    if not atom:return None
    check();actual=U();fmt=I();size=U();extra=U();data=c.POINTER(c.c_ubyte)()
    try:
        result=x.XGetWindowProperty(display,window,atom,0,1024,0,0,c.byref(actual),c.byref(fmt),
            c.byref(size),c.byref(extra),c.byref(data))
        if result or not data or extra.value:return None
        if fmt.value==8:return c.string_at(data,size.value)
        if fmt.value==32:return list(c.cast(data,c.POINTER(U))[:size.value])
        return None
    finally:
        if data:x.XFree(data)
def scalar(value):return value[0] if isinstance(value,list) and len(value)==1 else None
try:
    for name in [':0',':1']:
        check();display=x.XOpenDisplay(name.encode())
        if not display:out['displays'][name]={'connected':False};continue
        opened.append(display);root=int(x.XDefaultRootWindow(display));attrs=Attr()
        if not x.XGetWindowAttributes(display,root,c.byref(attrs)):raise RuntimeError('root_attributes')
        atoms={n:int(x.XInternAtom(display,n.encode(),1)) for n in names}
        focus=U();revert=I();x.XGetInputFocus(display,c.byref(focus),c.byref(revert))
        records=[];todo=[(root,0)];seen=set();truncated=False
        while todo:
            check();window,depth=todo.pop()
            if window in seen:continue
            seen.add(window)
            if len(seen)>1024 or depth>16:truncated=True;break
            tree_root=U();parent=U();children=c.POINTER(U)();count=c.c_uint()
            try:
                if not x.XQueryTree(display,window,c.byref(tree_root),c.byref(parent),c.byref(children),c.byref(count)):continue
                if count.value>1024:truncated=True;break
                todo.extend((int(children[i]),depth+1) for i in range(count.value))
            finally:
                if children:x.XFree(children)
            if window==root:continue
            attr=Attr()
            if not x.XGetWindowAttributes(display,window,c.byref(attr)):continue
            px=I();py=I();child=U()
            if not x.XTranslateCoordinates(display,window,root,0,0,c.byref(px),c.byref(py),c.byref(child)):continue
            values={n:prop(display,window,atoms[n]) for n in names}
            titles=[values[n] for n in ['WM_NAME','_NET_WM_NAME'] if isinstance(values[n],bytes)]
            pid=scalar(values['_NET_WM_PID']);webhelper=False
            if isinstance(pid,int) and pid>0:
                try:
                    webhelper=os.stat('/proc/%d'%pid).st_uid==os.getuid() and open('/proc/%d/comm'%pid).read().strip()=='steamwebhelper'
                except OSError:pass
            cls=values['WM_CLASS']
            records.append({'xid':window,'parent':int(parent.value),'root':root,'rect':[px.value,py.value,attr.width,attr.height],
                'inputOutput':attr.kind==1,'mapped':attr.map_state==2,'overrideRedirect':bool(attr.override_redirect),
                'titleNonceMatch':any(nonce in title for title in titles),
                'titleSha256':[hashlib.sha256(title).hexdigest() for title in titles],
                'classSha256':hashlib.sha256(cls).hexdigest() if isinstance(cls,bytes) else None,
                'pidSha256':hashlib.sha256(str(pid).encode()).hexdigest() if pid else None,'pidIsSteamWebhelper':webhelper,
                'steamOverlay':scalar(values['STEAM_OVERLAY']),'steamBigPicture':scalar(values['STEAM_BIGPICTURE']),
                'steamGame':scalar(values['STEAM_GAME']),'steamInputFocus':scalar(values['STEAM_INPUT_FOCUS']),
                'externalOverlay':scalar(values['GAMESCOPE_EXTERNAL_OVERLAY']),
                'opacity':scalar(values['_NET_WM_WINDOW_OPACITY'])})
        out['displays'][name]={'connected':True,'root':root,'rootSize':[attrs.width,attrs.height],
            'focusXid':int(focus.value),'windows':records,'complete':not truncated}
    out['xErrors']=errors[0];out['complete']=errors[0]==0 and all(d.get('complete',True) for d in out['displays'].values())
finally:
    for display in opened:x.XCloseDisplay(display)
print(json.dumps(out))
"""

def xid_snapshot(nonce):
    # Each read-only Xlib worker has a parent-enforced hard process deadline;
    # the worker also limits tree depth, node count, property length and time.
    result=subprocess.run([sys.executable,'-c',_XID_SNAPSHOT,nonce],capture_output=True,text=True,timeout=2.5,check=False)
    if result.returncode:raise RuntimeError('xid_inventory_refused')
    result=json.loads(result.stdout)
    if not result.get('complete'):raise RuntimeError('xid_inventory_incomplete')
    return result

async def native_xid_map(session,call,namespace,before,visible=False):
    if API_VERSION!=4 or before.get('apiContract')!=4 or before.get('coreVersion')!='1.32.0 (сборка 135)':
        raise RuntimeError('xid_installed_contract_refused')
    if any(before.get(k) for k in ['inRoom','reserved','playing','visible','activeDownloads']):
        raise RuntimeError('xid_busy_state_refused')
    with open(os.path.expanduser('~/.local/share/Steam/steamui/sp.js'),'rb') as stream:source_sha=hashlib.sha256(stream.read()).hexdigest()
    if source_sha!='692083495994d2b2cf686effd89c11fa987aefa45787cbfa212627c37eda9c7a':raise RuntimeError('xid_source_refused')
    nonce=uuid.uuid4().hex;key='__mdaAlphaScene_xid_'+nonce;title='mda-alpha-xid-'+nonce
    url='data:text/html;charset=utf-8,'+urllib.parse.quote('<!doctype html><title>'+title+'</title><body data-mda-owned="'+nonce+'"></body>',safe='')
    report={'status':'pending','apiVersion':API_VERSION,'coreVersion':before['coreVersion'],'pluginVersion':'0.10.0.25',
        'installedSteamSourceSha256':source_sha,'createdViews':0,'loadedURL':False,'shown':False,'captures':0,'propertyWrites':0,
        'compositionRequestsAdded':0,'foreignWindowCalls':0,'fullForeignTitlesExported':False,'mappingAccepted':False,
        'visibleRequested':visible,'visibleDeadlineMs':8000,
        'queryWorkerTimeoutSeconds':2.5,'queryWorkerInternalDeadlineSeconds':1.5,'queryTreeMaxNodesPerDisplay':1024,
        'queryTreeMaxDepth':16,'ownerDeadlineMs':18000,'boundsSequence':[[48,72,256,128],[80,104,192,96],[48,72,256,128]],
        'destroySourceContractVerified':True,'destroyVerified':False,'ownerRemoved':True,'initialInstances':None,'finalInstances':None,'explicitDestroyed':0}
    snapshots={};page=None;owner_created=False;visible_started=None
    async def native(function,*args):
        result=await call('Runtime.callFunctionOn',{'objectId':namespace,'functionDeclaration':function,
            'arguments':[{'value':arg} for arg in args],'returnByValue':True,'awaitPromise':True})
        return result['result'].get('value')
    def records(snapshot):
        return {(display,window['xid']):window for display,data in snapshot['displays'].items()
            if data.get('connected') for window in data['windows']}
    def sanitized_new(snapshot,baseline):
        return [{'display':display,**{k:v for k,v in window.items() if k!='steamGame'}}
            for (display,xid),window in records(snapshot).items() if (display,xid) not in baseline][:32]
    try:
        initial=await native(r"""function(){const r=SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance;
            return {initialInstances:this.U.s_Instances.length,finalInstances:this.U.s_Instances.length,
                pluginVerified:Array.from(window.DeckyPluginLoader?.plugins??[]).filter(p=>p.name==='MDA'&&p.version==='0.10.0.25').length===1,
                hiddenInitVerified:String(this.U.prototype.Init).includes('this.m_browserView=SteamClient.BrowserView.Create(this.m_browserViewOptions),this.m_browserView.SetVisible(!1)'),
                priorOwners:Object.keys(window).filter(k=>k.startsWith('__mdaAlphaScene_')).length};}""")
        report.update(initial)
        if not initial['pluginVerified'] or not initial['hiddenInitVerified'] or initial['priorOwners']:
            report['status']='refused_xid_native_contract';return report
        snapshots['baseline']=xid_snapshot(nonce);baseline=records(snapshots['baseline'])
        report['baselineCounts']={display:len(data.get('windows',[])) for display,data in snapshots['baseline']['displays'].items()}
        report['baselineInventorySha256']=hashlib.sha256(json.dumps(snapshots['baseline'],sort_keys=True).encode()).hexdigest()
        if not any(data.get('connected') for data in snapshots['baseline']['displays'].values()):
            report['status']='refused_xid_inventory_unavailable';return report
        owner_created=True
        created=await native(r"""async function(key,title,url,bounds){const klass=this.U,r=SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance,
            main=r.BrowserWindow,store=r.CompositionStateStore;
            const o={view:null,klass,main,store,initial:klass.s_Instances.length,timer:null,visibleTimer:null,
                visibilityCalls:[],deadline:performance.now()+18000,
                focusApp:store.GetCurrentlyFocusedAppidSubscribableValue().Value,
                focusWindow:store.GetCurrentlyFocusedWindowIDSubscribableValue().Value,active:main.document.activeElement,
                focused:main.document.hasFocus(),mode:store.GetCompositionState(),game:r.MainRunningAppID};
            o.snapshot=()=>JSON.stringify({counts:Array.from(store.m_mapCompositionStateRequests),
                debug:Array.from(store.m_mapCompostionRequestsDebugInfo,([name,state])=>[typeof name,String(name),state])});
            o.hash=async()=>Array.from(new Uint8Array(await main.crypto.subtle.digest('SHA-256',new TextEncoder().encode(o.snapshot()))))
                .map(v=>v.toString(16).padStart(2,'0')).join('');
            o.cleanup=()=>{if(window[key]!==o)return;try{if(o.view){o.visibilityCalls.push(false);o.view.GetBrowser()?.SetVisible(false);o.view.Destroy();}}
                finally{clearTimeout(o.timer);clearTimeout(o.visibleTimer);delete window[key];}};
            if(window[key])throw Error('xid_owner_collision');window[key]=o;o.timer=setTimeout(o.cleanup,18000);
            o.beforeSnapshot=o.snapshot();o.beforeSha=await o.hash();
            if(window[key]!==o||performance.now()>=o.deadline)throw Error('xid_owner_deadline');
            if(store.GetCompositionState()!==o.mode||store.GetCurrentlyFocusedAppidSubscribableValue().Value!==o.focusApp||
                store.GetCurrentlyFocusedWindowIDSubscribableValue().Value!==o.focusWindow||o.snapshot()!==o.beforeSnapshot)
                return {createdViews:0,loadedURL:false,refusalStatus:'refused_xid_context_changed',watchdogRegisteredBeforeCreate:true};
            try{o.view=r.CreateBrowserView(title);const n=o.view.GetBrowser();
                for(const name of ['SetVisible','SetBounds','GetBounds','SetFocus','SetBlockInput','EnableSteamInput'])
                    if(typeof n[name]!=='function')throw Error('xid_native_methods_missing');
                o.visibilityCalls.push(false);n.SetVisible(false);n.SetBlockInput(true);n.SetFocus(false);n.EnableSteamInput(false);n.SetBounds(...bounds);o.view.LoadURL(url);
                return {createdViews:1,loadedURL:true,watchdogRegisteredBeforeCreate:true,screen:[main.innerWidth,main.innerHeight],
                    mainDpr:main.devicePixelRatio,nativeBounds:n.GetBounds(),compositionSnapshotBeforeSha256:o.beforeSha};
            }catch(error){o.cleanup();throw error;}
        }""",key,title,url,report['boundsSequence'][0])
        report.update(created)
        if created.get('refusalStatus'):report['status']=created['refusalStatus'];return report
        deadline=time.monotonic()+4
        while time.monotonic()<deadline:
            async with session.get('http://127.0.0.1:8080/json/list') as response:targets=await response.json()
            target=next((t for t in targets if t.get('title')==title and t.get('url')==url),None)
            if target:page=await session.ws_connect(target['webSocketDebuggerUrl']);break
            await asyncio.sleep(.04)
        if page is None:raise RuntimeError('xid_owned_page_not_ready')
        await page.send_json({'id':1,'method':'Runtime.evaluate','params':{'expression':
            '({owned:document.body?.dataset.mdaOwned==='+json.dumps(nonce)+',ready:document.readyState,focused:document.hasFocus()})','returnByValue':True}})
        while True:
            message=await asyncio.wait_for(page.receive_json(),3)
            if message.get('id')==1:break
        identity=message.get('result',{}).get('result',{}).get('value',{})
        if identity!={'owned':True,'ready':'complete','focused':False}:raise RuntimeError('xid_owned_page_not_ready')
        report['ownedPageIdentityVerified']=True
        if visible:
            visible_started=time.monotonic()
            shown=await native(r"""function(key){const o=window[key];
                if(!o||performance.now()>=o.deadline||o.store.GetCompositionState()!==o.mode||
                    o.store.GetCurrentlyFocusedAppidSubscribableValue().Value!==o.focusApp||
                    o.store.GetCurrentlyFocusedWindowIDSubscribableValue().Value!==o.focusWindow||o.snapshot()!==o.beforeSnapshot)
                    throw Error('xid_context_changed');
                const n=o.view.GetBrowser();if(typeof n.SetWindowStackingOrder!=='function')throw Error('xid_native_methods_missing');
                n.SetWindowStackingOrder(1);o.visibleTimer=setTimeout(o.cleanup,8000);
                o.visibilityCalls.push(true);n.SetVisible(true);
                return {shown:true,watchdogRegisteredBeforeShow:true,ownStackingOrder:1};}""",key)
            report.update(shown)
        for index,bounds in enumerate(report['boundsSequence']):
            guarded=await native(r"""function(key,bounds){const o=window[key],r=SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance;
                if(!o||performance.now()>=o.deadline||o.main!==r.BrowserWindow||o.store.GetCompositionState()!==o.mode||
                    o.store.GetCurrentlyFocusedAppidSubscribableValue().Value!==o.focusApp||
                    o.store.GetCurrentlyFocusedWindowIDSubscribableValue().Value!==o.focusWindow||o.snapshot()!==o.beforeSnapshot)
                    throw Error('xid_context_changed');
                const n=o.view.GetBrowser();n.SetBounds(...bounds);return n.GetBounds();}""",key,bounds)
            if state()!=before:raise RuntimeError('xid_api_state_changed')
            label=['A1','B','A2'][index];snapshots[label]=xid_snapshot(nonce)
            report.setdefault('nativeBoundsObserved',{})[label]=guarded
            report.setdefault('newWindowsByPhase',{})[label]=sanitized_new(snapshots[label],baseline)
        common=set.intersection(*(set(records(snapshots[label]))-set(baseline) for label in ['A1','B','A2']))
        owned=[];eligible=[];linked=[];managed_linked=[]
        for candidate in common:
            rows=[records(snapshots[label])[candidate] for label in ['A1','B','A2']]
            if not all(row['pidIsSteamWebhelper'] for row in rows):continue
            if len({row['pidSha256'] for row in rows})!=1:continue
            scales=[1,report['mainDpr']]
            geometry=any(all(all(abs(actual-expected*scale)<=2 for actual,expected in zip(row['rect'],bounds))
                for row,bounds in zip(rows,report['boundsSequence'])) for scale in scales)
            top_level=all(row['parent']==row['root'] and row['inputOutput'] for row in rows)
            managed=top_level and all(row['steamOverlay']==1 and row['externalOverlay']!=1 for row in rows)
            if geometry:linked.append(candidate)
            if geometry and managed:managed_linked.append(candidate)
            if not all(row['titleNonceMatch'] for row in rows):continue
            owned.append(candidate)
            if geometry and managed:eligible.append(candidate)
        report.update(newCommonXidCount=len(common),nonceLinkedXidCount=len(owned),eligibleTopLevelOverlayXidCount=len(eligible),
            candidateXids=[{'display':display,'xid':xid} for display,xid in eligible],
            geometryLinkedXids=[{'display':display,'xid':xid} for display,xid in linked],
            geometryLinkedXidCount=len(linked),managedGeometryLinkedXidCount=len(managed_linked),
            geometryLinkedTopology='children_or_unmanaged_only' if linked and not managed_linked else
                'managed_toplevel_present' if managed_linked else 'no_geometry_linked_nodes')
        report['status']='pending_owned_xid_destruction' if len(eligible)==1 else \
            'refused_hidden_xid_not_realized' if not common else \
            'refused_child_or_unmanaged_xid' if linked and not managed_linked or owned else 'refused_hidden_xid_ambiguous'
    finally:
        try:
            if owner_created:
                cleanup=await native(r"""async function(key){const o=window[key],count=o?.view?1:0;
                    if(!o)return {ownerRemoved:true,explicitDestroyed:0,finalInstances:this.U.s_Instances.length,ownerExpired:true};
                    o.cleanup();const afterSha=await o.hash();
                    return {ownerRemoved:!(key in window),explicitDestroyed:count,finalInstances:this.U.s_Instances.length,
                        nativeVisibilityCalls:o.visibilityCalls,
                        mainActiveElementUnchanged:o.main.document.activeElement===o.active,mainFocusUnchanged:o.main.document.hasFocus()===o.focused,
                        focusedGameUnchanged:o.store.GetCurrentlyFocusedAppidSubscribableValue().Value===o.focusApp&&
                            o.store.GetCurrentlyFocusedWindowIDSubscribableValue().Value===o.focusWindow,
                        compositionModeUnchanged:o.store.GetCompositionState()===o.mode,compositionForeignStateUnchanged:o.snapshot()===o.beforeSnapshot,
                        compositionSnapshotBeforeSha256:o.beforeSha,compositionSnapshotAfterSha256:afterSha};}""",key)
                report.update(cleanup)
                snapshots['destroyed']=xid_snapshot(nonce)
                after=records(snapshots['destroyed'])
                report['newXidsRemainingAfterDestroy']=len(set(after)-set(baseline))
                report['allNonceLinkedXidsDestroyed']=not any(row['titleNonceMatch'] for row in after.values())
                report['eligibleXidsDestroyed']=all((candidate['display'],candidate['xid']) not in after for candidate in report.get('candidateXids',[]))
                report['geometryLinkedXidsDestroyed']=[{**candidate,'destroyed':(candidate['display'],candidate['xid']) not in after}
                    for candidate in report.get('geometryLinkedXids',[])]
                report['allGeometryLinkedXidsDestroyed']=all(candidate['destroyed'] for candidate in report['geometryLinkedXidsDestroyed'])
                report['destroyVerified']=report['explicitDestroyed']==report['createdViews'] and \
                    report['finalInstances']==report['initialInstances'] and report['allGeometryLinkedXidsDestroyed']
                if report['status']=='pending_owned_xid_destruction':
                    report['mappingAccepted']=report['allNonceLinkedXidsDestroyed'] and report['eligibleXidsDestroyed']
                    report['status']='verified_owned_toplevel_overlay_xid' if report['mappingAccepted'] else 'refused_owned_xid_not_destroyed'
            report['apiStateUnchanged']=before==state()
        finally:
            if page is not None:await page.close()
            report['ownedPageSocketClosed']=page is None or page.closed
            report['visibleElapsedSeconds']=round(time.monotonic()-visible_started,3) if visible_started else 0
    return report

async def alpha_scene(session,call,namespace,before):
    if before.get('playing'): raise RuntimeError('active_playback_refused')
    recovery=cleanup_recovery_control()
    nonce=uuid.uuid4().hex
    owner_key='__mdaAlphaScene_'+nonce
    colors=[[0,0,0],[255,0,255],[0,255,255],[255,255,255]]
    def page(layer):
        title='mda-alpha-%s-%s'%(nonce,layer)
        if layer=='lower':
            cells=''.join('<i style="background:rgb(%s)"></i>'%','.join(map(str,c)) for c in colors)
        else:
            # Same-frame opaque references calibrate ordinary straight alpha
            # and the observed extra source-alpha multiplication. Output RGB
            # alone cannot assume gamescope's color transform is the identity.
            def thirds(patches):
                return '<i>'+''.join('<b style="background:%s"></b>'%value for value in patches)+'</i>'
            quarters='<i><b style="height:25%;background:rgba(255,255,255,.5)"></b>'+\
                '<canvas id="alphaWebGL" width="64" height="32" style="display:block;width:100%;height:25%"></canvas>'+\
                '<b style="height:25%;background:#80ffff"></b><b style="height:25%;background:#40bfbf"></b></i>'
            cells=thirds(['#00ff00','#008000','#004000'])+'<i></i>'+quarters+'<i style="background:#000"></i>'
        html='<!doctype html><html><head><title>'+title+'</title><style>'+\
            'html,body{margin:0;width:100%;height:100%;overflow:hidden;background:transparent}'+\
            'body{display:grid;grid-template-columns:repeat(4,1fr)}i{display:block;height:100%}'+\
            'b{display:block;height:33.333333%}'+\
            '</style></head><body>'+cells+'</body>'
        if layer=='upper':
            html+='<script>const canvas=document.getElementById("alphaWebGL");'+\
                'const gl=canvas.getContext("webgl",{alpha:true,premultipliedAlpha:false,'+\
                'preserveDrawingBuffer:true,antialias:false});window.__mdaAlphaWebGL={available:!!gl};'+\
                'if(gl){gl.clearColor(1,1,1,.5);gl.clear(gl.COLOR_BUFFER_BIT);gl.finish();'+\
                'window.__mdaAlphaWebGL.attributes=gl.getContextAttributes();}</script>'
        html+='</html>'
        return title,'data:text/html;charset=utf-8,'+urllib.parse.quote(html,safe='')
    lower_title,lower_url=page('lower')
    upper_title,upper_url=page('upper')
    report={'apiVersion':API_VERSION,'createdViews':0,'shown':False,'fullFrameExported':False,
        'physicalInputInjected':False,'nativeInputMode':'SetBlockInput(true), SetFocus(false), EnableSteamInput(false)',
        'captures':{},'expectedUnderlayRGB':colors,'visibleDeadlineMs':12000,'ownerDeadlineMs':25000,
        'orphanRecoveryControl':recovery,'roomStateBefore':before}
    sockets=[]
    compositor=None
    began=time.monotonic()
    visible_started=None
    async def native(function,*args):
        response=await call('Runtime.callFunctionOn',{'objectId':namespace,'functionDeclaration':function,
            'arguments':[{'value':value} for value in args],'returnByValue':True,'awaitPromise':True})
        return response['result'].get('value')
    async def owned_page(title,url):
        deadline=time.monotonic()+4
        while time.monotonic()<deadline:
            async with session.get('http://127.0.0.1:8080/json/list') as response:
                targets=await response.json()
            target=next((target for target in targets if target.get('title')==title and target.get('url')==url),None)
            if target:
                socket_=await session.ws_connect(target['webSocketDebuggerUrl'])
                sockets.append(socket_)
                return socket_
            await asyncio.sleep(.04)
        raise RuntimeError('owned_page_not_ready')
    async def evaluate(socket_,expression):
        await socket_.send_json({'id':1,'method':'Runtime.evaluate','params':{
            'expression':expression,'returnByValue':True,'awaitPromise':True}})
        while True:
            message=await asyncio.wait_for(socket_.receive_json(),3)
            if message.get('id')!=1: continue
            if 'error' in message or message.get('result',{}).get('exceptionDetails'):
                raise RuntimeError('owned_page_evaluation_failed')
            return message['result']['result'].get('value')
    phase_function=r"""function(key,phase){
        const owner=window[key];if(!owner)throw Error('owner_expired');
        if(phase==='lower'){
            owner.visibleTimer=setTimeout(owner.cleanup,12000);
            owner.lower.GetBrowser().SetVisible(true);
            owner.lower.GetBrowser().SetBounds(...owner.bounds);
        }else if(phase==='upper'){
            owner.upper.GetBrowser().SetVisible(true);
            owner.upper.GetBrowser().SetBounds(...owner.bounds);
        }
        else if(phase==='fullscreen')owner.upper.GetBrowser().SetBounds(0,0,owner.screen[0],owner.screen[1]);
        else if(phase==='hidden'){
            owner.upper.GetBrowser().SetVisible(false);
            owner.upper.GetBrowser().SetBounds(...owner.bounds);
        }
        return {phase,instances:owner.klass.s_Instances.length};
    }"""
    try:
        # Capability checks and CEF watchdog registration precede either Create.
        initial=await native(r"""function(key,lowerURL,upperURL){
            const klass=this.U,root=SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance;
            const screen=[Number(root.BrowserWindow.innerWidth),Number(root.BrowserWindow.innerHeight)];
            if(screen.some(value=>!Number.isFinite(value)||value<400))throw Error('invalid_screen');
            const owner={klass,initial:klass.s_Instances.length,lower:null,upper:null,screen,
                bounds:[48,72,256,128],timer:null,visibleTimer:null,destroyed:0};
            owner.cleanup=()=>{
                if(window[key]!==owner)return;
                for(const view of [owner.upper,owner.lower]){
                    try{if(view){view.GetBrowser()?.SetVisible(false);view.Destroy();owner.destroyed++;}}
                    catch(error){}
                }
                clearTimeout(owner.timer);clearTimeout(owner.visibleTimer);delete window[key];
            };
            window[key]=owner;owner.timer=setTimeout(owner.cleanup,25000);
            try{
                for(const layer of ['lower','upper']){
                    const view=root.CreateBrowserView('mda-alpha-'+layer+'-'+key);
                    owner[layer]=view;
                    const native=view.GetBrowser();
                    for(const name of ['SetBounds','SetVisible','SetBlockInput','SetFocus','EnableSteamInput'])
                        if(typeof native[name]!=='function')throw Error('native_contract_missing');
                    native.SetVisible(false);native.SetBounds(...owner.bounds);
                    native.SetBlockInput(true);native.SetFocus(false);native.EnableSteamInput(false);
                    view.LoadURL(layer==='lower'?lowerURL:upperURL);
                }
                return {initialInstances:owner.initial,createdViews:2,screen,bounds:owner.bounds,
                    nativeOpacityType:typeof owner.upper.GetBrowser().SetOpacity,
                    nativeAlphaType:typeof owner.upper.GetBrowser().SetAlpha,
                    watchdogRegisteredBeforeCreate:true};
            }catch(error){owner.cleanup();throw error;}
        }""",owner_key,lower_url,upper_url)
        report.update(initial)
        lower=await owned_page(lower_title,lower_url)
        upper=await owned_page(upper_title,upper_url)
        for layer,socket_ in [('lower',lower),('upper',upper)]:
            identity=await evaluate(socket_,"({ready:document.readyState,title:document.title,viewport:[innerWidth,innerHeight],"+
                "dpr:devicePixelRatio,hasFocus:document.hasFocus(),background:getComputedStyle(document.body).backgroundColor,"+
                "webgl:window.__mdaAlphaWebGL??null})")
            if identity['ready']!='complete': raise RuntimeError('owned_page_not_ready')
            report[layer+'Document']={**identity,'title':layer+' owned nonce verified'}
        compositor=CompositorCapture()
        png=compositor.capture()
        dimensions=struct.unpack('>II',png[16:24])
        del png
        sx,sy=dimensions[0]/initial['screen'][0],dimensions[1]/initial['screen'][1]
        x,y,w,h=initial['bounds']
        # Interior only; edge resampling and any native border stay excluded.
        bounds=[round(x*sx)+4,round(y*sy)+4,round(w*sx)-8,round(h*sy)-8]
        report.update(pngDimensions=list(dimensions),cropBounds=bounds,coordinateScale=[sx,sy])
        cw,ch=bounds[2:]
        async def capture(label,positive):
            CAPTURE_DIAGNOSTIC['alphaPhase']=label
            last=None
            for _attempt in range(3):
                png=compositor.capture()
                raw=crop_pixels(png,bounds)
                del png
                pixels=[sample(raw,cw,ch,column) for column in range(4)]
                if label=='upper':
                    pixels[0]=sample(raw,cw,ch,0,1/6)
                    pixels[2]=sample(raw,cw,ch,2,1/8)
                if positive(pixels):
                    report['captures'][label]={'samplesRGB':pixels,'cropSha256':hashlib.sha256(raw).hexdigest(),
                        'pngBase64':base64.b64encode(own_png(raw,cw,ch)).decode(),'positiveControlsPassed':True}
                    return raw,pixels
                last=pixels
                await asyncio.sleep(.04)
            report['failedControlSamples']=last
            raise RuntimeError('owned_compositor_positive_control_failed')
        async def shown_ready(socket_,label):
            deadline=time.monotonic()+2
            while time.monotonic()<deadline:
                viewport=await evaluate(socket_,"[innerWidth,innerHeight]")
                if viewport[0]>=200 and viewport[1]>=100:
                    await evaluate(socket_,"new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))")
                    report[label+'ShownViewport']=viewport
                    return
                await asyncio.sleep(.04)
            report[label+'ShownViewport']=viewport
            raise RuntimeError('owned_visible_viewport_not_ready')
        await native(phase_function,owner_key,'lower')
        visible_started=time.monotonic()
        report['shown']=True
        await shown_ready(lower,'lower')
        def underlay_controls(pixels):
            return distance(pixels[0],[0,0,0])<5 and distance(pixels[3],[255,255,255])<5 and \
                pixels[1][0]-pixels[1][1]>100 and pixels[1][2]-pixels[1][1]>100 and \
                pixels[2][1]-pixels[2][0]>100 and pixels[2][2]-pixels[2][0]>100
        alone,lower_pixels=await capture('underlay',underlay_controls)
        await native(phase_function,owner_key,'upper')
        await shown_ready(upper,'upper')
        upper_raw,upper_pixels=await capture('upper',lambda pixels:pixels[0][1]-pixels[0][0]>100 and
            pixels[0][1]-pixels[0][2]>100 and distance(pixels[3],[0,0,0])<5)
        white_refs=[sample(upper_raw,cw,ch,2,level) for level in [5/8,7/8]]
        green_refs=[sample(upper_raw,cw,ch,0,level) for level in [.5,5/6]]
        webgl_pixel=sample(upper_raw,cw,ch,2,3/8)
        del upper_raw
        transparent_error=distance(upper_pixels[1],lower_pixels[1])
        white_errors=[distance(upper_pixels[2],reference) for reference in white_refs]
        white_error=min(white_errors)
        report.update(transparentError=transparent_error,whiteHalfBlendError=white_error,
            opaqueWhiteHalfBlendReferences=white_refs,whiteHalfBlendReferenceErrors=white_errors,
            opaqueGreenHalfBlendReferences=green_refs,
            nativeTransparentPixelsSupported=transparent_error<5,
            nativePartialAlphaObserved=transparent_error<5 and distance(upper_pixels[2],lower_pixels[2])>10,
            correctStraightHalfAlpha=transparent_error<5 and white_errors[0]<5,
            extraSourceAlphaMatches=transparent_error<5 and white_errors[1]<5,
            nativeContentAlphaSupported=transparent_error<5 and white_errors[0]<5,
            blendReferenceModels=['ordinary source*a + below*(1-a)',
                'extra source*a*a + below*(1-a)'])
        webgl_errors=[distance(webgl_pixel,reference) for reference in white_refs]
        report.update(webglPremultipliedAlphaFalseRGB=webgl_pixel,
            webglFalseVsDOMError=distance(webgl_pixel,upper_pixels[2]),
            webglFalseReferenceErrors=webgl_errors,
            webglFalseCorrectHalfAlpha=bool(report['upperDocument']['webgl'].get('available')) and webgl_errors[0]<5,
            webglFalseExtraSourceAlphaMatches=bool(report['upperDocument']['webgl'].get('available')) and webgl_errors[1]<5)
        # A full-screen rectangle retains blocked native input. Capture only
        # the same verified lower pattern, never another part of the profile.
        await evaluate(upper,"document.body.style.opacity='.5';({opacity:getComputedStyle(document.body).opacity,hasFocus:document.hasFocus()})")
        await native(phase_function,owner_key,'fullscreen')
        await evaluate(upper,"new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve(true))))")
        full_png=compositor.capture()
        fullscreen=crop_pixels(full_png,bounds)
        del full_png
        fullscreen_pixels=[sample(fullscreen,cw,ch,column) for column in range(4)]
        # In full-screen coordinates the first sample is inside green cell0.
        green_errors=[distance(fullscreen_pixels[0],reference) for reference in green_refs]
        report.update(fullscreenRootOpacity='.5',fullscreenSampleRGB=fullscreen_pixels[0],
            fullscreenHalfBlendReferenceErrors=green_errors,
            fullscreenHalfBlendError=min(green_errors),
            fullscreenCorrectStraightHalfAlpha=green_errors[0]<5,
            fullscreenExtraSourceAlphaMatches=green_errors[1]<5,
            fullscreenInputModeUnchanged=True,
            fullscreenOwnedDocument=await evaluate(upper,"({viewport:[innerWidth,innerHeight],hasFocus:document.hasFocus()})"))
        if report['nativePartialAlphaObserved'] and report['fullscreenHalfBlendError']<5:
            report['captures']['fullscreen-overlap']={'samplesRGB':fullscreen_pixels,
                'cropSha256':hashlib.sha256(fullscreen).hexdigest(),
                'pngBase64':base64.b64encode(own_png(fullscreen,cw,ch)).decode(),'positiveControlsPassed':True}
        await native(phase_function,owner_key,'hidden')
        restored,restored_pixels=await capture('restored-underlay',lambda pixels:all(
            distance(a,b)<5 for a,b in zip(pixels,lower_pixels)))
        report['underlayRestoredMaxPixelError']=max(abs(a-b) for a,b in zip(alone,restored))
        report['underlayRestored']=report['underlayRestoredMaxPixelError']<5
        report['visibleElapsedSeconds']=round(time.monotonic()-visible_started,3)
        report['sceneElapsedSeconds']=round(time.monotonic()-began,3)
    finally:
        try:
            cleanup=await native(r"""function(key){
                const owner=window[key];const before=this.U.s_Instances.length;
                const destroyed=owner?[owner.upper,owner.lower].filter(Boolean).length:0;
                owner?.cleanup();
                return {ownerRemoved:!(key in window),finalInstances:this.U.s_Instances.length,
                    explicitDestroyed:destroyed,cleanupSawInstances:before};
            }""",owner_key)
            report.update(cleanup)
        finally:
            for socket_ in sockets: await socket_.close()
            report['ownedPageSocketsClosed']=all(socket_.closed for socket_ in sockets)
            if compositor is not None:
                compositor.close()
                report['compositorSocketClosed']=True
            report['apiStateUnchanged']=before==state()
            report['captureDiagnostic']=dict(CAPTURE_DIAGNOSTIC)
            # No full frame or unvalidated crop enters failure output either.
            CAPTURE_DIAGNOSTIC['alphaCleanup']={key:report.get(key) for key in [
                'ownerRemoved','finalInstances','initialInstances','createdViews','explicitDestroyed',
                'ownedPageSocketsClosed','compositorSocketClosed','apiStateUnchanged']}
            CAPTURE_DIAGNOSTIC['alphaControls']={key:report.get(key) for key in [
                'failedControlSamples','pngDimensions','cropBounds','coordinateScale',
                'lowerDocument','upperDocument','lowerShownViewport','upperShownViewport',
                'transparentError','whiteHalfBlendError']}
    return report

async def dom_alpha_scene(session,call,namespace,before):
    # A main-document CSS result only counts when a separately owned native
    # underlay changes underneath it in the actual gamescope compositor.
    if API_VERSION!=4 or before.get('apiContract')!=4 or before.get('coreVersion')!='1.32.0 (сборка 135)':
        raise RuntimeError('dom_installed_contract_refused')
    if any(before.get(key) for key in ['inRoom','reserved','visible','playing','activeDownloads']):
        raise RuntimeError('dom_busy_state_refused')
    context=sys.argv[4] if len(sys.argv)>4 else 'home-no-lease'
    if context not in ['home-no-lease','game-notification-lease']:
        raise RuntimeError('dom_context_refused')
    game_mode=context=='game-notification-lease'
    sp_path=os.path.expanduser('~/.local/share/Steam/steamui/sp.js')
    with open(sp_path,'rb') as stream: sp_source=stream.read()
    sp_sha=hashlib.sha256(sp_source).hexdigest()
    if sp_sha!='692083495994d2b2cf686effd89c11fa987aefa45787cbfa212627c37eda9c7a':
        raise RuntimeError('dom_underlay_source_refused')
    source_guards=[b'82171:((je,te,t)=>{"use strict";t.d(te,{ig:()=>s,wy:()=>i});var e="11146165";const a=0,i=1,s=2}),',
        b'const M=E?N.ig:N.wy,H=b(O,M);',
        b'function b(O,m){return a.useCallback(()=>{O&&O.SetWindowStackingOrder(m)},[O,m])}']
    if game_mode:
        source_guards.extend([
            b'get CompositionStateStore(){return this.m_CompositionStateStore}',
            b'GetCompositionState(){return this.m_eLatestCompositionState}',
            b'GetCurrentlyFocusedAppidSubscribableValue(){return this.m_currentlyFocusedAppid}',
            b'GetCurrentlyFocusedWindowIDSubscribableValue(){return this.m_currentlyFocusedWindowID}',
            b'get MainRunningApp(){const A=this.MainRunningAppID;return A&&h.tw.GetAppOverviewByAppID(A)}',
            b'get MainRunningAppID(){if(!this.BUseSeparateOverlayWindows())return l.oy.MainRunningAppID;',
            b'AddMinimumCompositionStateRequest(E,v){this.ChangeMinimumCompositionStateRequest(null,E,v)}',
            b'RemoveMinimumCompositionStateRequest(E,v){this.ChangeMinimumCompositionStateRequest(E,null,v)}',
            b'ChangeMinimumCompositionStateRequest(E,v,B){E!=null&&this.m_mapCompostionRequestsDebugInfo.delete(B),v!=null&&(this.m_mapCompositionStateRequests.set(v,this.m_mapCompositionStateRequests.get(v)+1),this.m_mapCompostionRequestsDebugInfo.set(B,v)),E!=null&&this.m_mapCompositionStateRequests.set(E,this.m_mapCompositionStateRequests.get(E)-1),this.EnsureCorrectComposition()}'])
    if not all(value in sp_source for value in source_guards): raise RuntimeError('dom_underlay_source_refused')
    del sp_source
    nonce=uuid.uuid4().hex
    key='__mdaAlphaScene_dom_'+nonce
    title='mda-alpha-dom-underlay-'+nonce
    colors_a=[[0,0,0],[255,0,255],[0,255,255],[255,255,255]]
    colors_b=list(reversed(colors_a))
    cells=''.join('<i style="background:rgb(%s)"></i>'%','.join(map(str,c)) for c in colors_a)
    html='<!doctype html><html><head><title>'+title+'</title><style>'+\
        'html,body{margin:0;width:100%;height:100%;overflow:hidden;background:transparent}'+\
        'body{display:grid;grid-template-columns:repeat(4,1fr)}i{display:block;height:100%}'+\
        '</style></head><body>'+cells+'</body></html>'
    url='data:text/html;charset=utf-8,'+urllib.parse.quote(html,safe='')
    report={'status':'pending','apiVersion':API_VERSION,'coreVersion':before['coreVersion'],
        'pluginVersion':'0.10.0.25','installedSteamSourceSha256':sp_sha,'ownUnderlayStackingOrder':2,
        'createdViews':0,'shown':False,'captures':{},'fullFrameExported':False,'physicalInputInjected':False,
        'foreignNodesOrStylesChanged':False,'mainWindowNativePropertiesChanged':False,
        'visibleDeadlineMs':12000,'ownerDeadlineMs':25000,'roomStateBefore':before,
        'nativeTopCalibrationPassed':False,'separateUnderlayVerified':False,
        'compositorAlphaAccepted':False,'iframeTested':False,'sceneContext':context,
        'compositionLeaseRequested':game_mode,'compositionLeaseAdded':False}
    compositor=None
    lower=None
    visible_started=None
    async def native(function,*args):
        response=await call('Runtime.callFunctionOn',{'objectId':namespace,'functionDeclaration':function,
            'arguments':[{'value':value} for value in args],'returnByValue':True,'awaitPromise':True})
        return response['result'].get('value')
    async def evaluate(expression):
        await lower.send_json({'id':1,'method':'Runtime.evaluate','params':{
            'expression':expression,'returnByValue':True,'awaitPromise':True}})
        while True:
            message=await asyncio.wait_for(lower.receive_json(),3)
            if message.get('id')!=1: continue
            if 'error' in message or message.get('result',{}).get('exceptionDetails'):
                raise RuntimeError('owned_page_evaluation_failed')
            return message['result']['result'].get('value')
    async def guard():
        if state()!=before: raise RuntimeError('dom_state_changed')
        same=await native(r"""function(key){const o=window[key],r=SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance;
            return !!o&&r.BrowserWindow===o.main&&o.main.document===o.document&&o.scene.isConnected&&
                (!o.gameMode||(r.CompositionStateStore===o.store&&o.store.GetCompositionState()===1&&
                    r.MainRunningAppID===o.baselineGameId&&
                    o.store.GetCurrentlyFocusedAppidSubscribableValue().Value===o.baselineFocusedApp&&
                    o.store.GetCurrentlyFocusedWindowIDSubscribableValue().Value===o.baselineFocusedWindow&&
                    o.store.m_mapCompostionRequestsDebugInfo.get(o.leaseKey)===1&&o.foreignStateUnchanged()))&&
                Array.from(window.DeckyPluginLoader?.plugins??[]).filter(p=>p.name==='MDA'&&p.version==='0.10.0.25').length===1;
        }""",key)
        if not same: raise RuntimeError('dom_owner_identity_changed')
    async def phase(mode):
        await guard()
        return await native(r"""function(key,mode){const o=window[key];
            if(mode==='show')o.lower.GetBrowser().SetVisible(true);
            if(mode==='underlay')o.lower.GetBrowser().SetWindowStackingOrder(2);
            if(mode==='zero')o.candidate.style.opacity='0';
            if(mode==='opaque')o.candidate.style.opacity='1';
            if(mode==='half'){o.candidate.style.cssText+=';background:white;opacity:.5;height:25%';o.references.style.display='grid';}
            if(mode==='fullscreen')o.candidate.style.cssText+=';position:fixed;left:0;top:0;width:100vw;height:100vh';
            if(mode==='restore'){o.candidate.style.opacity='0';o.references.style.display='none';}
            return new Promise(resolve=>o.main.requestAnimationFrame(()=>o.main.requestAnimationFrame(()=>resolve(true))));
        }""",key,mode)
    async def palette(colors):
        await guard()
        await evaluate('(()=>{const c='+json.dumps(colors)+';Array.from(document.querySelectorAll("i")).forEach((e,i)=>e.style.backgroundColor="rgb("+c[i].join(",")+")");return new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(()=>r(true))));})()')
        await native(r"""function(key,colors){const o=window[key];
            o.references.replaceChildren();
            for(const color of colors){const column=o.document.createElement('div');
                for(const amount of [.5,.25]){const patch=o.document.createElement('div');patch.style.height='50%';
                    patch.style.backgroundColor='rgb('+color.map(c=>Math.round(255*amount+c*.5)).join(',')+')';column.appendChild(patch);}
                o.references.appendChild(column);}
            return true;
        }""",key,colors)
    try:
        visible_started=time.monotonic()
        initial=await native(r"""async function(key,url,gameMode){const klass=this.U,r=SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance;
            const main=r.BrowserWindow,d=main?.document;
            const plugins=Array.from(window.DeckyPluginLoader?.plugins??[]).filter(p=>p.name==='MDA');
            if(!d?.body||d.readyState!=='complete'||plugins.length!==1||plugins[0].version!=='0.10.0.25')throw Error('dom_identity_refused');
            const screen=[Number(main.innerWidth),Number(main.innerHeight)];
            if(screen.some(v=>!Number.isFinite(v)||v<400)||window[key])throw Error('dom_geometry_refused');
            const o={klass,initial:klass.s_Instances.length,main,document:d,screen,bounds:[48,72,256,128],
                scene:null,candidate:null,references:null,lower:null,timer:null,visibleTimer:null,
                baselineActive:d.activeElement,baselineFocus:d.hasFocus(),gameMode,store:r.CompositionStateStore,
                leaseKey:'mda-alpha-dom-lease-'+key,leaseAttempted:false,leaseAdded:false,leaseRemovalAttempted:false,
                deadlineAt:performance.now()+25000};
            o.cleanup=()=>{if(window[key]!==o)return;
                o.scene?.remove();try{if(o.lower){o.lower.GetBrowser()?.SetVisible(false);o.lower.Destroy();}}catch(error){}
                let releaseThrew=false;
                if(o.gameMode&&o.leaseAttempted&&o.store.m_mapCompostionRequestsDebugInfo.get(o.leaseKey)===1&&
                    o.store.m_mapCompositionStateRequests.get(1)>=1&&!o.leaseRemovalAttempted){
                    o.leaseRemovalAttempted=true;
                    try{o.store.RemoveMinimumCompositionStateRequest(1,o.leaseKey);}catch(error){releaseThrew=true;}}
                const store=o.store,debug=store?.m_mapCompostionRequestsDebugInfo,map=store?.m_mapCompositionStateRequests;
                const counts=typeof map?.entries==='function'?Array.from(map.entries()):[];
                const ownAbsent=!o.leaseAttempted||typeof debug?.has==='function'&&!debug.has(o.leaseKey);
                o.cleanupResult={compositionLeaseAdded:o.leaseAdded,
                    compositionLeaseReleased:ownAbsent,
                    compositionLeaseRemovalAttempted:o.leaseRemovalAttempted,compositionLeaseReleaseThrew:releaseThrew,
                    compositionRequestCountsNonnegative:counts.length===5&&counts.every(([state,count])=>Number.isInteger(state)&&Number.isInteger(count)&&count>=0),
                    compositionCountsAfter:counts,compositionModeAfter:typeof store?.GetCompositionState==='function'?store.GetCompositionState():null,
                    compositionForeignStateUnchanged:!gameMode||!o.leaseAttempted||o.foreignStateUnchanged?.()===true,
                    focusedGameUnchanged:!gameMode||!o.leaseAttempted||o.store.GetCurrentlyFocusedAppidSubscribableValue().Value===o.baselineFocusedApp&&
                        o.store.GetCurrentlyFocusedWindowIDSubscribableValue().Value===o.baselineFocusedWindow,
                    ownCompositionRequestsAfter:(typeof debug?.keys==='function'?Array.from(debug.keys()):[])
                        .filter(k=>typeof k==='string'&&k.startsWith('mda-alpha-dom-lease-')).length};
                clearTimeout(o.timer);clearTimeout(o.visibleTimer);delete window[key];};
            window[key]=o;o.timer=setTimeout(o.cleanup,25000);
            const result=extra=>({initialInstances:o.initial,createdViews:0,screen,bounds:o.bounds,
                watchdogRegisteredBeforeCreate:true,watchdogRegisteredBeforeLease:true,
                mainFocusBefore:o.baselineFocus,mainViewport:screen,mainDpr:main.devicePixelRatio,
                cspMetaCount:Array.from(d.querySelectorAll('meta[http-equiv]')).filter(e=>/content-security-policy/i.test(e.httpEquiv)).length,
                mainOriginShaOnly:true,mainURL:main.location.href,...extra});
            try{
                if(gameMode){
                    const store=o.store,counts=store?.m_mapCompositionStateRequests,debug=store?.m_mapCompostionRequestsDebugInfo;
                    if(store?.m_Instance!==r||['AddMinimumCompositionStateRequest','RemoveMinimumCompositionStateRequest',
                        'GetCompositionState','GetCurrentlyFocusedAppidSubscribableValue','GetCurrentlyFocusedWindowIDSubscribableValue']
                        .some(name=>typeof store?.[name]!=='function')||
                        ['entries','get','has','keys'].some(name=>typeof counts?.[name]!=='function'||typeof debug?.[name]!=='function'))
                        return result({refusalStatus:'refused_game_composition_contract'});
                    o.baselineCounts=new Map(counts);o.baselineDebug=new Map(debug);
                    o.baselineGameId=r.MainRunningAppID;
                    o.baselineFocusedApp=store.GetCurrentlyFocusedAppidSubscribableValue()?.Value;
                    o.baselineFocusedWindow=store.GetCurrentlyFocusedWindowIDSubscribableValue()?.Value;
                    o.foreignStateUnchanged=()=>{
                        const owned=debug.get(o.leaseKey)===1;
                        return counts.size===o.baselineCounts.size&&
                            Array.from(counts).every(([state,count])=>count-(state===1&&owned?1:0)===o.baselineCounts.get(state))&&
                            debug.size-(debug.has(o.leaseKey)?1:0)===o.baselineDebug.size&&
                            Array.from(o.baselineDebug).every(([name,state])=>debug.has(name)&&debug.get(name)===state);};
                    o.foreignSnapshot=()=>JSON.stringify({counts:Array.from(counts,([state,count])=>
                        [state,count-(state===1&&debug.get(o.leaseKey)===1?1:0)]).sort((a,b)=>a[0]-b[0]),
                        debug:Array.from(debug).filter(([name])=>name!==o.leaseKey).map(([name,state])=>[typeof name,String(name),state])});
                    o.foreignHash=async()=>Array.from(new Uint8Array(await main.crypto.subtle.digest('SHA-256',
                        new TextEncoder().encode(o.foreignSnapshot())))).map(v=>v.toString(16).padStart(2,'0')).join('');
                    const mode=store.GetCompositionState(),focused=o.baselineFocusedApp;
                    const gamePresent=!!r.MainRunningApp&&Number.isSafeInteger(o.baselineGameId)&&o.baselineGameId>0;
                    const focusedNonSteam=Number.isSafeInteger(focused)&&focused>0&&![769,413090].includes(focused);
                    const validCounts=counts.size===5&&[0,1,2,3,4].every(state=>
                        Number.isInteger(counts.get(state))&&counts.get(state)>=0);
                    o.contextBefore={compositionMode:mode,lastPushedMode:store.m_eLastPushedToWebHelperCompositionState?.eCompositionMode,
                        activeGamePresent:gamePresent,focusedNonSteam,focusedGameMatchesMain:focused===o.baselineGameId,
                        ownLeaseKeyAbsent:!debug.has(o.leaseKey),requestCountsNonnegative:validCounts};
                    if(mode!==0||o.contextBefore.lastPushedMode!==0||!gamePresent||!focusedNonSteam||
                        focused!==o.baselineGameId||!validCounts||debug.has(o.leaseKey)||
                        Array.from(debug.keys()).some(k=>typeof k==='string'&&k.startsWith('mda-alpha-dom-lease-')))
                        return result({refusalStatus:'refused_game_context_preflight',gameContextBefore:o.contextBefore});
                    if(typeof main.crypto?.subtle?.digest!=='function')
                        return result({refusalStatus:'refused_game_composition_contract',gameContextBefore:o.contextBefore});
                    o.baselineForeignSha256=await o.foreignHash();
                    if(window[key]!==o||performance.now()>=o.deadlineAt)throw Error('dom_owner_deadline');
                    if(store.GetCompositionState()!==0||!o.foreignStateUnchanged()||
                        store.GetCurrentlyFocusedAppidSubscribableValue().Value!==focused||r.MainRunningAppID!==o.baselineGameId)
                        return result({refusalStatus:'refused_game_context_preflight',gameContextBefore:o.contextBefore});
                    // This watchdog and the owner watchdog exist BEFORE Add. The
                    // installed method can throw after changing its counters.
                    o.visibleDeadlineAt=performance.now()+12000;o.visibleTimer=setTimeout(o.cleanup,12000);o.leaseAttempted=true;
                    let addThrew=false;
                    try{store.AddMinimumCompositionStateRequest(1,o.leaseKey);}catch(error){addThrew=true;}
                    o.leaseAdded=debug.get(o.leaseKey)===1;
                    const verified=!addThrew&&o.leaseAdded&&counts.get(1)===o.baselineCounts.get(1)+1&&
                        o.foreignStateUnchanged()&&store.GetCompositionState()===1&&
                        store.GetCurrentlyFocusedAppidSubscribableValue().Value===focused&&
                        store.GetCurrentlyFocusedWindowIDSubscribableValue().Value===o.baselineFocusedWindow;
                    o.leaseEvidence={gameContextBefore:o.contextBefore,compositionLeaseAdded:o.leaseAdded,
                        compositionLeaseAddThrew:addThrew,compositionLeaseAcquisitionVerified:verified,
                        compositionCountsBefore:Array.from(o.baselineCounts),compositionCountsDuring:Array.from(counts),
                        compositionForeignBaselineSha256:o.baselineForeignSha256,
                        compositionForeignDuringSha256:await o.foreignHash(),compositionModeDuring:store.GetCompositionState()};
                    if(window[key]!==o||performance.now()>=o.visibleDeadlineAt)throw Error('dom_owner_deadline');
                    if(!verified)return result({...o.leaseEvidence,refusalStatus:'refused_game_composition_lease'});
                }
                const scene=d.createElement('div');o.scene=scene;scene.id=key;scene.tabIndex=-1;scene.inert=true;
                scene.setAttribute('aria-hidden','true');scene.style.cssText='position:fixed;left:48px;top:72px;width:256px;height:128px;z-index:2147483647;pointer-events:none';
                const candidate=d.createElement('div');o.candidate=candidate;candidate.style.cssText='position:absolute;inset:0;background:#00ff00;opacity:1;pointer-events:none';
                const references=d.createElement('div');o.references=references;references.style.cssText='display:none;position:absolute;left:0;top:50%;width:100%;height:50%;grid-template-columns:repeat(4,1fr);z-index:1;pointer-events:none';
                scene.append(candidate,references);if(!gameMode)o.visibleTimer=setTimeout(o.cleanup,12000);d.body.appendChild(scene);
                return result(o.leaseEvidence??{});
            }catch(error){o.cleanup();throw error;}
        }""",key,url,game_mode)
        main_url=initial.pop('mainURL')
        if initial.get('refusalStatus'):
            report.update(initial);report['status']=initial['refusalStatus'];return report
        parsed=urllib.parse.urlsplit(main_url)
        report['mainOriginSha256']=hashlib.sha256((parsed.scheme+'://'+parsed.netloc).encode()).hexdigest()
        report['cspResponseHeaders']={'status':'not_read','metaAbsenceDoesNotProveHeaderAbsence':True}
        if parsed.scheme in ['http','https'] and parsed.hostname in ['127.0.0.1','localhost','steamloopback.host']:
            try:
                async with session.head(main_url,allow_redirects=False,timeout=aiohttp.ClientTimeout(total=1)) as response:
                    policies=[response.headers.get(name,'') for name in ['Content-Security-Policy','Content-Security-Policy-Report-Only']]
                    report['cspResponseHeaders']={'status':'read','httpStatus':response.status,
                        'present':[bool(value) for value in policies],
                        'policySha256':[hashlib.sha256(value.encode()).hexdigest() for value in policies],
                        'directiveNames':[[part.strip().split(' ',1)[0] for part in value.split(';') if part.strip()] for value in policies]}
            except (aiohttp.ClientError,asyncio.TimeoutError): report['cspResponseHeaders']['status']='request_unavailable'
        del main_url
        report.update(initial)
        geometry=await native(r"""function(key){const o=window[key],d=o.document,w=o.main,r=SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance;
            return new Promise(resolve=>w.requestAnimationFrame(()=>w.requestAnimationFrame(()=>{
                const rectangle=e=>{const r=e.getBoundingClientRect();return {x:r.x,y:r.y,width:r.width,height:r.height}};
                const style=e=>{const s=w.getComputedStyle(e);return {display:s.display,visibility:s.visibility,
                    opacity:s.opacity,background:s.backgroundColor,position:s.position,pointerEvents:s.pointerEvents,
                    contentVisibility:s.contentVisibility,transform:s.transform,zoom:s.zoom,clipPath:s.clipPath,zIndex:s.zIndex}};
                const rect=rectangle(o.candidate),scene=style(o.scene),candidate=style(o.candidate);
                const nav=window.GamepadNavTree?.m_context?.m_controller||window.FocusNavController;
                const context=nav?.m_ActiveContext||nav?.m_LastActiveContext;
                const tree=context?.m_rgGamepadNavigationTrees?.find(t=>t.m_ID==='GamepadUI_Full_Root'||t.m_ID==='root_1_');
                const canonical=document.title==='SP'?window:tree?.Root?.Element?.ownerDocument?.defaultView;
                const v=w.visualViewport;
                const hit=d.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2);
                const valid=canonical===w&&rect.width>=200&&rect.height>=100&&rect.x>=0&&rect.y>=0&&
                    rect.x+rect.width<=w.innerWidth&&rect.y+rect.height<=w.innerHeight&&
                    [scene,candidate].every(s=>s.display!=='none'&&s.visibility==='visible'&&s.opacity==='1')&&
                    candidate.background==='rgb(0, 255, 0)'&&o.candidate.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
                o.bounds=[rect.x,rect.y,rect.width,rect.height].map(Math.round);
                resolve({valid,rect,sceneStyle:scene,candidateStyle:candidate,canonicalFindSPIsStoreMain:canonical===w,
                    candidateCheckVisibility:o.candidate.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}),
                    hitIsOwn:o.scene.contains(hit),hitIsBody:hit===d.body,hitTestingDisabledByOwnPointerEvents:scene.pointerEvents==='none',
                    ownParentIsBody:o.scene.parentElement===d.body,ownSceneIsMainHTMLElement:o.scene instanceof w.HTMLElement,
                    ownedNodesWithId:d.querySelectorAll('[id="'+key+'"]').length,
                    fullscreenElementPresent:!!d.fullscreenElement,fullscreenContainsOwnScene:!!d.fullscreenElement?.contains(o.scene),
                    modalDialogCount:w.CSS.supports('selector(:modal)')?d.querySelectorAll('dialog:modal').length:null,
                    openPopoverCount:w.CSS.supports('selector(:popover-open)')?d.querySelectorAll(':popover-open').length:null,
                    compositionMode:o.main===r?.BrowserWindow?r.CompositionStateStore.GetCompositionState():null,
                    visualViewport:v?{width:v.width,height:v.height,scale:v.scale,offsetLeft:v.offsetLeft,offsetTop:v.offsetTop}:null,
                    actualNativeBounds:o.bounds});
            })));
        }""",key)
        report['ownedDOMGeometry']=geometry
        if not geometry['valid']:
            report['status']='refused_owned_dom_computed_visibility';return report
        if geometry['fullscreenElementPresent'] and not geometry['fullscreenContainsOwnScene'] or \
            geometry['modalDialogCount'] or geometry['openPopoverCount']:
            report['status']='refused_owned_dom_outside_top_layer';return report
        await guard()
        created=await native(r"""function(key,url){const o=window[key],r=SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance;
            const view=r.CreateBrowserView('mda-alpha-dom-'+key);o.lower=view;const n=view.GetBrowser();
            for(const name of ['SetBounds','SetVisible','SetBlockInput','SetFocus','EnableSteamInput','SetWindowStackingOrder'])
                if(typeof n[name]!=='function')throw Error('own_underlay_native_contract_missing');
            n.SetVisible(false);n.SetBlockInput(true);n.SetFocus(false);n.EnableSteamInput(false);
            n.SetBounds(...o.bounds);n.SetWindowStackingOrder(1);view.LoadURL(url);
            return {createdViews:1,bounds:o.bounds,nativeCalibrationStackingOrder:1};
        }""",key,url)
        report.update(created)
        deadline=time.monotonic()+4
        while time.monotonic()<deadline:
            async with session.get('http://127.0.0.1:8080/json/list') as response: targets=await response.json()
            target=next((t for t in targets if t.get('title')==title and t.get('url')==url),None)
            if target:
                lower=await session.ws_connect(target['webSocketDebuggerUrl']);break
            await asyncio.sleep(.04)
        if lower is None: raise RuntimeError('owned_page_not_ready')
        identity=await evaluate('({ready:document.readyState,hasFocus:document.hasFocus()})')
        if identity['ready']!='complete' or identity['hasFocus']: raise RuntimeError('owned_page_not_ready')
        report['lowerDocument']=identity
        compositor=CompositorCapture()
        png=compositor.capture();dimensions=struct.unpack('>II',png[16:24]);del png
        sx,sy=dimensions[0]/initial['screen'][0],dimensions[1]/initial['screen'][1]
        own_rect=geometry['rect'];dpr=initial['mainDpr']
        bounds=[round(own_rect['x']*dpr)+4,round(own_rect['y']*dpr)+4,
            round(own_rect['width']*dpr)-8,round(own_rect['height']*dpr)-8]
        report.update(pngDimensions=list(dimensions),cropBounds=bounds,coordinateScale=[sx,sy])
        cw,ch=bounds[2:]
        async def capture(label,fraction=.5,positive=None):
            for attempt in range(3 if positive else 1):
                await guard();CAPTURE_DIAGNOSTIC['domPhase']=label
                png=compositor.capture();raw=crop_pixels(png,bounds);del png
                pixels=[sample(raw,cw,ch,column,fraction) for column in range(4)]
                report.setdefault('measurements',{})[label]={'samplesRGB':pixels,
                    'cropSha256':hashlib.sha256(raw).hexdigest(),'captureAttempts':attempt+1}
                if positive is None or positive(pixels): return raw,pixels
                await asyncio.sleep(.04)
            return raw,pixels
        def control(pixels,colors):
            # Display color management may warm opaque white. Establish owned
            # palette identity by luminance/channel signatures and reversal,
            # then use the observed top samples for the alpha0 comparison.
            def signature(pixel,color):
                if color==[0,0,0]: return max(pixel)<70
                if color==[255,255,255]: return min(pixel)>140
                if color==[255,0,255]: return pixel[0]-pixel[1]>100
                if color==[0,255,255]: return pixel[1]-pixel[0]>100
                return False
            return all(signature(pixel,color) for pixel,color in zip(pixels,colors))
        await phase('show');report['shown']=True
        deadline=time.monotonic()+2
        while time.monotonic()<deadline:
            if await evaluate('innerWidth>=200&&innerHeight>=100'): break
            await asyncio.sleep(.04)
        else: raise RuntimeError('owned_visible_viewport_not_ready')
        calibrated={}
        for label,colors in [('A',colors_a),('B',colors_b)]:
            await palette(colors)
            _,pixels=await capture('native-top-calibration-'+label,positive=lambda pixels:control(pixels,colors))
            calibrated[label]=pixels
            if not control(pixels,colors):
                report['status']='refused_native_top_capture_calibration';return report
        report['nativeTopPalettePairMaxError']=max(distance(a,b) for a,b in zip(calibrated['A'],reversed(calibrated['B'])))
        if report['nativeTopPalettePairMaxError']>=5:
            report['status']='refused_native_top_capture_calibration';return report
        report['nativeTopCalibrationPassed']=True
        await phase('underlay')
        def opaque_dom_visible(pixels):
            return all(pixel[1]-max(pixel[0],pixel[2])>100 for pixel in pixels)
        await palette(colors_a)
        _,opaque_a=await capture('opaque-dom-over-A',positive=opaque_dom_visible)
        await palette(colors_b)
        _,opaque_b=await capture('opaque-dom-over-B',positive=lambda pixels:opaque_dom_visible(pixels) and
            all(distance(a,b)<5 for a,b in zip(opaque_a,pixels)))
        report['opaqueDOMSentinelVisible']=opaque_dom_visible(opaque_a+opaque_b)
        report['opaqueDOMIgnoresUnderlay']=all(distance(a,b)<5 for a,b in zip(opaque_a,opaque_b))
        if not report['opaqueDOMSentinelVisible'] or not report['opaqueDOMIgnoresUnderlay']:
            report['status']='refused_main_dom_sentinel_not_above_owned_underlay';return report
        await phase('zero')
        def matches_calibrated(pixels,label):
            return all(distance(pixel,reference)<5 for pixel,reference in zip(pixels,calibrated[label]))
        raw_b,pixels_b=await capture('alpha0-underlay-B',positive=lambda pixels:matches_calibrated(pixels,'B'))
        if not matches_calibrated(pixels_b,'B'):
            report['status']='refused_separate_underlay_not_visible';return report
        await palette(colors_a)
        raw_a,pixels_a=await capture('alpha0-underlay-A',positive=lambda pixels:matches_calibrated(pixels,'A'))
        if not matches_calibrated(pixels_a,'A') or any(distance(a,b)<100 for a,b in zip(pixels_a,pixels_b)):
            report['status']='refused_separate_underlay_changes_not_observed';return report
        report['separateUnderlayVerified']=True
        await phase('half')
        half_results=[]
        candidate_hashes=[]
        for label,colors in [('A',colors_a),('B',colors_b)]:
            await palette(colors)
            source=await native('function(key){return window[key].candidate.outerHTML}',key)
            candidate_hashes.append(hashlib.sha256(source.encode()).hexdigest())
            raw,pixels=await capture('dom-half-over-'+label,1/8)
            refs=[[sample(raw,cw,ch,column,y) for column in range(4)] for y in [5/8,7/8]]
            errors=[max(distance(p,r) for p,r in zip(pixels,row)) for row in refs]
            half_results.append(errors)
            report.setdefault('halfReferenceErrors',{})[label]=errors
        report['domCandidateUnchangedBetweenUnderlays']=candidate_hashes[0]==candidate_hashes[1]
        if not report['domCandidateUnchangedBetweenUnderlays']: raise RuntimeError('dom_candidate_changed')
        report['domCorrectHalfAlpha']=all(errors[0]<5 for errors in half_results)
        report['domExtraSourceAlphaMatches']=all(errors[1]<5 for errors in half_results)
        report['compositorAlphaAccepted']=report['domCorrectHalfAlpha']
        await phase('fullscreen')
        raw,pixels=await capture('fullscreen-half-over-B',1/8)
        ref=[sample(raw,cw,ch,column,5/8) for column in range(4)]
        report['fullscreenHalfReferenceError']=max(distance(p,r) for p,r in zip(pixels,ref))
        await phase('restore')
        restored,restored_pixels=await capture('restored-underlay-B')
        report['underlayRestoredMaxPixelError']=max(abs(a-b) for a,b in zip(raw_b,restored))
        report['underlayRestored']=report['underlayRestoredMaxPixelError']<5
        report['status']='measured_correct_main_dom_alpha' if report['compositorAlphaAccepted'] else 'measured_incorrect_main_dom_alpha'
        return report
    finally:
        try:
            cleanup=await native(r"""async function(key){const o=window[key],initial=o?.initial,
                activeSame=o?o.document.activeElement===o.baselineActive:null,focusSame=o?o.document.hasFocus()===o.baselineFocus:null,
                created=o?.lower?1:0;o?.cleanup();
                const foreignAfter=o?.gameMode&&o.baselineForeignSha256&&o.foreignHash?await o.foreignHash():null;
                return {...o?.cleanupResult,compositionForeignAfterSha256:foreignAfter,
                    ownerRemoved:!(key in window),ownedDOMNodesAfter:SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance.BrowserWindow.document.querySelectorAll('[id="'+key+'"]').length,
                    initialInstances:initial,finalInstances:this.U.s_Instances.length,explicitDestroyed:created,
                    mainActiveElementUnchanged:activeSame,mainFocusUnchanged:focusSame};
            }""",key)
            report.update(cleanup)
        finally:
            if lower is not None: await lower.close()
            report['ownedPageSocketClosed']=lower is None or lower.closed
            if compositor is not None: compositor.close()
            report['compositorSocketClosed']=True
            report['apiStateUnchanged']=before==state()
            report['visibleElapsedSeconds']=round(time.monotonic()-visible_started,3) if visible_started else 0
            report['captureDiagnostic']=dict(CAPTURE_DIAGNOSTIC)
            CAPTURE_DIAGNOSTIC['domCleanup']={k:report.get(k) for k in ['ownerRemoved','ownedDOMNodesAfter',
                'initialInstances','finalInstances','explicitDestroyed','apiStateUnchanged','mainFocusUnchanged',
                'compositionLeaseReleased','compositionRequestCountsNonnegative','ownCompositionRequestsAfter']}


async def main():
    CAPTURE_DIAGNOSTIC['priorSignedOrphansRemoved']=len(cleanup_orphan_captures())
    before=state()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
        async with session.get('http://127.0.0.1:8080/json/list') as response:
            targets=await response.json()
        target=next(x for x in targets if x['title']=='SharedJSContext')
        async with session.ws_connect(target['webSocketDebuggerUrl']) as ws:
            number=0
            async def call(method,params):
                nonlocal number
                number+=1
                request=number
                await ws.send_json({'id':request,'method':method,'params':params})
                while True:
                    message=await asyncio.wait_for(ws.receive_json(),5)
                    if message.get('id')!=request: continue
                    if 'error' in message: raise RuntimeError('cdp_refused')
                    result=message.get('result',{})
                    if result.get('exceptionDetails'): raise RuntimeError('cef_exception')
                    return result
            function=await call('Runtime.evaluate',{'expression':
                'SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance.CreateBrowserView'})
            props=await call('Runtime.getProperties',{'objectId':function['result']['objectId'],'ownProperties':True})
            scopes=next(x['value']['objectId'] for x in props['internalProperties'] if x['name']=='[[Scopes]]')
            refs=await call('Runtime.getProperties',{'objectId':scopes,'ownProperties':True})
            namespace=None
            for ref in refs['result']:
                oid=ref.get('value',{}).get('objectId')
                if not oid: continue
                values=await call('Runtime.getProperties',{'objectId':oid,'ownProperties':True})
                namespace=next((x['value']['objectId'] for x in values['result']
                                if x['name']=='p' and x.get('value',{}).get('objectId')),None)
                if namespace: break
            if not namespace: raise RuntimeError('browser_class_not_found')
            # Read the Destroy implementation before permitting any creation.
            method=await call('Runtime.callFunctionOn',{'objectId':namespace,'returnByValue':True,
                'functionDeclaration':'function(){return String(this.U.prototype.Destroy)}'})
            destroy_source=method['result']['value']
            if 'SteamClient.BrowserView.Destroy' not in destroy_source or 's_Instances.splice' not in destroy_source:
                raise RuntimeError('destroy_contract_unverified')
            if len(sys.argv)>1 and sys.argv[1]=='alpha-scene':
                report=await asyncio.wait_for(alpha_scene(session,call,namespace,before),24)
                print(json.dumps(report))
                return
            if len(sys.argv)>1 and sys.argv[1]=='dom-alpha-scene':
                report=await asyncio.wait_for(dom_alpha_scene(session,call,namespace,before),24)
                print(json.dumps(report))
                return
            if len(sys.argv)>1 and sys.argv[1] in ['native-xid-map','native-xid-map-visible']:
                report=await asyncio.wait_for(native_xid_map(session,call,namespace,before,sys.argv[1]=='native-xid-map-visible'),24)
                print(json.dumps(report))
                return
            if len(sys.argv)>1 and sys.argv[1]=='game-preflight':
                with open(os.path.expanduser('~/.local/share/Steam/steamui/sp.js'),'rb') as stream:
                    source_sha=hashlib.sha256(stream.read()).hexdigest()
                if source_sha!='692083495994d2b2cf686effd89c11fa987aefa45787cbfa212627c37eda9c7a':
                    raise RuntimeError('dom_underlay_source_refused')
                inspected=await call('Runtime.callFunctionOn',{'objectId':namespace,'returnByValue':True,
                    'functionDeclaration':r"""function(){const r=SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance,
                        store=r?.CompositionStateStore,game=r?.MainRunningAppID;
                        const methods=['GetCompositionState','GetCurrentlyFocusedAppidSubscribableValue',
                            'GetCurrentlyFocusedWindowIDSubscribableValue'].every(name=>typeof store?.[name]==='function');
                        const focused=methods?store.GetCurrentlyFocusedAppidSubscribableValue()?.Value:null;
                        const mode=methods?store.GetCompositionState():null;
                        const last=store?.m_eLastPushedToWebHelperCompositionState?.eCompositionMode;
                        const gamePresent=Number.isSafeInteger(game)&&game>0&&!!r.MainRunningApp;
                        const nonSteam=Number.isSafeInteger(focused)&&focused>0&&![769,413090].includes(focused);
                        const debug=store?.m_mapCompostionRequestsDebugInfo,counts=store?.m_mapCompositionStateRequests;
                        const entries=typeof counts?.entries==='function'?Array.from(counts):[];
                        const own=typeof debug?.keys==='function'?Array.from(debug.keys())
                            .filter(key=>typeof key==='string'&&key.startsWith('mda-alpha-dom-lease-')).length:null;
                        const valid=entries.length===5&&entries.every(([state,count])=>Number.isInteger(state)&&Number.isInteger(count)&&count>=0);
                        const plugin=Array.from(window.DeckyPluginLoader?.plugins??[]).filter(p=>p.name==='MDA'&&p.version==='0.10.0.25').length===1;
                        return {compositionMode:mode,lastPushedMode:last,compositionStoreOwnedByMain:store?.m_Instance===r,
                            focusAccessorMethodsPresent:methods,mainGamePresent:gamePresent,focusedNonSteam:nonSteam,
                            focusedGameMatchesMain:gamePresent&&focused===game,mainDocumentHasFocus:r?.BrowserWindow?.document?.hasFocus(),
                            minimumRequestCounts:entries,requestCountsNonnegative:valid,ownedCompositionRequests:own,
                            pluginVersionGuardPassed:plugin,initialInstances:this.U.s_Instances.length,finalInstances:this.U.s_Instances.length,
                            readOnlyGameContextReady:methods&&plugin&&mode===0&&last===0&&gamePresent&&nonSteam&&focused===game&&valid&&own===0};}"""})
                report=inspected['result']['value']
                report.update(apiStateUnchanged=before==state(),roomState=before,apiVersion=API_VERSION,
                    installedSteamSourceSha256=source_sha,createdViews=0,shown=False,captures=0,compositionRequestsAdded=0)
                report['readOnlyGameContextReady']=report['readOnlyGameContextReady'] and API_VERSION==4 and \
                    before.get('apiContract')==4 and before.get('coreVersion')=='1.32.0 (сборка 135)' and \
                    not any(before.get(key) for key in ['inRoom','reserved','visible','playing','activeDownloads'])
                print(json.dumps(report))
                return
            if len(sys.argv)>1 and sys.argv[1]=='cleanup-audit':
                audited=await call('Runtime.callFunctionOn',{'objectId':namespace,'returnByValue':True,
                    'functionDeclaration':r"""function(){const store=SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance.CompositionStateStore;
                        return {initialInstances:this.U.s_Instances.length,
                        finalInstances:this.U.s_Instances.length,
                        ownedWindowKeys:Object.keys(window).filter(key=>key.startsWith('__mdaAlphaScene_')).length,
                        ownedCompositionRequests:Array.from(store.m_mapCompostionRequestsDebugInfo.keys())
                            .filter(key=>typeof key==='string'&&key.startsWith('mda-alpha-dom-lease-')).length,
                        compositionRequestCountsNonnegative:Array.from(store.m_mapCompositionStateRequests.values())
                            .every(count=>Number.isInteger(count)&&count>=0)}}"""})
                report=audited['result']['value']
                async with session.get('http://127.0.0.1:8080/json/list') as response:
                    current_targets=await response.json()
                report['ownedNativeTargets']=sum(target.get('title','').startswith('mda-alpha-')
                    for target in current_targets)
                directories=0
                for path in glob.glob('/tmp/mda-alpha-capture-*'):
                    try:
                        owner=json.loads(open(os.path.join(path,'.owner')).read())
                        if owner.get('signature')=='MDA_ALPHA_CAPTURE_V2' and owner.get('uid')==os.getuid(): directories+=1
                    except (OSError,ValueError): pass
                watchdogs=0
                for path in glob.glob('/proc/[0-9]*/cmdline'):
                    try:
                        if os.stat(path).st_uid!=os.getuid(): continue
                        command=open(path,'rb').read(131072)
                        if b'MDA_ALPHA_CAPTURE_V2' in command and b'mda-alpha-capture-' in command: watchdogs+=1
                    except OSError: pass
                report.update(signedCaptureDirectories=directories,ownedCaptureWatchdogs=watchdogs,
                    priorSignedOrphansRemoved=CAPTURE_DIAGNOSTIC['priorSignedOrphansRemoved'],
                    apiStateUnchanged=before==state(),roomState=before,apiVersion=API_VERSION,
                    createdViews=0,shown=False)
                print(json.dumps(report))
                return
            if len(sys.argv)>1 and sys.argv[1]=='capture-preflight':
                initial=await call('Runtime.callFunctionOn',{'objectId':namespace,'returnByValue':True,
                    'functionDeclaration':'function(){return this.U.s_Instances.length}'})
                CAPTURE_DIAGNOSTIC.update(initialInstances=initial['result']['value'],createdViews=0,
                    shown=False,physicalFilesCreated=0,screenshotTakenAck=False)
                capture=CompositorCapture()
                try:
                    pixels=capture.capture()
                    width,height=struct.unpack('>II',pixels[16:24])
                    report={'advertisedControlVersion':capture.version,'boundVersion':3,
                        'screenshotType':4,'screenshotTakenAck':capture.ack,'pngDimensions':[width,height],
                        'pngSha256':hashlib.sha256(pixels).hexdigest(),
                        'physicalFilesCreated':CAPTURE_DIAGNOSTIC.get('physicalFilesCreated',0),
                        'captureDiagnostic':dict(CAPTURE_DIAGNOSTIC),
                        'createdViews':0,'shown':False,'apiVersion':API_VERSION,
                        'initialInstances':initial['result']['value']}
                    del pixels
                finally:
                    capture.close()
                    CAPTURE_DIAGNOSTIC['socketClosed']=True
                    final=await call('Runtime.callFunctionOn',{'objectId':namespace,'returnByValue':True,
                        'functionDeclaration':'function(){return this.U.s_Instances.length}'})
                    CAPTURE_DIAGNOSTIC['finalInstances']=final['result']['value']
                    CAPTURE_DIAGNOSTIC['apiStateUnchanged']=before==state()
                final=await call('Runtime.callFunctionOn',{'objectId':namespace,'returnByValue':True,
                    'functionDeclaration':'function(){return this.U.s_Instances.length}'})
                report['finalInstances']=final['result']['value']
                report['apiStateUnchanged']=before==state()
                report['captureDiagnostic']=dict(CAPTURE_DIAGNOSTIC)
                print(json.dumps(report))
                return
            if len(sys.argv)>1 and sys.argv[1] in ('discovery','capture-info','capture-errors'):
                inspected=await call('Runtime.callFunctionOn',{'objectId':namespace,'returnByValue':True,
                    'functionDeclaration':r"""function(){
                        const own=value=>value?Object.getOwnPropertyNames(value):[];
                        return {wrapperClass:String(this.U),
                            createWrapper:String(SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance.CreateBrowserView),
                            nativeBrowserKeys:own(SteamClient.BrowserView),
                            nativeAddGlass:String(SteamClient.BrowserView.AddGlass),
                            screenshotKeys:own(SteamClient.Screenshots),
                            browserKeys:own(SteamClient.Browser),windowKeys:own(SteamClient.Window),
                            captureNamespaces:own(SteamClient).filter(k=>/capture|screen|browser|window/i.test(k)),
                            initialInstances:this.U.s_Instances.length,
                            createdViews:0,shown:false};
                    }"""})
                report=inspected['result']['value']
                report['apiVersion']=API_VERSION
                report['captureTools']={name:shutil.which(name) for name in [
                    'grim','gamescope','gamescope-wl','gamescope-control','wayland-info',
                    'weston-screenshooter','wlr-randr','xwd','import','ffmpeg','spectacle','qdbus6']}
                processes=subprocess.run(['pgrep','-x','gamescope-wl'],capture_output=True,text=True,check=False)
                environment={}
                denied=[]
                for pid in processes.stdout.split():
                    try:
                        raw=open('/proc/%s/environ'%pid,'rb').read().split(b'\0')
                    except OSError as error:
                        denied.append({'errno':error.errno})
                        continue
                    environment.update(dict(entry.decode().split('=',1) for entry in raw if entry.startswith(
                        (b'DISPLAY=',b'WAYLAND_DISPLAY=',b'XDG_SESSION_TYPE=',b'XDG_RUNTIME_DIR='))))
                report['compositorEnvironment']=environment
                report['compositorEnvironmentDenied']=denied
                if sys.argv[1]=='capture-errors':
                    statuses=[]
                    for pid in processes.stdout.split():
                        rows=open('/proc/%s/status'%pid).read().splitlines()
                        statuses.append(dict(row.split(':',1) for row in rows
                            if row.startswith(('Name:','Uid:','Gid:'))))
                    report['compositorStatus']=statuses
                    report['probeUid']=os.getuid()
                    journal=subprocess.run(['journalctl','--no-pager','-o','cat','--since=-10min',
                        '_COMM=gamescope-wl'],capture_output=True,text=True,timeout=5,check=False)
                    report['screenshotJournal']=[line for line in journal.stdout.splitlines()
                        if re.search(r'screenshot|Failed to fopen|/proc/[0-9]+/fd/',line,re.I)][-25:]
                    report['journalReturnCode']=journal.returncode
                    report['displayPower']={}
                    for path in glob.glob('/sys/class/drm/card*-*/dpms'):
                        try: report['displayPower'][path.split('/')[-2]]=open(path).read().strip()
                        except OSError: pass
                if sys.argv[1]=='capture-info':
                    runtime='/run/user/%d'%os.getuid()
                    sockets=[]
                    for name in os.listdir(runtime):
                        if name.startswith(('gamescope','wayland-')):
                            path=os.path.join(runtime,name)
                            if stat.S_ISSOCK(os.stat(path).st_mode): sockets.append(name)
                    report['waylandSockets']=sockets
                    interfaces=[]
                    for name in sockets[:4]:
                        try:
                            tested=subprocess.run(['wayland-info'],capture_output=True,text=True,
                                timeout=4,check=False,env={**os.environ,'XDG_RUNTIME_DIR':runtime,'WAYLAND_DISPLAY':name})
                            names=re.findall(r"interface: '([^']+)'",tested.stdout)
                            interfaces.append({'socket':name,'returncode':tested.returncode,'interfaces':names,
                                'stderr':tested.stderr[-200:]})
                        except subprocess.TimeoutExpired:
                            interfaces.append({'socket':name,'timeout':True})
                    report['waylandInterfaces']=interfaces
                    binary=open(shutil.which('gamescope'),'rb').read()
                    texts=re.findall(rb'[\x20-\x7e]{8,}',binary)
                    report['gamescopeCaptureStrings']=[s.decode()[:250] for s in texts
                        if re.search(rb'screenshot|screencopy|screen.?capture|gamescope_control',s,re.I)][:70]
                    ffmpeg=subprocess.run(['ffmpeg','-hide_banner','-devices'],capture_output=True,text=True,
                        timeout=4,check=False)
                    report['ffmpegCaptureDevices']=[line for line in (ffmpeg.stdout+ffmpeg.stderr).splitlines()
                        if re.search(r'x11|kms|wayland|pipewire',line,re.I)]
                report['apiStateUnchanged']=before==state()
                print(json.dumps(report))
                return
            nonce=uuid.uuid4().hex
            probe=r"""function(nonce){
                const klass=this.U, initial=klass.s_Instances.length;
                const key='__mdaCapabilityProbe_'+nonce;
                const name='mda-capabilities-'+nonce;
                const owner={name,view:null,timer:null};
                const cleanup=()=>{
                    if(window[key]!==owner)return;
                    try{owner.view?.Destroy();}
                    finally{window.clearTimeout(owner.timer);delete window[key];}
                };
                window[key]=owner;
                // Register cleanup BEFORE Create. It also survives CDP disconnect.
                owner.timer=window.setTimeout(cleanup,8000);
                let report;
                try{
                    owner.view=SteamUIStore.m_WindowStore.GamepadUIMainWindowInstance.CreateBrowserView(name);
                    const native=owner.view.GetBrowser();
                    const own=Object.getOwnPropertyNames(native);
                    const proto=Object.getOwnPropertyNames(Object.getPrototypeOf(native));
                    const names=[...new Set([...own,...proto])];
                    report={nativeOwnKeys:own,nativePrototypeKeys:proto,
                        relevantMethods:Object.fromEntries(names.filter(k=>
                            /opacity|alpha|transparen|background|glass|input|focus|hit.?test|layer|style|composition/i.test(k))
                            .map(k=>[k,typeof native[k]])),
                        setOpacityType:typeof native.SetOpacity,setAlphaType:typeof native.SetAlpha,
                        setBoundsType:typeof native.SetBounds,setVisibleType:typeof native.SetVisible,
                        destroyVerified:true,initialInstances:initial,
                        loadedURL:false,shown:false};
                }finally{cleanup();}
                return {...report,finalInstances:klass.s_Instances.length,ownerRemoved:!(key in window)};
            }"""
            result=await call('Runtime.callFunctionOn',{'objectId':namespace,
                'functionDeclaration':probe,'arguments':[{'value':nonce}],
                'returnByValue':True})
            report=result['result']['value']
    report['apiStateUnchanged']=before==state()
    report['apiVersion']=API_VERSION
    print(json.dumps(report))

try:
    asyncio.run(main())
except Exception as error:
    safe={'api_closed','api_refused','cdp_refused','cef_exception','browser_class_not_found','destroy_contract_unverified',
        'gamescope_control_unavailable','gamescope_control_version_below3','wayland_closed',
        'wayland_invalid_frame','wayland_protocol_refused','screenshot_ack_without_png',
        'invalid_capture_path_mode','capture_temp_collision','capture_watchdog_not_ready','capture_temp_cleanup_refused'}
    print(json.dumps({'probeErrorType':type(error).__name__,
        'reason':str(error) if str(error) in safe else 'probe_failed',
        'captureDiagnostic':CAPTURE_DIAGNOSTIC}))
    sys.exit(1)
'''


def test_hidden_native_browser_view_capabilities():
    if os.environ.get("MDA_DECK_NATIVE_CAPABILITY_CHECK") != "1":
        pytest.skip("explicit real Deck capability diagnostic only")
    ssh = shutil.which("ssh")
    assert ssh is not None
    version = os.environ.get("MDA_DECK_NATIVE_API_VERSION", "3")
    assert version in {"3", "4"}
    xid_mode = os.environ.get("MDA_DECK_NATIVE_XID_MAP") == "1"
    visible = xid_mode and os.environ.get("MDA_DECK_NATIVE_XID_VISIBLE") == "1"
    mode = "native-xid-map-visible" if visible else "native-xid-map" if xid_mode else "native"
    if xid_mode:
        assert version == "4" and os.environ.get("MDA_DECK_NATIVE_CAPABILITY_REPORT")
    result = subprocess.run(
        [ssh, "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=5",
         "-oServerAliveInterval=5", "-oServerAliveCountMax=2", "mda-steamdeck", "python3", "-", mode, version],
        input=_PROBE, capture_output=True, text=True, encoding="utf-8", timeout=35 if xid_mode else 25, check=False,
    )
    assert result.returncode == 0, f"SSH/CDP capability probe exit={result.returncode}"
    report = json.loads(result.stdout)
    report["helperSha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    destination = os.environ.get("MDA_DECK_NATIVE_CAPABILITY_REPORT")
    if destination:
        Path(destination).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print("native_capabilities=" + json.dumps(report, sort_keys=True))
    assert report["ownerRemoved"]
    assert report["initialInstances"] == report["finalInstances"]
    assert report["apiStateUnchanged"]
    if xid_mode:
        assert report["visibleRequested"] == visible and report["captures"] == report["propertyWrites"] == 0
        assert report["compositionRequestsAdded"] == report["foreignWindowCalls"] == 0
        assert not report["fullForeignTitlesExported"] and report["ownedPageSocketClosed"]
        assert report["createdViews"] == report["explicitDestroyed"]
        if report["createdViews"]:
            assert report["createdViews"] == 1 and report["watchdogRegisteredBeforeCreate"]
            assert report["destroySourceContractVerified"] and report["destroyVerified"] and report["allGeometryLinkedXidsDestroyed"]
            if visible:
                assert report["shown"] and report["watchdogRegisteredBeforeShow"]
                assert report["nativeVisibilityCalls"] == [False, True, False]
                assert report["visibleElapsedSeconds"] < report["visibleDeadlineMs"] / 1000
            else:
                assert not report["shown"] and True not in report["nativeVisibilityCalls"]
            assert report["mainFocusUnchanged"] and report["mainActiveElementUnchanged"] and report["focusedGameUnchanged"]
            assert report["compositionModeUnchanged"] and report["compositionForeignStateUnchanged"]
            assert report["compositionSnapshotBeforeSha256"] == report["compositionSnapshotAfterSha256"]
            assert report["allNonceLinkedXidsDestroyed"]
        assert report["mappingAccepted"] == (report["status"] == "verified_owned_toplevel_overlay_xid")
        assert report["status"] in {"verified_owned_toplevel_overlay_xid","refused_xid_native_contract",
            "refused_xid_inventory_unavailable","refused_xid_game_context","refused_xid_context_changed","refused_hidden_xid_not_realized",
            "refused_child_or_unmanaged_xid","refused_hidden_xid_ambiguous","refused_owned_xid_not_destroyed"}
        return
    assert report["destroyVerified"]
    assert report["setBoundsType"] == report["setVisibleType"] == "function"
    assert not report["loadedURL"] and not report["shown"]


def test_read_only_native_alpha_capture_discovery():
    if os.environ.get("MDA_DECK_ALPHA_DISCOVERY") != "1":
        pytest.skip("explicit read-only real Deck capture discovery only")
    ssh = shutil.which("ssh")
    assert ssh is not None
    version = os.environ.get("MDA_DECK_NATIVE_API_VERSION", "3")
    assert version in {"3", "4"}
    mode = os.environ.get("MDA_DECK_ALPHA_DISCOVERY_MODE", "discovery")
    assert mode in {"discovery", "capture-info", "capture-errors", "cleanup-audit", "game-preflight"}
    result = subprocess.run(
        [ssh, "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=5",
         "-oServerAliveInterval=5", "-oServerAliveCountMax=2", "mda-steamdeck", "python3", "-",
         mode, version],
        input=_PROBE, capture_output=True, text=True, encoding="utf-8", timeout=35, check=False,
    )
    assert result.returncode == 0, f"SSH/CDP capture discovery exit={result.returncode}: {result.stdout[-400:]}"
    report = json.loads(result.stdout)
    destination = os.environ.get("MDA_DECK_NATIVE_CAPABILITY_REPORT")
    if destination:
        Path(destination).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print("alpha_discovery=" + json.dumps(report, sort_keys=True))
    assert report["apiStateUnchanged"]
    assert report["createdViews"] == 0 and not report["shown"]
    if mode == "cleanup-audit":
        assert report["initialInstances"] == report["finalInstances"]
        assert report["ownedWindowKeys"] == report["ownedNativeTargets"] == 0
        assert report["signedCaptureDirectories"] == report["ownedCaptureWatchdogs"] == 0
        assert report["ownedCompositionRequests"] == 0 and report["compositionRequestCountsNonnegative"]


def test_native_compositor_capture_preflight():
    if os.environ.get("MDA_DECK_ALPHA_PREFLIGHT") != "1":
        pytest.skip("explicit real Deck compositor capture preflight only")
    ssh = shutil.which("ssh")
    assert ssh is not None
    version = os.environ.get("MDA_DECK_NATIVE_API_VERSION", "3")
    assert version in {"3", "4"}
    path_mode = os.environ.get("MDA_DECK_ALPHA_CAPTURE_PATH_MODE", "memfd")
    assert path_mode in {"memfd", "png-file"}
    result = subprocess.run(
        [ssh, "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=5",
         "-oServerAliveInterval=5", "-oServerAliveCountMax=2", "mda-steamdeck", "python3", "-",
         "capture-preflight", version, path_mode],
        input=_PROBE, capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
    )
    report = json.loads(result.stdout)
    destination = os.environ.get("MDA_DECK_NATIVE_CAPABILITY_REPORT")
    if destination:
        Path(destination).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print("compositor_preflight=" + json.dumps(report, sort_keys=True))
    assert result.returncode == 0, f"compositor preflight exit={result.returncode}: {report}"
    assert report["screenshotTakenAck"] and report["boundVersion"] == 3
    assert report["advertisedControlVersion"] >= 3 and report["screenshotType"] == 4
    assert all(dimension > 0 for dimension in report["pngDimensions"])
    assert report["initialInstances"] == report["finalInstances"]
    assert report["apiStateUnchanged"] and report["captureDiagnostic"]["captureDescriptorClosed"]
    if path_mode == "png-file":
        assert report["captureDiagnostic"]["captureTargetRemoved"]
        assert report["captureDiagnostic"]["cleanupWatchdogReaped"]
    assert report["physicalFilesCreated"] == (2 if path_mode == "png-file" else 0)
    assert report["createdViews"] == 0 and not report["shown"]


def test_owned_native_alpha_is_measured_by_the_gaming_compositor():
    if os.environ.get("MDA_DECK_ALPHA_SCENE") != "1":
        pytest.skip("explicit real Deck visible two-pattern alpha scene only")
    ssh = shutil.which("ssh")
    assert ssh is not None
    version = os.environ.get("MDA_DECK_NATIVE_API_VERSION", "3")
    assert version == "3", "installed132 uses explicit API3; refuse a different room contract"
    destination = os.environ.get("MDA_DECK_NATIVE_CAPABILITY_REPORT")
    assert destination, "choose the owned evidence report before showing the test patterns"
    target = Path(destination)
    assert target.parent.is_dir()
    result = subprocess.run(
        [ssh, "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=5",
         "-oServerAliveInterval=5", "-oServerAliveCountMax=2", "mda-steamdeck", "python3", "-",
         "alpha-scene", version, "png-file"],
        input=_PROBE, capture_output=True, text=True, encoding="utf-8", timeout=40, check=False,
    )
    report = json.loads(result.stdout)
    # Export only crops whose underlying own pattern and native controls were
    # verified on the device. The full compositor PNG never leaves its memory.
    for name, capture in report.get("captures", {}).items():
        assert name in {"underlay", "upper", "fullscreen-overlap", "restored-underlay"}
        assert capture["positiveControlsPassed"]
        png = base64.b64decode(capture.pop("pngBase64"), validate=True)
        assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) < 1_000_000
        image = target.with_name(f"{target.stem}-{name}.png")
        image.write_bytes(png)
        capture.update(cropFile=image.name, pngSha256=hashlib.sha256(png).hexdigest())
    target.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print("native_alpha_scene=" + json.dumps(report, sort_keys=True))
    assert result.returncode == 0, f"native alpha scene exit={result.returncode}: {report}"
    assert report["createdViews"] == report["explicitDestroyed"] == 2
    assert report["watchdogRegisteredBeforeCreate"] and report["ownerRemoved"]
    assert report["initialInstances"] == report["finalInstances"]
    assert report["ownedPageSocketsClosed"] and report["compositorSocketClosed"]
    assert report["apiStateUnchanged"] and report["underlayRestored"]
    assert report["visibleElapsedSeconds"] < report["visibleDeadlineMs"] / 1000
    assert report["orphanRecoveryControl"] == {
        "bothOwnersPhysicallyExited": True, "signedOrphanRemoved": True, "controlReaped": True,
    }
    assert report["captureDiagnostic"]["captureDescriptorClosed"]
    assert report["captureDiagnostic"]["captureTargetRemoved"]
    assert report["captureDiagnostic"]["cleanupWatchdogReaped"]
    assert report["captureDiagnostic"]["completedCaptureCleanups"] >= 5
    assert not report["fullFrameExported"] and not report["physicalInputInjected"]
    assert isinstance(report["nativeContentAlphaSupported"], bool)


def test_main_dom_alpha_requires_a_separate_owned_compositor_underlay():
    if os.environ.get("MDA_DECK_DOM_ALPHA_SCENE") != "1":
        pytest.skip("explicit real Deck main DOM and separate owned native underlay only")
    ssh = shutil.which("ssh")
    assert ssh is not None
    version = os.environ.get("MDA_DECK_NATIVE_API_VERSION")
    assert version == "4", "explicit installed135/API4 is required; no automatic downgrade"
    destination = os.environ.get("MDA_DECK_NATIVE_CAPABILITY_REPORT")
    assert destination, "choose the owned evidence report before showing the test patterns"
    target = Path(destination)
    assert target.parent.is_dir()
    compile(_PROBE, "<deck-browser-view-probe>", "exec")
    game_mode = os.environ.get("MDA_DECK_DOM_ALPHA_GAME_SCENE") == "1"
    context = "game-notification-lease" if game_mode else "home-no-lease"
    result = subprocess.run(
        [ssh, "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=5",
         "-oServerAliveInterval=5", "-oServerAliveCountMax=2", "mda-steamdeck", "python3", "-",
         "dom-alpha-scene", version, "png-file", context],
        input=_PROBE, capture_output=True, text=True, encoding="utf-8", timeout=40, check=False,
    )
    report = json.loads(result.stdout)
    assert not report.get("captures"), "initial feasibility exports numeric samples and hashes only"
    report["helperSha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    target.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print("main_dom_alpha_scene=" + json.dumps(report, sort_keys=True))
    assert result.returncode == 0, f"main DOM alpha scene exit={result.returncode}: {report}"
    assert report["apiVersion"] == 4 and report["pluginVersion"] == "0.10.0.25"
    assert report["sceneContext"] == context and report["compositionLeaseRequested"] == game_mode
    assert report["compositionLeaseReleased"] and report["ownCompositionRequestsAfter"] == 0
    assert report["compositionRequestCountsNonnegative"]
    if game_mode:
        assert report["watchdogRegisteredBeforeLease"]
        assert report["compositionForeignStateUnchanged"] and report["focusedGameUnchanged"]
        assert not report["compositionLeaseReleaseThrew"]
        if report["compositionLeaseAdded"]:
            assert report["compositionLeaseRemovalAttempted"] and report["compositionModeAfter"] == 0
            assert report["compositionForeignBaselineSha256"] == report["compositionForeignAfterSha256"]
        if report.get("compositionLeaseAcquisitionVerified"):
            assert report["compositionModeDuring"] == 1
            assert report["compositionForeignBaselineSha256"] == report["compositionForeignDuringSha256"]
    else:
        assert not report["compositionLeaseAdded"] and not report["compositionLeaseRemovalAttempted"]
    assert report["createdViews"] == report["explicitDestroyed"]
    assert report["watchdogRegisteredBeforeCreate"] and report["ownerRemoved"]
    assert report["initialInstances"] == report["finalInstances"]
    assert report["ownedDOMNodesAfter"] == 0
    assert report["mainFocusUnchanged"] and report["mainActiveElementUnchanged"]
    assert report["apiStateUnchanged"] and report["ownedPageSocketClosed"] and report["compositorSocketClosed"]
    assert report["visibleElapsedSeconds"] < report["visibleDeadlineMs"] / 1000
    if report["createdViews"]:
        assert report["createdViews"] == 1
        assert report["captureDiagnostic"]["captureDescriptorClosed"]
        assert report["captureDiagnostic"]["captureTargetRemoved"]
        assert report["captureDiagnostic"]["cleanupWatchdogReaped"]
        assert report["captureDiagnostic"]["completedCaptureCleanups"] >= 3
    else:
        assert "captureDescriptorClosed" not in report["captureDiagnostic"]
        assert not report.get("measurements")
    assert not report["fullFrameExported"] and not report["physicalInputInjected"]
    assert not report["foreignNodesOrStylesChanged"] and not report["mainWindowNativePropertiesChanged"]
    status = report["status"]
    if status.startswith("refused_"):
        assert status in {
            "refused_main_dom_sentinel_not_above_owned_underlay",
            "refused_separate_underlay_not_visible",
            "refused_separate_underlay_changes_not_observed",
            "refused_owned_dom_computed_visibility",
            "refused_owned_dom_outside_top_layer",
            "refused_native_top_capture_calibration",
            "refused_game_context_preflight",
            "refused_game_composition_contract",
            "refused_game_composition_lease",
        }
        assert not report["separateUnderlayVerified"] and not report["compositorAlphaAccepted"]
        assert not report["iframeTested"] and "halfReferenceErrors" not in report
    else:
        assert status in {"measured_correct_main_dom_alpha", "measured_incorrect_main_dom_alpha"}
        assert report["separateUnderlayVerified"] and report["underlayRestored"]
        assert report["compositorAlphaAccepted"] == (status == "measured_correct_main_dom_alpha")

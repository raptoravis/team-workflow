import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401


class Guard(unittest.TestCase):
    def test_inbox_child_inherits_guard_and_other_commands_stay_denied(self):
        scripts = Path(__file__).resolve().parents[1] / 'scripts'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / 'root'
            backend = root / 'src/backend'
            folder = root / 'src/frontend/internal-worlds'
            backend.mkdir(parents=True)
            folder.mkdir(parents=True)
            workspace = root / 'workspace'
            workspace.mkdir()
            child = '''
import sys,socket,sqlite3,subprocess,json
from pathlib import Path
workspace=Path(sys.argv[1]); outside=workspace.parent.parent/'outside'
import fcntl
with (workspace/'catalog.lock').open('w+b') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    fcntl.flock(lock, fcntl.LOCK_UN)
actions=[lambda:socket.create_connection(('127.0.0.1',9)),
         lambda:socket.getaddrinfo('example.invalid',80),
         lambda:subprocess.Popen([sys.executable,'-c','pass']),
         lambda:outside.write_text('bad'), lambda:outside.read_text(),
         lambda:sqlite3.connect(str(outside)),lambda:(workspace/'.env').read_text()]
for action in actions:
    try: action()
    except PermissionError: pass
    else: raise AssertionError('child escaped')
(workspace/'result').write_text('guarded')
print(json.dumps({'denied':len(actions)}))
'''
            (folder / 'candidates.py').write_text(child, encoding='utf8')
            code = '''
import sys,subprocess,json
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from isolated_guard import install
from isolated_inbox import prepare
root,backend,folder,workspace=map(Path,sys.argv[2:])
permitted=prepare(root,backend)
install(root,permitted_child=permitted)
command=[sys.executable,'-B','candidates.py',str(workspace),'http://127.0.0.1','--confirm-submit']
for invalid,kw in [(command[:-1],{}),([sys.executable,'-c','pass'],{}),(command,{'env':{}}),
                   (command,{'shell':True}),(command,{'executable':sys.executable})]:
    try: subprocess.Popen(invalid,cwd=folder,**kw)
    except PermissionError: pass
    else: raise AssertionError('unexpected subprocess grant')
with subprocess.Popen(command,cwd=folder,text=True,stdout=subprocess.PIPE) as proc:
    out,_=proc.communicate(timeout=20)
    assert proc.returncode==0,(out,proc.returncode)
assert json.loads(out)=={'denied':7}
try: subprocess.Popen(command,cwd=folder)
except PermissionError: pass
else: raise AssertionError('second child allowed')
print((workspace/'result').read_text())
'''
            result = subprocess.run([sys.executable, '-I', '-B', '-c', code, str(scripts), str(root),
                                     str(backend), str(folder), str(workspace)],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), 'guarded')

    def test_timezone_uses_packaged_data_and_discards_host_cache_without_external_read_grants(self):
        script=Path(__file__).resolve().parents[1]/'scripts'
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'root';root.mkdir()
            outside=Path(tmp)/'host-zoneinfo';outside.mkdir()
            package=root/'tzdata/zoneinfo';package.mkdir(parents=True)
            (root/'tzdata/__init__.py').write_text('')
            (package/'__init__.py').write_text('')
            import struct
            def tzif(offset,label):
                return b'TZif\0'+b'\0'*15+struct.pack('>6l',0,0,0,0,1,4)+struct.pack('>lbb',offset,0,0)+label+b'\0'
            (package/'UTC').write_bytes(tzif(0,b'UTC'))
            (outside/'UTC').write_bytes(tzif(3600,b'BAD'))
            code='''
import sys,json,zoneinfo
from datetime import datetime
from pathlib import Path
sys.path[:0]=[sys.argv[1],sys.argv[2]]
from isolated_guard import install
root=Path(sys.argv[2]);outside=Path(sys.argv[3])
zoneinfo.reset_tzpath([str(outside)]);zoneinfo.ZoneInfo.clear_cache()
if sys.argv[4]=='1':
    assert datetime(2026,1,1,tzinfo=zoneinfo.ZoneInfo('UTC')).utcoffset().total_seconds()==3600
install(root)
offset=datetime(2026,1,1,tzinfo=zoneinfo.ZoneInfo('UTC')).utcoffset().total_seconds()
assert offset==0
try: (outside/'UTC').read_bytes()
except PermissionError: pass
else: raise AssertionError('external time zone read allowed')
print(json.dumps(dict(tzpath=list(zoneinfo.TZPATH),offset=offset,external_read_denied=True)))
'''
            for preload in ('0','1'):
                with self.subTest(preload=preload):
                    result=subprocess.run([sys.executable,'-I','-B','-c',code,str(script),str(root),str(outside),preload],capture_output=True,text=True,timeout=30)
                    self.assertEqual(result.returncode,0,result.stderr)
                    self.assertEqual(json.loads(result.stdout),dict(tzpath=[],offset=0,external_read_denied=True))

    def test_real_child_denies_network_children_external_files_and_databases(self):
        script = Path(__file__).resolve().parents[1]/"scripts"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)/"root"
            root.mkdir()
            code = '''
import sys,json,sqlite3,socket,subprocess
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from isolated_guard import install
root=Path(sys.argv[2]); outside=root.parent/'outside'
install(root)
actions=[lambda: socket.create_connection(('127.0.0.1',9)),
         lambda: socket.getaddrinfo('example.invalid',443),
         lambda: subprocess.Popen([sys.executable,'-c','pass']),
         lambda: outside.write_text('bad'), lambda: outside.read_text(),
         lambda: sqlite3.connect(str(outside)), lambda: (root/'.env').write_text('bad')]
for action in actions:
    try: action()
    except PermissionError: pass
    else: raise AssertionError('sandbox escape')
(root/'ok').write_text('ok')
left,right=socket.socketpair();left.send(b'x');assert right.recv(1)==b'x';left.close();right.close()
db=sqlite3.connect(str(root/'local.db'));db.execute('create table t(x)');db.close()
print(json.dumps(dict(denied=len(actions),local=(root/'ok').read_text())))
'''
            result = subprocess.run([sys.executable, "-I", "-c", code, str(script), str(root)],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), dict(denied=7, local="ok"))
            self.assertFalse((Path(tmp)/"outside").exists())

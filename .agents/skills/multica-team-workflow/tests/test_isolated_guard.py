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

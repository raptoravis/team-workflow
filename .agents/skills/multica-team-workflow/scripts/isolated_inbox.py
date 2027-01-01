"""One sandboxed Python child for the H5 file-inbox fixture, never a shell."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys


def prepare(root, backend):
    root, backend = Path(root).resolve(), Path(backend).resolve()
    import qa_project
    folder = backend.parent / qa_project.layout(backend.parent)['frontend'] / 'internal-worlds'
    script = folder / 'candidates.py'
    if not script.is_file() or script.resolve() != script or not script.is_relative_to(root):
        raise ValueError('missing sandbox inbox script')
    digest = hashlib.sha256(script.read_bytes()).digest()
    entry = Path(__file__).resolve().with_name('isolated_guard.py')
    original = subprocess.Popen
    state = {'active': None, 'calls': 0}

    class InboxProcess(original):
        def __init__(self, args, *positional, **kw):
            # Match the upstream fixture exactly. Do not accept a replacement
            # interpreter, environment, executable, shell, or arbitrary cwd.
            if (positional or not isinstance(args, (list, tuple)) or len(args) != 6
                    or args[:3] != [sys.executable, '-B', 'candidates.py']
                    or args[4:] != ['http://127.0.0.1', '--confirm-submit']
                    or Path(kw.get('cwd', '')).resolve() != folder
                    or any(key in kw for key in ('env', 'executable', 'shell', 'preexec_fn'))
                    or state['calls'] != 0
                    or hashlib.sha256(script.read_bytes()).digest() != digest):
                raise PermissionError('isolated QA child process denied')
            workspace = Path(args[3]).resolve(strict=True)
            if not workspace.is_relative_to(root):
                raise PermissionError('inbox workspace outside sandbox')
            command = [sys.executable, '-I', '-B', str(entry), str(root),
                       '--inbox-script', str(script), str(workspace), *args[4:]]
            state['calls'] += 1
            state['active'] = tuple(command)
            try:
                super().__init__(command, **kw)
            finally:
                state['active'] = None

    subprocess.Popen = InboxProcess

    def permitted(event, args):
        expected = (subprocess.list2cmdline(state['active']) if os.name == 'nt' and state['active']
                    else state['active'])
        return (event == 'subprocess.Popen' and state['active'] is not None
                and args[0] in ((None, sys.executable) if os.name == 'nt' else (sys.executable,))
                and (args[1] if isinstance(args[1], str) else tuple(args[1])) == expected
                and Path(args[2]).resolve() == folder)

    return permitted

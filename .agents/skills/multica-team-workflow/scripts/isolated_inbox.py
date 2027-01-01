"""One sandboxed Python child for the H5 file-inbox fixture, never a shell."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import threading
import types


def install_windows_test_lock_shim(root, monkeypatch=None):
    """Model local file locks for one disposable inbox child on Windows.

    This does not verify native POSIX locking; Linux and WSL use real fcntl.
    """
    if os.name != 'nt':
        return False
    root = Path(root).resolve(strict=True)
    guard = threading.Lock()
    table = {}
    held = {}
    mod = types.ModuleType('fcntl')
    mod.LOCK_SH = 1
    mod.LOCK_EX = 2
    mod.LOCK_NB = 4
    mod.LOCK_UN = 8

    def key(handle):
        path = Path(str(getattr(handle, 'name', handle))).resolve(strict=True)
        if not path.is_relative_to(root):
            raise PermissionError('inbox lock outside sandbox')
        return os.path.normcase(str(path))

    def flock(handle, flags):
        hid = id(handle)
        name = key(handle)
        nonblocking = bool(flags & mod.LOCK_NB)
        mode = flags & ~mod.LOCK_NB
        if mode not in (mod.LOCK_SH, mod.LOCK_EX, mod.LOCK_UN):
            raise ValueError('unsupported inbox lock mode')
        with guard:
            entry = table.get(name)
            if entry is None:
                entry = (threading.Condition(), [0], set())
                table[name] = entry
        condition, writer, readers = entry
        with condition:
            previous = held.pop(hid, None)
            if previous is not None:
                if previous[1] == mod.LOCK_EX:
                    writer[0] = 0
                else:
                    readers.discard(hid)
                condition.notify_all()
            if mode == mod.LOCK_UN:
                return
            if mode == mod.LOCK_EX:
                while writer[0] not in (0, hid) or (readers - {hid}):
                    if nonblocking:
                        raise BlockingIOError('Resource temporarily unavailable')
                    condition.wait()
                writer[0] = hid
                held[hid] = (name, mode)
            else:
                while writer[0] not in (0, hid):
                    if nonblocking:
                        raise BlockingIOError('Resource temporarily unavailable')
                    condition.wait()
                readers.add(hid)
                held[hid] = (name, mode)
        original_close = getattr(handle, 'close', None)
        if callable(original_close) and not getattr(handle, '_mtw_flock_wrapped', False):
            def close_and_unlock():
                try:
                    with condition:
                        current = held.pop(hid, None)
                        if current is not None:
                            if current[1] == mod.LOCK_EX:
                                writer[0] = 0
                            else:
                                readers.discard(hid)
                            condition.notify_all()
                finally:
                    original_close()
            try:
                handle._mtw_flock_wrapped = True
                handle.close = close_and_unlock
            except (AttributeError, TypeError):
                pass

    mod.flock = flock
    if monkeypatch is None:
        sys.modules['fcntl'] = mod
    else:
        monkeypatch.setitem(sys.modules, 'fcntl', mod)
    return True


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

"""Backend-only pytest sandbox: no sockets, children, external writes or databases."""
import os
from pathlib import Path
import socket
import sys
import threading
import zoneinfo


def install(root, *, loopback=False, permitted_child=None):
    root = Path(root).resolve(strict=True)
    # Use dependency-managed tzdata in this isolated process on every platform.
    zoneinfo.reset_tzpath(())
    zoneinfo.ZoneInfo.clear_cache()
    readers = (root, Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(), Path(__file__).resolve().parent)
    local = threading.local()
    pair = socket.socketpair

    def private_pair(*args, **kwargs):
        # asyncio on Windows uses a loopback socketpair for its own wakeup pipe.
        # Only the original zero-address-argument constructor receives this grant.
        local.pair = True
        try:
            return pair(*args, **kwargs)
        finally:
            local.pair = False

    socket.socketpair = private_pair

    def within(path, parents):
        return any(path == parent or parent in path.parents for parent in parents)

    def audit(event, args):
        if event.startswith("socket.") and event not in {
                "socket.__new__", "socket.gethostname", "socket.getservbyname", "socket.getservbyport"}:
            if loopback and event in {"socket.bind", "socket.connect", "socket.getaddrinfo"}:
                address = args[0] if event == "socket.getaddrinfo" else args[1]
                host = address[0] if isinstance(address, tuple) else address
                if host in {"127.0.0.1", "::1", "localhost"}:
                    return
            if (getattr(local, "pair", False) and event in {"socket.bind", "socket.connect", "socket.getaddrinfo"}
                    and isinstance(args[1] if event != "socket.getaddrinfo" else args[0], (tuple, str))):
                address = args[1] if event != "socket.getaddrinfo" else args[0]
                if (address[0] if isinstance(address, tuple) else address) in {"127.0.0.1", "::1"}:
                    return
            raise PermissionError("isolated QA network access denied: " + event)
        if event in {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn"}:
            if permitted_child is not None and permitted_child(event, args):
                return
            raise PermissionError("isolated QA child process denied")
        if event == "sqlite3.connect":
            value = os.fspath(args[0])
            if value != ":memory:":
                if value.startswith("file:") or not within(Path(value).resolve(), (root,)):
                    raise PermissionError("isolated QA database outside sandbox")
        if event == "open" and not isinstance(args[0], int):
            path = Path(os.fsdecode(args[0])).resolve()
            if path == Path(os.devnull).resolve():
                return
            if path.name.startswith(".env") or path.suffix.lower() in {".pem", ".key"}:
                raise PermissionError("isolated QA credential file denied")
            mode, flags = args[1], args[2]
            writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
                isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            if not within(path, (root,) if writing else readers):
                value = path.as_posix()
                source = ("system_timezone" if "/zoneinfo/" in value and value.startswith(("/usr/", "/var/", "/private/var/"))
                          else "macos_metadata" if value == "/System/Library/CoreServices/SystemVersion.plist"
                          else "python_resource" if "site-packages" in path.parts or path.suffix in {".py", ".pyc"}
                          else "external")
                raise PermissionError("isolated QA file access outside sandbox; guard_source=" + source)
        if event in {"os.remove", "os.rmdir", "os.mkdir", "os.chmod", "os.utime", "os.truncate"}:
            if not isinstance(args[0], int) and not within(Path(os.fsdecode(args[0])).resolve(), (root,)):
                raise PermissionError("isolated QA mutation outside sandbox")
        if event in {"os.rename", "os.link", "os.symlink"}:
            if not all(within(Path(os.fsdecode(p)).resolve(), (root,)) for p in args[:2]):
                raise PermissionError("isolated QA relocation outside sandbox")

    sys.addaudithook(audit)


def main():
    root = Path(sys.argv[1]).resolve(strict=True)
    backend = Path.cwd().resolve()
    if root not in backend.parents:
        raise ValueError("backend must be inside isolated root")
    sys.path.insert(0, str(backend))
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.dont_write_bytecode = True
    arguments = sys.argv[2:]
    if arguments[:1] == ['--inbox-script']:
        # The child gets the same file/database/network guard and no child grant.
        import runpy
        from isolated_inbox import install_windows_test_lock_shim
        script = Path(arguments[1]).resolve(strict=True)
        if (script != backend / 'candidates.py' or not script.is_relative_to(root)
                or len(arguments) != 5 or arguments[3:] != ['http://127.0.0.1', '--confirm-submit']
                or not Path(arguments[2]).resolve(strict=True).is_relative_to(root)):
            raise ValueError('invalid sandbox inbox invocation')
        sys.path.insert(0, str(backend))
        install_windows_test_lock_shim(root)
        install(root)
        sys.argv = [str(script), *arguments[2:]]
        runpy.run_path(str(script), run_name='__main__')
        return 0
    permitted_child = None
    if arguments[:1] == ['--h5-inbox-child']:
        from isolated_inbox import prepare
        permitted_child = prepare(root, backend)
        arguments = arguments[1:]
    install(root, permitted_child=permitted_child)
    import pytest
    return pytest.main(arguments)


if __name__ == "__main__":
    raise SystemExit(main())

"""Archive known transcript files with byte verification, or restore them for a local audit replay."""
from pathlib import Path
import sys
import zipfile

import run


def main():
    target = run.RES / 'transcripts.zip'
    if len(sys.argv) > 1 and sys.argv[1] == 'restore':
        manifest = run.read(run.RES / 'archive.json')
        assert run.digest(target.read_bytes()) == manifest['sha256']
        with zipfile.ZipFile(target) as archive:
            for name, expected in manifest['files'].items():
                path = (run.RES / name).resolve()
                assert path.is_relative_to(run.RES.resolve())
                data = archive.read(name)
                assert run.digest(data) == expected
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        print('Restored verified transcripts for replay')
        return
    jobs = run.read(run.RES / 'key.json')['jobs']
    judges = run.read(run.RES / 'blind_map.json')
    files = [run.RES / 'runs' / (opaque + suffix) for opaque in jobs for suffix in ['.jsonl', '.stderr']]
    files += [run.RES / 'judge' / (opaque + '.jsonl') for opaque in judges]
    files += [run.RES / (name + '-calibration.log') for name in ['base', 'reference']]
    assert all(p.is_file() for p in files)
    expected = {p.relative_to(run.RES).as_posix(): run.digest(p.read_bytes()) for p in files}
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(run.RES).as_posix())
    with zipfile.ZipFile(target) as archive:
        assert archive.testzip() is None
        assert all(run.digest(archive.read(name)) == value for name, value in expected.items())
    run.save(run.RES / 'archive.json', dict(sha256=run.digest(target.read_bytes()), files=expected))
    print('Archived and byte-verified', len(files), 'files;', target.stat().st_size, 'bytes')


if __name__ == '__main__':
    main()

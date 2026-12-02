"""Import and export CAD files from and to any folder.

Native Lab is sandboxed away from the user's home folder, and stays that way:
the server (outside the sandbox) stages a copy inside the lab folder.
"""
from pathlib import Path
import shutil
import subprocess
import time
import uuid

import native_extras
from native_client import LAB_ROOT

core = None  # the native_mcp module, set by register()

EXCHANGE = LAB_ROOT / 'exchange'
# Extension -> whether the file has no units of its own and is read as millimetres.
IMPORT_FORMATS = {'.step': False, '.stp': False, '.iges': False, '.igs': False,
                  '.x_t': False, '.x_b': False, '.dxf': True, '.dwg': False,
                  '.stl': True}
# OBJ and 3MF are not listed: the app dropped them without a message on this path.
MAX_BYTES = 200 * 1024 * 1024


def stage(path):
    """Validate a source file and copy it where Native Lab can read it."""
    source = Path(path).expanduser()
    if not source.is_absolute():
        raise ValueError('Give an absolute path (~ is allowed)')
    source = source.resolve()
    if source.suffix.lower() not in IMPORT_FORMATS:
        raise ValueError(f'Unsupported file type {source.suffix}; supported: {sorted(IMPORT_FORMATS)}')
    if not source.is_file():
        raise ValueError(f'No such file: {source}')
    if not 0 < source.stat().st_size <= MAX_BYTES:
        raise ValueError('The file is empty or larger than 200 MB')
    folder = EXCHANGE / uuid.uuid4().hex
    folder.mkdir(parents=True, mode=0o700)
    target = folder / source.name
    shutil.copyfile(source, target)
    return target, IMPORT_FORMATS[source.suffix.lower()]


def native_import_file(path: str) -> dict:
    """Import a CAD or mesh file from any folder into the open project: STEP, IGES, Parasolid, STL, DXF, DWG (untested). DXF and STL numbers are read as millimetres."""
    staged, unit_mm = stage(path)
    try:
        with core.connection(True):
            core.call('module_command', command_id=43)
            before = core.call('module_inspect')
            count = len(core.call('module_items')['items'])
            core.call('module_import_file', path=str(staged), unit_mm=unit_mm)
            deadline = time.monotonic() + 120
            while True:
                state = core.call('module_inspect')
                items = core.call('module_items')['items']
                done = len(state['history']) > len(before['history']) or len(items) > count
                if done and state.get('import_status', {}).get('callback_count', 0) >= 1:
                    break
                if time.monotonic() > deadline:
                    raise TimeoutError('Nothing arrived in the project; check Native Lab for an import message')
                time.sleep(.25)
        return {'completed': True, 'file': staged.name, 'new_items': len(items) - count,
                'new_steps': [s['name'] for s in state['history'][len(before['history']):]]}
    finally:
        shutil.rmtree(staged.parent, ignore_errors=True)


# Name -> (Shapr3D's format number, accepted file extensions).
EXPORT_FORMATS = {
    'shapr': (0, ('.shapr',)), 'step': (1, ('.step', '.stp')), 'parasolid': (2, ('.x_t', '.x_b')),
    'iges': (3, ('.iges', '.igs')), 'stl': (4, ('.stl',)), '3mf': (5, ('.3mf',)), 'obj': (6, ('.obj',)),
    'dwg_sketch': (7, ('.dwg',)), 'dxf_sketch': (9, ('.dxf',)), 'svg': (11, ('.zip',)),
    'usdz': (14, ('.usdz',)), 'glb': (15, ('.glb',)), 'jt': (16, ('.jt',)),
}
# PDF, image and the two drawing formats are not offered: they ended in an
# app error here, and need drawings this server cannot create.


def destination(path, extensions, overwrite):
    """Validate where to save: an existing folder, a matching extension, no silent overwrite."""
    target = Path(path).expanduser()
    if not target.is_absolute():
        raise ValueError('Give an absolute path (~ is allowed)')
    if target.suffix.lower() not in extensions:
        raise ValueError(f'The file name must end in {" or ".join(extensions)}')
    if not target.parent.is_dir():
        raise ValueError(f'Folder does not exist: {target.parent}')
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError('The destination is not a regular file')
    if target.exists() and not overwrite:
        raise ValueError(f'{target.name} already exists; pass overwrite=true to replace it')
    return target


def _export_folder():
    """Where the app writes exports before offering to save them."""
    temporary = subprocess.run(['getconf', 'DARWIN_USER_TEMP_DIR'], capture_output=True, text=True, check=True).stdout.strip()
    return Path(temporary) / 'export'


def _snapshot(folder):
    return {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in folder.rglob('*') if p.is_file()} if folder.is_dir() else {}


def native_export(format: str, path: str, overwrite: bool = False) -> dict:
    """Export the open project to any folder with Shapr3D's own exporter. format: step, parasolid, iges, stl, 3mf, obj, glb, usdz, shapr, dxf_sketch, dwg_sketch, svg (saved as a .zip of SVG files), jt (needs a Studio plan). The app's current export settings and plan limits apply."""
    if format not in EXPORT_FORMATS:
        raise ValueError(f'format must be one of {sorted(EXPORT_FORMATS)}')
    number, extensions = EXPORT_FORMATS[format]
    target = destination(path, extensions, overwrite)
    with core.connection(True):
        core.call('module_command', command_id=43)
        folder = _export_folder()
        before = _snapshot(folder)
        core.call('module_export', format=number)
        deadline = time.monotonic() + 120
        try:
            while True:
                status = core.call('module_export_status', timeout=60)
                if status['intercepted']:
                    break
                if any('Paywall' in name for name in status['presented']):
                    raise RuntimeError(f'Your Shapr3D plan does not include {format} export (the app showed its subscription screen, which was closed)')
                if status.get('messages'):
                    raise RuntimeError(f'Shapr3D reported: {status["messages"][0]}')
                if status['presented'] and time.monotonic() > deadline - 105:
                    raise RuntimeError(f'Shapr3D is showing {status["presented"]} and waits for a choice; finish or cancel it in Native Lab')
                if time.monotonic() > deadline:
                    raise TimeoutError('Shapr3D did not reach its save step; check Native Lab for a message or panel')
                time.sleep(.25)
            new = [p for p, stamp in _snapshot(folder).items() if before.get(p) != stamp]
            produced = [p for p in new if p.suffix.lower() in extensions]
            if len(produced) != 1:
                raise RuntimeError(f'Expected one new {extensions[0]} file from Shapr3D, found {[p.name for p in new]}; nothing was copied')
            shutil.copyfile(produced[0], target)
        finally:
            core.call('module_export_status', finish=True, timeout=60)
    return {'completed': True, 'format': format, 'path': str(target), 'bytes': target.stat().st_size}


def register(module):
    global core
    core = module
    wrapped = native_extras.restorable(native_import_file)
    core.server.tool()(wrapped)
    core.native_import_file = wrapped
    core.server.tool()(native_export)
    core.native_export = native_export

"""Approval, restore points, viewport pictures, scene summary, topology and scripts."""
from pathlib import Path
import datetime
import functools
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import tempfile
import time
import uuid

from mcp.server.fastmcp import Image

import native_responses
import native_script
import native_topology
from native_client import LAB_ROOT

core = None  # the native_mcp module, set by register()

APPROVALS = LAB_ROOT / 'approved-projects.plist'
CHECKPOINTS = LAB_ROOT / 'checkpoints.json'
REFERENCES = LAB_ROOT / 'references.json'
AUTO_LIMIT = 20


def _write(path, data):
    temporary = path.with_name(path.name + f'.{uuid.uuid4().hex}.tmp')
    temporary.write_bytes(data)
    os.replace(temporary, path)


def _load_json(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def _approvals():
    try:
        return plistlib.loads(APPROVALS.read_bytes())
    except FileNotFoundError:
        return {}


# ---------------------------------------------------------------- approval

def _active():
    with core.connection() as _:
        return core.call('module_active_project')


def native_active_project() -> dict:
    """Which project is open in Native Lab, and whether the user has approved editing it."""
    info = _active()
    info['approved'] = info.get('project_id') in _approvals()
    return info


def _ask_user(title):
    script = '''on run argv
set answer to display dialog "Allow the AI to read and change this Shapr3D project?" & return & return & (item 1 of argv) & return & return & "It stays allowed until you revoke it. Experimental commands can damage a project, so prefer a copy of important work." with title "Shapr3D Native MCP" buttons {"Don't Allow", "Allow"} default button "Don't Allow" with icon caution giving up after 180
if gave up of answer then return "timeout"
return button returned of answer
end run'''
    done = subprocess.run(['osascript', '-e', script, title], capture_output=True, text=True, timeout=200)
    return done.stdout.strip()


def native_approve_project() -> dict:
    """Ask the user, in a macOS dialog, to allow editing the project that is open now. Only the user can answer; waits up to 3 minutes."""
    info = native_active_project()
    if not info.get('open'):
        raise RuntimeError('Open one project in Modeling in Shapr3D Native Lab first')
    if info['approved']:
        return {'approved': True, 'already': True, **info}
    title = info.get('title') or f"Untitled project {info['project_id'][:8]}"
    answer = _ask_user(title)
    if answer != 'Allow':
        return {'approved': False, 'reason': 'No answer' if answer == 'timeout' else 'The user did not allow it'}
    if _active().get('project_id') != info['project_id']:
        raise RuntimeError('A different project is open now; ask again')
    approved = _approvals()
    approved[info['project_id']] = {'title': title, 'approved_at': datetime.datetime.now().isoformat(timespec='seconds')}
    _write(APPROVALS, plistlib.dumps(approved))
    return {'approved': True, 'project_id': info['project_id'], 'title': title}


def native_revoke_project(project_id: str | None = None) -> dict:
    """Withdraw edit permission from a project (default: the open one)."""
    project_id = project_id or _active().get('project_id')
    approved = _approvals()
    removed = approved.pop(project_id, None)
    _write(APPROVALS, plistlib.dumps(approved))
    try:
        with core.connection(True):  # makes the app drop its edit flag right away
            pass
    except RuntimeError:
        pass
    return {'revoked': removed is not None, 'project_id': project_id}


# ---------------------------------------------------------------- state

def _snapshot():
    """History, items and variables under one lock."""
    with core.connection(True):
        # With a selection, the history list only shows steps related to it.
        if core.call('geometry').get('has_selection'):
            core.call('module_command', command_id=43)
        state = core.call('module_inspect')
        items = core.call('module_items')['items']
        variables = core.call('module_variables')['variables']
        project = core.call('module_active_project')
    return project, state, items, variables


def signature(state, items, variables):
    """What must be equal for a project to count as restored. Ignores volatile IDs."""
    def number(v):
        return round(v, 8) if isinstance(v, (int, float)) else v
    history = [[s['name'],
                [[p['label'], p.get('expression'), number(p.get('evaluated_value'))] for p in s.get('numeric_parameters', [])],
                [[p['label'], p.get('choice')] for p in s.get('parameters', []) if p.get('type') == 2]]
               for s in state['history']]
    things = sorted([i['class'], str(i['name']),
                     [number(v) for side in ('minimum', 'maximum') for v in i.get('bounding_box_m', {}).get(side, [])]]
                    for i in items)
    named = sorted([v['name'], str(v['expression'])] for v in variables)
    return digest([history, things, named])


def digest(value):
    """Restore points are only ever compared, so a hash of the state is enough."""
    if isinstance(value, str):
        return value
    text = json.dumps(json.loads(json.dumps(value)), separators=(',', ':'))
    return hashlib.sha256(text.encode()).hexdigest()


def _mm(box):
    if not box:
        return None
    low = [round(v * 1000, 4) for v in box['minimum']]
    high = [round(v * 1000, 4) for v in box['maximum']]
    return {'min': low, 'max': high, 'size': [round(b - a, 4) for a, b in zip(low, high)]}


_exact_boxes = {}


def _union(boxes):
    boxes = [b for b in boxes if b]
    if not boxes:
        return None
    low = [min(b['min'][i] for b in boxes) for i in range(3)]
    high = [max(b['max'][i] for b in boxes) for i in range(3)]
    return {'min': low, 'max': high, 'size': [round(b - a, 4) for a, b in zip(low, high)]}


def _exact_box(row):
    """Measured size of one body. Inside a mutating connection with nothing selected."""
    native = _mm(row.get('bounding_box_m'))
    if not native or len(row['body_ids']) != 1:
        return native
    key = (row['body_ids'][0], tuple(native['min'] + native['max']))
    if key not in _exact_boxes:
        grids, radius = native_topology.ray_grids(native['min'], native['max'], max_cells=24)
        raw = core.call('module_topology', grids=grids, radius_mm=radius, body_id=row['body_ids'][0], timeout=90)
        found = native_topology.face_box(raw['parts'])
        if not found:
            return {**native, 'approximate': True}
        low, high = found
        _exact_boxes[key] = {'min': low, 'max': high, 'size': [round(b - a, 4) for a, b in zip(low, high)]}
    return _exact_boxes[key]


def native_scene() -> dict:
    """One compact summary of the open project: bodies, sketches, history, variables, saved references. Lengths in mm; history values are SI (meters, radians)."""
    project, state, items, variables = _snapshot()
    with core.connection(True):
        sizes = {i['item_ref']: _exact_box(i) for i in items if i['class'] == 'MTBodyItem'}
    bodies = [{'name': i['name'], 'body_ids': i['body_ids'], 'hidden': i['hidden'], 'faults': i['has_faults'],
               'selected': i['selection_type'] == 2, 'box_mm': sizes[i['item_ref']]}
              for i in items if i['class'] == 'MTBodyItem']
    planes = [{'name': i['name'], 'origin_mm': [round(v * 1000, 4) for v in i['plane_origin_m']],
               'normal': i['plane_normal'], 'sketches': i['sketch_count']}
              for i in items if i['class'] == 'MTSketchPlaneItem']
    history = []
    for step in state['history']:
        row = {'step': step['name']}
        values = {p['label']: (p['expression'] if p.get('expression') else p.get('evaluated_value'))
                  for p in step.get('numeric_parameters', [])}
        if values:
            row['values'] = values
        history.append(row)
    return {
        'project': {'id': project.get('project_id'), 'title': project.get('title')},
        'box_mm': _union([b['box_mm'] for b in bodies]),
        'bodies': bodies, 'sketch_planes': planes,
        'other_items': [{'name': i['name'], 'type': i['class']} for i in items
                        if i['class'] not in ('MTBodyItem', 'MTSketchPlaneItem')],
        'history': history,
        'variables': [{'name': v['name'], 'expression': v['expression'], 'value_si': v['value']} for v in variables],
        'references': _load_json(REFERENCES).get(project.get('project_id'), {}),
    }


# ---------------------------------------------------------------- restore points

def _store_checkpoint(name, automatic):
    project, state, items, variables = _snapshot()
    native_responses.note_before(state, items)
    data = _load_json(CHECKPOINTS)
    for stored in data.values():
        for r in stored:
            r['signature'] = digest(r['signature'])
    rows = [r for r in data.get(project['project_id'], []) if r['name'] != name]
    rows.append({'name': name, 'automatic': automatic, 'steps': len(state['history']),
                 'created': datetime.datetime.now().isoformat(timespec='seconds'),
                 'signature': signature(state, items, variables)})
    automatic_rows = [r for r in rows if r['automatic']]
    for old in automatic_rows[:-AUTO_LIMIT]:
        rows.remove(old)
    data[project['project_id']] = rows
    _write(CHECKPOINTS, json.dumps(data).encode())
    return rows[-1]


_batch = []


def restorable(function):
    """Record a restore point before a modeling tool changes anything."""
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        if _batch:
            return function(*args, **kwargs)
        label = f"before {function.__name__.removeprefix('native_')} {datetime.datetime.now():%H:%M:%S.%f}"[:-3]
        _store_checkpoint(label, True)
        return function(*args, **kwargs)
    return wrapper


def native_checkpoint(name: str) -> dict:
    """Save a named restore point of the open project (history, items, variables)."""
    if not name or len(name) > 80:
        raise ValueError('Supply a name of at most 80 characters')
    row = _store_checkpoint(name, False)
    return {'saved': name, 'history_steps': row['steps']}


def native_checkpoints() -> dict:
    """List restore points, oldest first. Automatic ones are taken before each modeling tool."""
    project = _active()
    return {'checkpoints': [{k: r[k] for k in ('name', 'steps', 'created', 'automatic')}
                            for r in _load_json(CHECKPOINTS).get(project.get('project_id'), [])]}


def _current_signature():
    _, state, items, variables = _snapshot()
    return signature(state, items, variables)


def _step(command_id, before):
    with core.connection(True):
        core.call('module_command', command_id=command_id)
    deadline = time.monotonic() + 2
    while True:
        now = _current_signature()
        if now != before or time.monotonic() > deadline:
            return now
        time.sleep(.05)


def _unblock_undo(current):
    """Make undo work again.

    After a selection of several sketch regions is abandoned, Shapr3D reports every undo as done
    but changes nothing until a new history step exists. Add a throwaway sketch and take it back."""
    import native_build  # not at the top: native_build uses this module through core
    folder = Path(tempfile.mkdtemp(prefix='undo-unblock-'))
    try:
        path = folder / 'undo_unblock.dxf'
        native_build.write_dxf([('undo_unblock', [[0, 0, 0], [10, 0, 0], [0, 10, 0]])], path)
        _batch.append(True)  # no restore point for the throwaway sketch
        try:
            core.native_import_file(str(path))
        finally:
            _batch.pop()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if _step(277, _current_signature()) != current:
        raise RuntimeError('The temporary sketch "undo_unblock" could not be taken back')


def native_restore(name: str) -> dict:
    """Undo back to a restore point. This also undoes manual edits made after it. If the point cannot be reached, the undos are redone."""
    project = _active()
    rows = [r for r in _load_json(CHECKPOINTS).get(project.get('project_id'), []) if r['name'] == name]
    if not rows:
        raise ValueError('Unknown restore point for this project; see native_checkpoints')
    target = digest(rows[0]['signature'])
    with core.connection(True):
        core.call('module_command', command_id=43)
    current, undone, unchanged, failure = _current_signature(), 0, 0, None
    start, unblocked = current, False
    while current != target:
        if undone >= 100:
            failure = 'This restore point is more than 100 undo steps back, which is as far as it goes'
            break
        if unchanged >= 5:
            failure = 'Undo no longer leads to this restore point'
            break
        try:
            after = _step(277, current)
            if after == current == start and not unblocked:
                unblocked = True
                _unblock_undo(current)
                continue
        except RuntimeError as error:
            failure = str(error)
            break
        undone += 1
        unchanged = unchanged + 1 if after == current else 0
        current = after
    if failure:
        redone = 0
        for _ in range(undone):
            try:
                current = _step(119, current)
            except RuntimeError:  # nothing left to redo; keep the reason for the failure
                break
            redone += 1
        raise RuntimeError(f'{failure}. Redid {redone} of {undone} undo calls; check native_scene. '
                           'The undo history may have been reset by reopening the project.')
    return {'restored': name, 'undo_steps': undone}


# ---------------------------------------------------------------- tips

def native_tips(show: bool = False) -> dict:
    """Hide (default) or show Shapr3D's green tip cards in Native Lab. Applies until the app is restarted; the next tool call after a restart hides them again."""
    with core.connection() as _:
        return core.call('module_tips', block=not show)


# ---------------------------------------------------------------- look

VIEWS = {'current': None, 'iso': 89, 'iso2': 90, 'default': 31, 'front': 280, 'back': 278,
         'left': 281, 'right': 283, 'top': 284, 'bottom': 279}


def _window_id():
    found = subprocess.run(['pgrep', '-f', str(LAB_ROOT / 'Shapr3D Native Lab.app/Contents/MacOS/Shapr3D')],
                           capture_output=True, text=True)
    if found.returncode:
        raise RuntimeError('Shapr3D Native Lab is not running')
    script = '''function run(a){ObjC.import("CoreGraphics");ObjC.import("Foundation");
const l=ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo(0,0)));
const w=l.filter(w=>w.kCGWindowOwnerPID==Number(a[0])&&w.kCGWindowLayer==0&&w.kCGWindowBounds.Height>200);
w.sort((x,y)=>y.kCGWindowBounds.Width*y.kCGWindowBounds.Height-x.kCGWindowBounds.Width*x.kCGWindowBounds.Height);
return w.length?String(w[0].kCGWindowNumber):"";}'''
    window = subprocess.run(['osascript', '-l', 'JavaScript', '-e', script, found.stdout.split()[0]],
                            capture_output=True, text=True, timeout=20).stdout.strip()
    if not window.isdigit():
        raise RuntimeError('No Native Lab window found')
    return window


def capture_window(max_pixels=1400):
    folder = LAB_ROOT / 'captures'
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / f'{uuid.uuid4().hex}.png'
    try:
        done = subprocess.run(['screencapture', '-x', '-o', f'-l{_window_id()}', str(path)], capture_output=True, text=True, timeout=20)
        if done.returncode or not path.exists():
            raise RuntimeError('Screen capture failed. Allow Screen Recording for the app running this server in System Settings.')
        subprocess.run(['sips', '-Z', str(max_pixels), str(path)], capture_output=True, check=True)
        return path.read_bytes()
    finally:
        path.unlink(missing_ok=True)


def native_look(view: str = 'current', fit: bool = True) -> Image:
    """Picture of the Native Lab window. view: current, iso, iso2, default, front, back, left, right, top, bottom. fit zooms to the model."""
    if view not in VIEWS:
        raise ValueError(f'view must be one of {sorted(VIEWS)}')
    with core.connection(True):
        core.call('module_command', command_id=43)
        if VIEWS[view] is not None:
            core.call('module_command', command_id=VIEWS[view])
            time.sleep(.5)
        if fit and not core.call('module_inspect')['empty']:
            core.call('module_command', command_id=292)
        time.sleep(.7)
        return Image(data=capture_window(), format='png')


# ---------------------------------------------------------------- faces and edges

def _body(body):
    rows = [i for i in core.call('module_items')['items'] if i['class'] == 'MTBodyItem']
    matches = [r for r in rows if body in r['body_ids']] or [r for r in rows if r['name'] == body]
    if len(matches) != 1 or len(matches[0]['body_ids']) != 1:
        raise ValueError(f'"{body}" does not name exactly one body; bodies: {[r["name"] for r in rows]}')
    return matches[0]


def _scan(body):
    """Must be called inside a mutating connection."""
    row = _body(body)
    box = _mm(row['bounding_box_m'])
    grids, radius = native_topology.ray_grids(box['min'], box['max'])
    raw = core.call('module_topology', grids=grids, radius_mm=radius, body_id=row['body_ids'][0], timeout=90)
    tolerance = radius + 0.01
    parts = native_topology.describe(raw['parts'], tolerance)
    low, high = native_topology.face_box(raw['parts']) or native_topology.extents(parts, box['min'], box['max'])
    box = {'min': low, 'max': high, 'size': [round(b - a, 4) for a, b in zip(low, high)]}
    return row, box, tolerance, parts, raw['rays']


def native_topology_of(body: str) -> dict:
    """List a body's faces and edges (found by ray sampling, so very small features can be missed). Positions in mm."""
    with core.connection(True):
        core.call('module_command', command_id=43)
        row, box, tolerance, parts, rays = _scan(body)
    return {'body': row['name'], 'box_mm': box, 'tolerance_mm': round(tolerance, 3), 'rays': rays,
            'faces': sum(p['kind'] == 'face' for p in parts), 'edges': sum(p['kind'] == 'edge' for p in parts),
            'parts': [{k: v for k, v in p.items() if k not in ('body_id', 'hits', 'tap')} for p in parts]}


def _stored_query(name):
    project = core.call('module_active_project')['project_id']
    saved = _load_json(REFERENCES).get(project, {}).get(name)
    if not saved:
        raise ValueError(f'No saved reference named {name}')
    return saved


def _select(body, kind, where, reference):
    """Resolve a description to current parts and select them. Inside a mutating connection."""
    if reference:
        if body or kind or where:
            raise ValueError('Give either a saved reference or body/kind/where')
        saved = _stored_query(reference)
        body, kind, where = saved['body'], saved['kind'], saved['where']
    if not body or not kind:
        raise ValueError('Give a body and a kind (face or edge), or a saved reference')
    core.call('module_command', command_id=43)
    row, box, tolerance, parts, _ = _scan(body)
    matches = native_topology.query(parts, kind, where, box['min'], box['max'], tolerance)
    if not matches:
        raise RuntimeError(f'Nothing on {row["name"]} matches {kind} {where}')
    for number, part in enumerate(matches):
        # The first pick uses the app's default. To add more, the app wants
        # selection mode 1 for edges and 0 for faces (found by trial on build 11926).
        add = {'modes': 1 if part['kind'] == 'edge' else 0} if number else {}
        core.call('module_select_part', part_ref=part['part_ref'], **add, **{k: v for k, v in part['tap'].items() if v})
        deadline = time.monotonic() + 3
        while not core.call('module_part_selected', part_ref=part['part_ref'])['selected']:
            if time.monotonic() > deadline:
                raise RuntimeError('Shapr3D did not select a matched part')
            time.sleep(.02)
    lost = [p for p in matches if not core.call('module_part_selected', part_ref=p['part_ref'])['selected']]
    if lost:
        raise RuntimeError('Shapr3D did not keep every matched part selected')
    return row, matches


def native_find_parts(body: str, kind: str, where: dict | None = None) -> dict:
    """Find faces or edges by meaning. where keys: at (top/bottom/left/right/front/back or a list), facing (+x..-z, faces), parallel (x/y/z, edges), shape (planar/curved/straight), near [x,y,z], limit."""
    with core.connection(True):
        core.call('module_command', command_id=43)
        row, box, tolerance, parts, _ = _scan(body)
    matches = native_topology.query(parts, kind, where, box['min'], box['max'], tolerance)
    return {'body': row['name'], 'count': len(matches), 'matches': [{k: p[k] for k in ('kind', 'shape', 'center', 'min', 'max')} for p in matches]}


def native_select_parts(body: str | None = None, kind: str | None = None, where: dict | None = None, reference: str | None = None) -> dict:
    """Select faces or edges by meaning (see native_find_parts) or by a saved reference name."""
    with core.connection(True):
        row, matches = _select(body, kind, where, reference)
    return {'completed': True, 'body': row['name'], 'count': len(matches), 'centers': [p['center'] for p in matches]}


def native_save_reference(name: str, body: str, kind: str, where: dict) -> dict:
    """Name a face/edge description so it can be reused after edits. It is re-resolved each time, so it follows dimension changes. Name the body first."""
    if not name or len(name) > 60:
        raise ValueError('Supply a short reference name')
    found = native_find_parts(body, kind, where)
    if not found['count']:
        raise ValueError('The description matches nothing now')
    project = _active()['project_id']
    data = _load_json(REFERENCES)
    data.setdefault(project, {})[name] = {'body': found['body'], 'kind': kind, 'where': where}
    _write(REFERENCES, json.dumps(data).encode())
    return {'saved': name, 'matches_now': found['count']}


def _edge_feature(command_id, size_mm, body, where, reference):
    if not 0 < size_mm <= 50:
        raise ValueError('The size must be positive and at most 2000 mm')
    with core.connection(True):
        core.call('module_command', command_id=43)
        before = core.call('module_inspect')
        row, matches = _select(body, None if reference else 'edge', where, reference)
        if any(p['kind'] != 'edge' for p in matches):
            raise ValueError('The reference does not describe edges')
        core.call('module_command', command_id=command_id)
        try:
            core.tool_parameter()
            core.enter_distance(size_mm)
            core.call('module_finish')
        except Exception:
            core.cancel_tool()
            raise
        core.call('module_command', command_id=43)
        state = core.wait_for(lambda s: len(s['history']) > len(before['history']))
    return {'completed': True, 'body': row['name'], 'edges': len(matches),
            'new_step': state['history'][-1]['name'], 'history': state['history']}


def native_fillet_edges(radius_mm: float, body: str | None = None, where: dict | None = None, reference: str | None = None) -> dict:
    """Round every edge matching a description or saved reference, as one native Fillet step."""
    return _edge_feature(222, radius_mm, body, where, reference)


def native_chamfer_edges(distance_mm: float, body: str | None = None, where: dict | None = None, reference: str | None = None) -> dict:
    """Bevel every edge matching a description or saved reference, as one native Chamfer step."""
    return _edge_feature(205, distance_mm, body, where, reference)


def native_shell_body(thickness_mm: float, body: str | None = None, where: dict | None = None, reference: str | None = None) -> dict:
    """Hollow a body with walls of this thickness, opening the described faces, e.g. where={"facing": "top"}."""
    if not 0 < thickness_mm <= 2000:
        raise ValueError('Thickness must be positive and at most 50 mm')
    with core.connection(True):
        core.call('module_command', command_id=43)
        before = core.call('module_inspect')
        row, matches = _select(body, None if reference else 'face', where, reference)
        if any(p['kind'] != 'face' for p in matches):
            raise ValueError('The reference does not describe faces')
        core.call('module_command', command_id=266)
        try:
            core.tool_parameter()
            core.enter_distance(thickness_mm)
            core.call('module_finish')
        except Exception:
            core.cancel_tool()
            raise
        core.call('module_command', command_id=43)
        state = core.wait_for(lambda s: len(s['history']) > len(before['history']))
    return {'completed': True, 'body': row['name'], 'faces_opened': len(matches),
            'new_step': state['history'][-1]['name'], 'history': state['history']}


# ---------------------------------------------------------------- scripts

def _script_tools():
    names = ('scene', 'import_profile', 'extrude_profile', 'select_bodies', 'union_bodies',
             'transform_bodies', 'rename_body', 'variables', 'create_variable', 'fillet_edge_at',
             'offset_face_at', 'loft_sections', 'set_history_expression', 'set_history_choice',
             'command', 'measure_selection', 'items', 'status', 'topology_of', 'find_parts', 'subtract_bodies',
             'intersect_bodies', 'shell_body', 'mirror_bodies', 'scale_bodies',
             'linear_pattern', 'revolve_profile', 'sweep_profile', 'align', 'constrain_sketch', 'import_file', 'export', 'set_variable',
             'select_parts', 'save_reference', 'fillet_edges', 'chamfer_edges', 'checkpoint', 'build_parts', 'delete_bodies',
             'set_visibility', 'check_geometry', 'history', 'checkpoints')
    # Approval, revocation and restore are deliberately not scriptable.
    return {name: getattr(core, 'native_' + name) for name in names}


def native_run_script(code: str, check_only: bool = False, restore_on_error: bool = False) -> dict:
    """Run a modeling script: a Python subset with variables, for/if, lists, arithmetic and f-strings. No imports, attributes or def.

    Functions are most native_* tools without the prefix (not restore, approve/revoke, look, cancel_tool or run_script itself), e.g. scene(), import_profile(name, entities, z_mm), extrude_profile(x_mm, y_mm, distance_mm), items(), rename_body(body_id, name), find_parts(body, kind, where), fillet_edges(radius_mm, body, where), create_variable(name, expression). Helpers: rectangle(x,y,width,height), circle(x,y,radius), polygon(points) return entity lists; range, len, min, max, abs, round, sqrt, sin/cos (degrees), print.
    A restore point named "script" is saved first. Stops at the first error."""
    interpreter = native_script.Interpreter(_script_tools(), native_script.HELPERS)
    try:
        interpreter.check(code)
    except native_script.ScriptError as error:
        return {'completed': False, 'line': error.line, 'error': str(error), 'ran': False}
    if check_only:
        return {'completed': True, 'ran': False}
    _store_checkpoint('script', False)
    _batch.append(True)
    try:
        interpreter.run(code)
    except native_script.ScriptError as error:
        result = {'completed': False, 'line': error.line, 'error': str(error), 'log': interpreter.log,
                  'calls_made': interpreter.calls, 'recovery': 'Earlier edits remain. native_restore("script") undoes them.'}
        if restore_on_error:
            try:
                result['restored'] = native_restore('script')
                result['recovery'] = 'The project was restored to its state before the script.'
            except Exception as failure:
                result['restore_error'] = str(failure)
        return result
    finally:
        _batch.clear()
    return {'completed': True, 'log': interpreter.log, 'calls_made': len(interpreter.calls)}


TOOLS = (native_active_project, native_approve_project, native_revoke_project, native_scene,
         native_checkpoint, native_checkpoints, native_restore, native_look, native_topology_of,
         native_find_parts, native_select_parts, native_save_reference, native_run_script,
         native_tips)
RESTORABLE_TOOLS = (native_fillet_edges, native_chamfer_edges, native_shell_body)


def register(module):
    global core
    core = module
    for function in TOOLS:
        core.server.tool()(function)
        setattr(core, function.__name__, function)
    for function in RESTORABLE_TOOLS:
        wrapped = restorable(function)
        core.server.tool()(wrapped)
        setattr(core, function.__name__, wrapped)

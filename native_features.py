"""Mirror, Scale and linear pattern, driven through Shapr3D's own tools."""
from contextlib import contextmanager
import math
import time

import native_extras
import native_topology

core = None  # the native_mcp module, set by register()


def _tool_elements():
    """The input fields of the tool that was just opened."""
    start = time.monotonic()
    while True:
        result = core.call('module_tool_elements', activate=time.monotonic() - start > .5)
        if result.get('ready'):
            return result['elements']
        if time.monotonic() - start > 5:
            raise RuntimeError('The tool did not offer its input fields')
        time.sleep(.02)


def _enter(expression, element):
    core.call('module_tool_value', element=element, expression=expression)
    state = core.wait_for(lambda s: s['project_session'].get('distance_status', {}).get('pending') is False)
    if not state['project_session']['distance_status'].get('callback_result'):
        raise RuntimeError(f'Shapr3D rejected "{expression}"')


@contextmanager
def _tool(body_ids, command_id):
    """Select bodies, open a tool, and finish it; cancel if anything goes wrong."""
    core.call('module_command', command_id=43)
    before = core.call('module_inspect')
    core.select_bodies(body_ids)
    core.call('module_command', command_id=command_id)
    result = {}
    try:
        yield result
        core.call('module_finish')
    except Exception:
        core.cancel_tool()
        raise
    core.call('module_command', command_id=43)
    state = core.wait_for(lambda s: len(s['history']) > len(before['history']))
    result.update(completed=True, new_step=state['history'][-1]['name'], history=state['history'],
                  items=core.call('module_items')['items'])


def native_mirror_bodies(body_ids: list[str], plane_body: str, where: dict) -> dict:
    """Mirror bodies across a flat face of a body, e.g. plane_body="Plate body", where={"facing": "+x"}. Originals follow Shapr3D's "keep originals" setting. World planes cannot be picked yet."""
    with core.connection(True):
        core.call('module_command', command_id=43)
        row, box, tolerance, parts, _ = native_extras._scan(plane_body)
        faces = [p for p in native_topology.query(parts, 'face', where, box['min'], box['max'], tolerance)
                 if p.get('shape') == 'planar']
        if len(faces) != 1:
            raise ValueError(f'The description must match exactly one flat face; it matched {len(faces)}')
        with _tool(body_ids, 233) as result:
            core.call('module_select_part', part_ref=faces[0]['part_ref'], **faces[0]['tap'])
            deadline = time.monotonic() + 5
            while not core.request('check_command', command_id=96).get('can_perform'):
                if time.monotonic() > deadline:
                    raise RuntimeError('Shapr3D did not accept that face as the mirror plane')
                time.sleep(.02)
    return result


def native_scale_bodies(body_ids: list[str], factor: float) -> dict:
    """Scale bodies uniformly about the centre of the selection. factor 2 doubles the size."""
    if not math.isfinite(factor) or not 0.01 <= factor <= 100 or factor == 1:
        raise ValueError('factor must be between 0.01 and 100, and not 1')
    with core.connection(True):
        with _tool(body_ids, 264) as result:
            fields = _tool_elements()
            if len(fields) != 1 or fields[0]['numeric_type'] != 0:
                raise RuntimeError('Unexpected scale input fields')
            _enter(f'{factor:.9g}', fields[0]['index'])
    return result


def _history_value(step_name, label, occurrence, expression):
    state = core.call('module_inspect')
    index = next(i for i, s in enumerate(state['history']) if s['name'] == step_name)
    core.call('module_history_value', step_index=index, expected_step_name=step_name,
              label=label, occurrence=occurrence, expression=expression)
    state = core.wait_for(lambda s: s['project_session'].get('history_edit_status', {}).get('pending') is False)
    if state['project_session']['history_edit_status'].get('callback_status') != 0:
        raise RuntimeError(f'Shapr3D rejected "{expression}" for {label}')


def native_linear_pattern(body_ids: list[str], count_x: int = 1, spacing_x_mm: float = 0,
                          count_y: int = 1, spacing_y_mm: float = 0,
                          count_z: int = 1, spacing_z_mm: float = 0) -> dict:
    """Repeat bodies in a grid along world X, Y and Z. Counts include the original; spacing is between neighbours. Creates one native pattern step."""
    axes = [(count_x, spacing_x_mm), (count_y, spacing_y_mm), (count_z, spacing_z_mm)]
    if any(not 1 <= n <= 20 or not math.isfinite(s) or abs(s) > 200000 or (n > 1 and s == 0) for n, s in axes):
        raise ValueError('Each count must be 1-20, with a nonzero spacing within ±200 m when above 1')
    if math.prod(n for n, _ in axes) not in range(2, 201):
        raise ValueError('The pattern must make 2 to 200 instances')
    with core.connection(True):
        with _tool(body_ids, 249) as result:
            fields = {f['numeric_type']: f['index'] for f in _tool_elements()}
            if set(fields) != {0, 1}:
                raise RuntimeError('Unexpected pattern input fields')
            # The tool itself only sets X and needs at least two copies to make a step.
            _enter(str(max(count_x, 2)), fields[0])
            _enter(f'{spacing_x_mm if count_x > 1 else 10:.9g} mm', fields[1])
        step = result['new_step']
        for occurrence, (count, spacing) in enumerate(axes):
            if occurrence and count == 1:
                continue
            if count > 1 and occurrence:
                _history_value(step, 'Anzahl', occurrence, str(count))
                _history_value(step, 'Abstand', occurrence, f'{spacing:.9g} mm')
        if count_x == 1:
            _history_value(step, 'Anzahl', 0, '1')
        result.update(history=core.call('module_inspect')['history'], items=core.call('module_items')['items'])
    return result


def _world_axis(axis):
    """Find the pickable world axis. Must run before the tool is opened or inside it."""
    along = 'xyz'.index(axis)
    across = (along + 1) % 3
    for distance in (45, -45, 80, -80, 25, -25, 120, -120):
        point = [distance if i == along else 0 for i in range(3)]
        for direction in ([1 if i == across else 0 for i in range(3)],
                          [1 if i == (along + 2) % 3 else 0 for i in range(3)]):
            grid = {'origin_mm': point, 'u_mm': [0, 0, 0], 'v_mm': [0, 0, 0], 'nu': 1, 'nv': 1, 'direction': direction}
            found = core.call('module_topology', grids=[grid], radius_mm=0.5)['parts']
            axes = [p['part_ref'] for p in found if p['entity_type'] == 7]
            if axes:
                return axes[0]
    raise RuntimeError(f'The world {axis} axis is hidden behind bodies')


def _wait_done_available():
    deadline = time.monotonic() + 5
    while not core.request('check_command', command_id=96).get('can_perform'):
        if time.monotonic() > deadline:
            raise RuntimeError('Shapr3D did not accept the selection for this tool')
        time.sleep(.02)


@contextmanager
def _profile_tool(x_mm, y_mm, z_mm, command_id):
    """Pick a sketch region, open a tool on it, finish; cancel on failure."""
    before = core.call('module_inspect')
    core.pick_select(x_mm, y_mm, z_mm, 'profile')
    core.call('module_command', command_id=command_id)
    result = {}
    try:
        yield result
        _wait_done_available()
        core.call('module_finish')
    except Exception:
        core.cancel_tool()
        raise
    core.call('module_command', command_id=43)
    state = core.wait_for(lambda s: len(s['history']) > len(before['history']))
    result.update(completed=True, new_step=state['history'][-1]['name'], history=state['history'],
                  items=core.call('module_items')['items'])


def native_revolve_profile(x_mm: float, y_mm: float, axis: str, angle_deg: float = 360, z_mm: float = 0) -> dict:
    """Revolve the sketch region at (x, y, z) around the world x, y or z axis. The axis should lie in the sketch plane beside the profile (x or y for sketches at z=0)."""
    if axis not in ('x', 'y', 'z') or not math.isfinite(angle_deg) or not 0 < abs(angle_deg) <= 360:
        raise ValueError('axis must be x, y or z and the angle nonzero within ±360 degrees')
    with core.connection(True):
        core.call('module_command', command_id=43)
        axis_ref = _world_axis(axis)
        with _profile_tool(x_mm, y_mm, z_mm, 258) as result:
            core.call('module_select_part', part_ref=axis_ref)
            fields = [f for f in _tool_elements() if f['numeric_type'] == 2]
            if len(fields) != 1:
                raise RuntimeError('Unexpected revolve input fields')
            _enter(f'{angle_deg:.9g} deg', fields[0]['index'])
    return result


def native_sweep_profile(x_mm: float, y_mm: float, path_body: str, path_where: dict, z_mm: float = 0) -> dict:
    """Sweep the sketch region at (x, y, z) along edges of a body, e.g. path_where={"parallel": "z", "near": [45, 7, 5]}. Several matched edges must connect. Sketch curves cannot be used as a path yet."""
    with core.connection(True):
        core.call('module_command', command_id=43)
        row, box, tolerance, parts, _ = native_extras._scan(path_body)
        edges = native_topology.query(parts, 'edge', path_where, box['min'], box['max'], tolerance)
        if not edges:
            raise ValueError('The path description matches no edge')
        core.call('module_command', command_id=43)
        with _profile_tool(x_mm, y_mm, z_mm, 270) as result:
            for number, edge in enumerate(edges):
                add = {'modes': 1} if number else {}
                core.call('module_select_part', part_ref=edge['part_ref'], **add, **edge['tap'])
                deadline = time.monotonic() + 3
                while not core.call('module_part_selected', part_ref=edge['part_ref'])['selected']:
                    if time.monotonic() > deadline:
                        raise RuntimeError('Shapr3D did not accept a path edge')
                    time.sleep(.02)
    result['path_edges'] = len(edges)
    return result


def _flat_face(body, where):
    """Exactly one flat face, tapped at its centre. Call with no tool open or inside one."""
    row, box, tolerance, parts, _ = native_extras._scan(body)
    faces = [p for p in native_topology.query(parts, 'face', where, box['min'], box['max'], tolerance)
             if p.get('shape') == 'planar']
    if len(faces) != 1:
        raise ValueError(f'The description of {body} must match exactly one flat face; it matched {len(faces)}')
    face = faces[0]
    return face, {'ray_mm': face['center'], 'direction': face['normal']}


def native_align(source_body: str, source_where: dict, target_body: str, target_where: dict) -> dict:
    """Move a body so one of its flat faces sits on a flat face of another body, centre to centre, e.g. ("Lid", {"facing": "-z"}, "Box", {"facing": "+z"}). If a face has no material at its centre (a ring), the call fails."""
    with core.connection(True):
        core.call('module_command', command_id=43)
        before = core.call('module_inspect')
        source, tap = _flat_face(source_body, source_where)
        core.call('module_select_part', part_ref=source['part_ref'], **tap)
        deadline = time.monotonic() + 3
        while not core.call('module_part_selected', part_ref=source['part_ref'])['selected']:
            if time.monotonic() > deadline:
                raise RuntimeError('Shapr3D did not select the source face at its centre')
            time.sleep(.02)
        core.call('module_command', command_id=204)
        try:
            target, tap = _flat_face(target_body, target_where)
            core.call('module_select_part', part_ref=target['part_ref'], **tap)
            _wait_done_available()
            core.call('module_finish')
        except Exception:
            core.cancel_tool()
            raise
        core.call('module_command', command_id=43)
        state = core.wait_for(lambda s: len(s['history']) > len(before['history']))
    return {'completed': True, 'new_step': state['history'][-1]['name'], 'history': state['history']}


CONSTRAINTS = {'coincident': (6, 2), 'concentric': (7, 2), 'equal': (9, 2), 'horizontal_vertical': (10, 1),
               'lock': (11, 1), 'midpoint': (12, 2), 'parallel': (13, 2), 'perpendicular': (14, 2), 'tangent': (16, 2)}


def native_constrain_sketch(constraint: str, points: list[list[float]], z_mm: float = 0) -> dict:
    """Add a Shapr3D sketch constraint to curves of a sketch at height z. points: [[x,y], ...], one on each curve; tap a line's END to constrain the endpoint (coincident). Sketches come from native_import_profile. constraint: coincident, concentric, equal, horizontal_vertical, lock, midpoint, parallel, perpendicular, tangent."""
    if constraint not in CONSTRAINTS:
        raise ValueError(f'constraint must be one of {sorted(CONSTRAINTS)}')
    command_id, needed = CONSTRAINTS[constraint]
    if not needed <= len(points) <= 10 or any(len(p) != 2 or not all(math.isfinite(v) and abs(v) <= 360 for v in p) for p in points):
        raise ValueError(f'{constraint} needs at least {needed} points as [x, y]')
    with core.connection(True):
        # Just after an import the app may not offer constraints yet, so retry.
        for attempt in range(4):
            core.call('module_command', command_id=43)
            time.sleep(attempt * .7)
            for number, (x, y) in enumerate(points):
                grid = {'origin_mm': [x, y, z_mm], 'u_mm': [0, 0, 0], 'v_mm': [0, 0, 0], 'nu': 1, 'nv': 1, 'direction': [0, 0, 1]}
                found = [p for p in core.call('module_topology', grids=[grid], radius_mm=0.5)['parts'] if p['entity_type'] == 2]
                if len(found) != 1:
                    raise ValueError(f'Point {[x, y]} must touch exactly one visible sketch curve; it touched {len(found)}')
                core.call('module_select_part', part_ref=found[0]['part_ref'], **({'modes': 1} if number else {}))
                time.sleep(.2)  # endpoint selection cannot be queried, so allow it to settle
            if core.request('check_command', command_id=command_id).get('can_perform'):
                break
        else:
            core.call('module_command', command_id=43)
            raise RuntimeError(f'Shapr3D does not offer {constraint} for these points')
        core.call('module_command', command_id=command_id)
        time.sleep(.3)
        core.call('module_command', command_id=43)
    return {'completed': True, 'constraint': constraint, 'check': 'Verify with native_look(view="top")'}


TOOLS = (native_constrain_sketch, native_align, native_mirror_bodies, native_scale_bodies, native_linear_pattern,
         native_revolve_profile, native_sweep_profile)


def register(module):
    global core
    core = module
    for function in TOOLS:
        wrapped = native_extras.restorable(function)
        core.server.tool()(wrapped)
        setattr(core, function.__name__, wrapped)

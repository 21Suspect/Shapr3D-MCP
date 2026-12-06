"""Bulk building: many solids from one list, plus delete, hide and a geometry check.

Why this is fast (measured on build 11926):
- Shapr3D accepts sketch planes in any orientation from 3D DXF lines, so parts are
  drawn where they belong; nothing is built aside, rotated or moved.
- One Extrude takes many regions, on different planes, if they share the distance.
- Parts that touch would be merged, so touching parts go into separate Extrudes.
"""
import math
import shutil
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

MAX_PARTS = 3000
MAX_PICKS = 120          # regions per Extrude (100 verified)
TOUCH_MM = .5
SIDES = 12               # outline used only to test whether a cylinder touches something
AXIS_CLEAR_MM = .2       # a click ray this close to an origin axis may hit the axis instead


# ---------------------------------------------------------------- geometry (pure)

def _sub(a, b): return [a[i] - b[i] for i in range(3)]
def _add(a, b): return [a[i] + b[i] for i in range(3)]
def _mul(a, s): return [v * s for v in a]
def _dot(a, b): return sum(a[i] * b[i] for i in range(3))
def _cross(a, b): return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _unit(a):
    length = math.sqrt(_dot(a, a))
    if length < 1e-9:
        raise ValueError('Zero-length direction')
    return _mul(a, 1 / length)


def _normal(points):
    total = [0.0, 0.0, 0.0]
    for a, b in zip(points, points[1:] + points[:1]):
        total = _add(total, _cross(a, b))
    return _unit(total)


def self_intersecting(points, normal):
    drop = max(range(3), key=lambda k: abs(normal[k]))
    i, j = [k for k in range(3) if k != drop]
    side = lambda a, b, c: (b[i] - a[i]) * (c[j] - a[j]) - (b[j] - a[j]) * (c[i] - a[i])
    n = len(points)
    edges = [(points[k], points[(k + 1) % n]) for k in range(n)]
    for x in range(n):
        for y in range(x + 2, n):
            if x == 0 and y == n - 1:
                continue
            a, b = edges[x]
            c, d = edges[y]
            if side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0:
                return True
    return False


def circle_axes(normal):
    """X and Y of the plane of a circle, by DXF's arbitrary axis rule."""
    helper = [0, 1, 0] if abs(normal[0]) < 1 / 64 and abs(normal[1]) < 1 / 64 else [0, 0, 1]
    x = _unit(_cross(helper, normal))
    return x, _cross(normal, x)


def _cylinder(spec, index):
    if not isinstance(spec, dict) or set(spec) - {'center', 'axis', 'radius', 'height'}:
        raise ValueError(f'Part {index}: cylinder takes center [x,y,z], radius, height and optional axis [x,y,z]')
    center, axis = spec.get('center', []), spec.get('axis', [0, 0, 1])
    radius, height = spec.get('radius'), spec.get('height')
    if len(center) != 3 or len(axis) != 3:
        raise ValueError(f'Part {index}: cylinder center and axis are [x,y,z]')
    if not all(isinstance(v, (int, float)) and v >= .5 for v in (radius, height)):
        raise ValueError(f'Part {index}: cylinder radius and height of at least 0.5 mm required')
    return list(map(float, center)), _unit(axis), float(radius), float(height)


def _outline(center, axis, radius):
    """A polygon just around the circle, so the contact test errs on the safe side."""
    x, y = circle_axes(axis)
    outer = radius / math.cos(math.pi / SIDES)
    return [_add(center, _add(_mul(x, outer * math.cos(a)), _mul(y, outer * math.sin(a))))
            for a in (2 * math.pi * k / SIDES for k in range(SIDES))]


def expand(parts, frame=None):
    """Turn the compact input into prisms: name, points (base polygon), vector (extrusion).

    Cylinders also carry center and radius; their points only outline the circle."""
    if not isinstance(parts, list) or not parts:
        raise ValueError('parts must be a non-empty list')
    frame = frame or {}
    if set(frame) - {'origin', 'rotate_z'}:
        raise ValueError('frame takes origin [x,y,z] and rotate_z (degrees)')
    origin = frame.get('origin', [0, 0, 0])
    angle = math.radians(frame.get('rotate_z', 0))
    c, s = math.cos(angle), math.sin(angle)

    def turn(v):
        return [c * v[0] - s * v[1], s * v[0] + c * v[1], v[2]]

    def place(p):
        return _add(turn(p), origin)

    # Boxes may be extruded along any axis: prefer sizes shared by many boxes.
    common = Counter()
    for part in parts:
        if 'box' in part:
            b = part['box']
            for k in range(3):
                common[round(abs(b[k + 3] - b[k]), 3)] += 1
    out = []
    for index, part in enumerate(parts):
        unknown = set(part) - {'name', 'box', 'profile', 'cylinder', 'thickness', 'direction', 'repeat'}
        if unknown or not isinstance(part.get('name'), str) or not 0 < len(part['name']) <= 100:
            raise ValueError(f'Part {index}: needs a name; unknown keys {sorted(unknown)}')
        if sum(kind in part for kind in ('box', 'profile', 'cylinder')) != 1:
            raise ValueError(f'Part {index}: give exactly one of box, profile or cylinder')
        circle = None
        if 'cylinder' in part:
            center, axis, radius, height = _cylinder(part['cylinder'], index)
            circle = center, radius
            points = _outline(center, axis, radius)
            vector = _mul(axis, height)
        elif 'box' in part:
            b = part['box']
            if len(b) != 6:
                raise ValueError(f'Part {index}: box is [x0,y0,z0,x1,y1,z1]')
            low = [min(b[k], b[k + 3]) for k in range(3)]
            high = [max(b[k], b[k + 3]) for k in range(3)]
            size = _sub(high, low)
            if min(size) < .5:
                raise ValueError(f'Part {index}: every box side must be at least 0.5 mm')
            axis = max(range(3), key=lambda k: (common[round(size[k], 3)], -size[k]))
            i, j = [k for k in range(3) if k != axis]
            points = []
            for u, v in ((low[i], low[j]), (high[i], low[j]), (high[i], high[j]), (low[i], high[j])):
                p = [0, 0, 0]
                p[axis], p[i], p[j] = low[axis], u, v
                points.append(p)
            vector = [size[axis] if k == axis else 0 for k in range(3)]
        else:
            points = [list(map(float, p)) for p in part['profile']]
            if not 3 <= len(points) <= 200 or any(len(p) != 3 for p in points):
                raise ValueError(f'Part {index}: profile needs 3-200 points [x,y,z]')
            thickness = part.get('thickness')
            if not isinstance(thickness, (int, float)) or abs(thickness) < .5:
                raise ValueError(f'Part {index}: thickness of at least 0.5 mm required')
            try:
                normal = _normal(points)
            except ValueError:
                raise ValueError(f'Part {index}: the profile has no area or crosses itself') from None
            if self_intersecting(points, normal):
                raise ValueError(f'Part {index}: the profile crosses itself; check the point order')
            if any(abs(_dot(_sub(p, points[0]), normal)) > .01 for p in points):
                raise ValueError(f'Part {index}: profile points are not in one plane')
            direction = _unit(part['direction']) if 'direction' in part else normal
            if abs(abs(_dot(direction, normal)) - 1) > 1e-6:
                raise ValueError(f'Part {index}: direction must be perpendicular to the profile')
            vector = _mul(direction, thickness)
        repeats = part.get('repeat', [])
        repeats = [repeats] if isinstance(repeats, dict) else repeats
        offsets = [[0, 0, 0]]
        for r in repeats:
            count = r.get('count')
            if not isinstance(count, int) or not 1 <= count <= 1000 or len(r.get('step', [])) != 3:
                raise ValueError(f'Part {index}: repeat needs count and step [dx,dy,dz]')
            offsets = [_add(o, _mul(r['step'], n)) for o in offsets for n in range(count)]
            if len(offsets) > MAX_PARTS:
                break
        for offset in offsets:
            prism = {'name': part['name'], 'points': [place(_add(p, offset)) for p in points],
                     'vector': turn(vector)}
            if circle:
                prism.update(center=place(_add(circle[0], offset)), radius=circle[1])
            out.append(prism)
        if len(out) > MAX_PARTS:
            raise ValueError(f'At most {MAX_PARTS} parts per call')
    if any(abs(v) > 199000 for p in out for q in p['points'] for v in q):
        raise ValueError('Coordinates must stay within 199 m')
    return out


def corners(prism):
    return prism['points'] + [_add(p, prism['vector']) for p in prism['points']]


def bounds(points):
    return [min(p[k] for p in points) for k in range(3)], [max(p[k] for p in points) for k in range(3)]


def extent(prism, widen=1.0):
    """Bounding box of one part; exact for cylinders unless widened."""
    if 'radius' not in prism:
        return bounds(corners(prism))
    normal = _unit(prism['vector'])
    reach = [widen * prism['radius'] * math.sqrt(max(0.0, 1 - n * n)) for n in normal]
    ends = (prism['center'], _add(prism['center'], prism['vector']))
    return bounds([[end[k] + side * reach[k] for k in range(3)] for end in ends for side in (-1, 1)])


def misfit(box, prism, slack=2.5):
    """How far a body's box is from a part's, or None if it cannot be that part.

    The app pads boxes by about 1 mm. Curved bodies may also be boxed loosely, up to the
    square around the circle."""
    exact, loose = extent(prism), extent(prism, math.sqrt(2))
    for k in range(3):
        if not loose[0][k] - slack <= box[0][k] <= exact[0][k] + slack:
            return None
        if not exact[1][k] - slack <= box[1][k] <= loose[1][k] + slack:
            return None
    return sum(abs(box[e][k] - exact[e][k]) for e in (0, 1) for k in range(3))


def axis_clearance(point, normal):
    """Distance between the click ray (through point, along normal) and the nearest origin axis."""
    ray = _unit(normal)
    distances = []
    for axis in ([1, 0, 0], [0, 1, 0], [0, 0, 1]):
        across = _cross(ray, axis)
        size = math.sqrt(_dot(across, across))
        if size > 1e-6:
            distances.append(abs(_dot(point, across)) / size)
        else:
            distances.append(math.sqrt(max(0.0, _dot(point, point) - _dot(point, axis) ** 2)))
    return min(distances)


def pick_points(prism, normal):
    """Places to click the sketch region of a part, best first.

    The click is an endless ray. Where it also crosses an origin axis, Shapr3D reports only the
    axis, so places that stay clear of the axes come first and the others are fallbacks."""
    if 'radius' in prism:
        # Off centre: picking the exact centre of a circle was refused.
        x, y = circle_axes(_unit(prism['vector']))
        found = [_add(prism['center'], _add(_mul(x, a * prism['radius']), _mul(y, b * prism['radius'])))
                 for a, b in ((.41, .23), (-.41, -.23), (-.23, .41), (.23, -.41), (.61, .35), (-.61, -.35))]
    else:
        points = prism['points']
        first = interior_point(points, normal)
        found = [first] + [q for share in (.5, .75) for v in points
                           if inside(q := _add(first, _mul(_sub(v, first), share)), points, normal)]
    clear = [q for q in found if axis_clearance(q, normal) >= AXIS_CLEAR_MM]
    close = sorted((q for q in found if q not in clear), key=lambda q: -axis_clearance(q, normal))
    return (clear + close)[:8]


def _axes(prism):
    normal = _unit(prism['vector'])
    edges = [_unit(_sub(b, a)) for a, b in zip(prism['points'], prism['points'][1:] + prism['points'][:1])
             if math.dist(a, b) > 1e-6]
    return [normal] + [_unit(_cross(e, normal)) for e in edges], [normal] + edges


def touching(a, b):
    """True unless a separating axis keeps the two prisms more than TOUCH_MM apart."""
    faces_a, edges_a = _axes(a)
    faces_b, edges_b = _axes(b)
    candidates = faces_a + faces_b
    for e in edges_a:
        for f in edges_b:
            c = _cross(e, f)
            if _dot(c, c) > 1e-8:
                candidates.append(_unit(c))
    pa, pb = corners(a), corners(b)
    for axis in candidates:
        la = [_dot(p, axis) for p in pa]
        lb = [_dot(p, axis) for p in pb]
        if max(la) + TOUCH_MM < min(lb) or max(lb) + TOUCH_MM < min(la):
            return False
    return True


def levels(prisms):
    """Give prisms that touch different levels (greedy colouring of the contact graph)."""
    boxes = [bounds(corners(p)) for p in prisms]
    out, members = [], []
    for i, prism in enumerate(prisms):
        for level, group in enumerate(members):
            if not any(all(boxes[i][0][k] <= boxes[j][1][k] + TOUCH_MM and boxes[j][0][k] <= boxes[i][1][k] + TOUCH_MM
                           for k in range(3)) and touching(prism, prisms[j]) for j in group):
                break
        else:
            level = len(members)
            members.append([])
        members[level].append(i)
        out.append(level)
    return out


def batches(prisms):
    """(distance, level, parts) for each Extrude.

    Parts that touch are built on different levels, far apart, and lowered at the end. Otherwise they
    would be merged, and faces of parts made earlier would cut up later sketch regions."""
    grouped = defaultdict(list)
    for index, (prism, level) in enumerate(zip(prisms, levels(prisms))):
        grouped[(level, round(math.sqrt(_dot(prism['vector'], prism['vector'])), 3))].append(index)
    return [(length, level, members[i:i + MAX_PICKS]) for (level, length), members in sorted(grouped.items())
            for i in range(0, len(members), MAX_PICKS)]


def inside(q, points, normal):
    """Whether a point of the polygon's plane lies within it."""
    drop = max(range(3), key=lambda k: abs(normal[k]))
    i, j = [k for k in range(3) if k != drop]
    hit = False
    for a, b in zip(points, points[1:] + points[:1]):
        if (a[j] > q[j]) != (b[j] > q[j]) and q[i] < a[i] + (q[j] - a[j]) / (b[j] - a[j]) * (b[i] - a[i]):
            hit = not hit
    return hit


def interior_point(points, normal):
    """A point well inside the polygon, also when it is concave."""
    centre = [sum(p[k] for p in points) / len(points) for k in range(3)]
    if inside(centre, points, normal):
        return centre
    n = len(points)
    for k in range(n):
        q = [(points[k - 1][m] + points[k][m] + points[(k + 1) % n][m]) / 3 for m in range(3)]
        if inside(q, points, normal):
            return q
    raise ValueError('Could not find a point inside a profile')


def write_dxf(loops, path):
    """loops: (layer, points) for a closed polygon, or (layer, {center, normal, radius}) for a circle."""
    out = ['0', 'SECTION', '2', 'HEADER', '9', '$ACADVER', '1', 'AC1009', '9', '$INSUNITS', '70', '4',
           '0', 'ENDSEC', '0', 'SECTION', '2', 'ENTITIES']
    for layer, points in loops:
        if isinstance(points, dict):
            # DXF gives a circle's centre in the coordinates of its own plane.
            normal = points['normal']
            x, y = circle_axes(normal)
            center = [_dot(points['center'], a) for a in (x, y, normal)]
            out += ['0', 'CIRCLE', '8', layer]
            for code, value in zip((10, 20, 30, 40, 210, 220, 230), center + [points['radius']] + normal):
                out += [str(code), f'{value:.9f}']
            continue
        for a, b in zip(points, points[1:] + points[:1]):
            out += ['0', 'LINE', '8', layer]
            for code, value in zip((10, 20, 30, 11, 21, 31), a + b):
                out += [str(code), f'{value:.6f}']
    out += ['0', 'ENDSEC', '0', 'EOF']
    Path(path).write_text('\n'.join(out) + '\n')


# ---------------------------------------------------------------- native side

def _items():
    return core.call('module_items', timeout=120)['items']


def _bodies():
    return {r['body_ids'][0]: r for r in _items() if r['class'] == 'MTBodyItem'}


def _mm_box(row):
    box = row['bounding_box_m']
    return [v * 1000 for v in box['minimum']], [v * 1000 for v in box['maximum']]


def _pick_add(points, normal, first):
    for point in points:
        core.call('module_pick', x_mm=point[0], y_mm=point[1], z_mm=point[2], radius_mm=.02,
                  profiles_only=True, entity_type=3, direction=normal)
        found = core.wait_for(lambda s: not s.get('last_pick', {}).get('pending', True))['last_pick']
        if found.get('selectable_candidate'):
            break
    else:
        raise RuntimeError(f'No unique sketch region at {[round(v, 2) for v in points[0]]} (normal {normal}), '
                           f'tried {len(points)} places: {len(found.get("parts", []))} regions, hits ' + str([(h.get('entity_type'), h.get('matches_filter'), round(h.get('hit_distance_mm', 0), 4)) for h in found.get('raw_results', [])][:6]))
    # Selection mode 4 adds to the selection.
    core.call('module_select', **({} if first else {'modes': 4}))


def _extrude(picks, distance):
    """One Extrude over many (candidate points, normal) regions, kept as separate new bodies."""
    core.call('module_command', command_id=43)
    before = len(core.call('module_inspect', timeout=120)['history'])
    for n, (points, normal) in enumerate(picks):
        _pick_add(points, normal, n == 0)
    core.call('module_command', command_id=220)
    try:
        core.enter_distance(distance)
        core.call('module_finish', timeout=120)
    except Exception:
        core.cancel_tool()
        raise
    core.call('module_command', command_id=43)
    state = core.wait_for(lambda s: len(s['history']) > before, timeout=120)
    step = [h for h in state['history'] if h.get('name')][-1]
    modes = [p for p in step['parameters'] if p.get('type') == 2 and p['label'] in ('Ergebnis', 'Result')]
    if len(modes) != 1:
        raise RuntimeError('The Extrude has no unique result mode; inspect before continuing')
    # Touching an existing solid makes Shapr3D choose Union on its own.
    if modes[0]['choice'] != 0:
        core.set_history_choice(step['name'], modes[0]['label'], 0)


def _patient_translate(ids, dz):
    core.select_bodies(ids)
    time.sleep(1)
    core.call('module_command', command_id=236, timeout=120)
    end = time.monotonic() + 90
    while True:
        try:
            frame = core.call('module_gizmo', timeout=120)
            break
        except RuntimeError:
            if time.monotonic() > end:
                core.cancel_tool()
                raise
            time.sleep(1)
    x, y = frame['x_axis'], frame['y_axis']
    axes = (x, y, _cross(x, y))
    index, sign = next((i, v[2]) for i, v in enumerate(axes) if abs(abs(v[2]) - 1) < 1e-6)
    core.call('module_transform_value', element_index=index, value=dz * sign, timeout=120)
    core.wait_for(lambda s: s['project_session'].get('transform_status', {}).get('pending') is False, timeout=180)
    core.call('module_finish', timeout=120)
    core.call('module_command', command_id=43)


def _new_folder(refs, name):
    folders = lambda: [r for r in _items() if r['class'] == 'MTFolderItem']
    before = Counter(r['name'] for r in folders())
    core.call('module_group_items', item_refs=refs, timeout=120)
    end = time.monotonic() + 120
    while True:
        made = list((Counter(r['name'] for r in folders()) - before).elements())
        if made:
            break
        if time.monotonic() > end:
            raise RuntimeError('The folder did not appear')
        time.sleep(1)
    time.sleep(1)
    row = [r for r in folders() if r['name'] == made[0]]
    if len(row) == 1:
        core.call('module_rename_item', item_ref=row[0]['item_ref'], name=name, timeout=120)
        time.sleep(1)
    return len(row) == 1


def native_build_parts(parts: list, folder: str | None = None, frame: dict | None = None, check_only: bool = False) -> dict:
    """Build many solids in one call. Use this instead of repeating import_profile/extrude_profile/transform.

    Each part: {"name": "Rafter", "box": [x0,y0,z0,x1,y1,z1]} or {"name":..., "profile": [[x,y,z],...], "thickness": mm,
    "direction": [dx,dy,dz] (optional, perpendicular to the profile)}. Profiles may be vertical or sloped.
    Round parts: {"name": "Dowel", "cylinder": {"center": [x,y,z] (middle of the start face), "radius": mm,
    "height": mm, "axis": [x,y,z] (default up)}}. Never approximate a circle with a polygon. For a round hole,
    build the cylinder and cut it with native_subtract_bodies.
    "repeat": {"count": n, "step": [dx,dy,dz]} or a list of such for grids.
    frame: {"origin": [x,y,z], "rotate_z": degrees} places the whole list, e.g. on a 45 degree grid.
    All lengths in mm. Bodies are named after their part and grouped into `folder`. One restore point is saved.
    check_only validates and reports the plan without touching the project."""
    prisms = expand(parts, frame)
    plan = batches(prisms)
    level_of = {i: level for _, level, group in plan for i in group}
    count = max(level_of.values()) + 1
    summary = {'parts': len(prisms), 'extrude_groups': len(plan), 'levels': count,
               'distances_mm': sorted({length for length, _, _ in plan})}
    if check_only:
        return {'completed': True, 'built': False, **summary}
    started = time.monotonic()
    point = f'build_parts {folder or ""} {time.strftime("%H:%M:%S")}'[:80]
    core.native_extras._store_checkpoint(point, False)
    work = Path(tempfile.mkdtemp(prefix='build-parts-'))
    tag = format(int(time.time() * 10) % 0xffffff, 'x')
    try:
        with core.connection(True):
            core.call('module_command', command_id=43)
            existing = _bodies()
            low, high = bounds([p for prism in prisms for p in extent(prism)])
            # Faces of existing solids split sketch regions, so build above them if they overlap the target.
            near = [box for box in map(_mm_box, existing.values())
                    if all(box[0][k] <= high[k] + 2 and low[k] <= box[1][k] + 2 for k in range(3))]
            base = 0.0
            if near:
                base = round(max(_mm_box(r)[1][2] for r in existing.values()) - low[2] + 2000)
            step = round(high[2] - low[2] + 1000)
            if high[2] + base + step * (count - 1) > 199000:
                raise ValueError('Not enough height to build the levels apart; split the parts into several calls')
            lifts = [base + step * level for level in range(count)]
            placed = []
            for i, p in enumerate(prisms):
                up = [0, 0, lifts[level_of[i]]]
                moved = {**p, 'points': [_add(q, up) for q in p['points']]}
                if 'radius' in p:
                    moved['center'] = _add(p['center'], up)
                placed.append(moved)
        made = set()
        for number, (length, level, group) in enumerate(plan):
            loops, planes, layer_of = [], {}, {}
            for i in group:
                prism = placed[i]
                normal = _unit(prism['vector'])
                axis = next(v for v in normal if abs(v) > 1e-6)
                key = _mul(normal, 1 if axis > 0 else -1)
                plane = tuple(round(v, 5) for v in key) + (round(_dot(prism['points'][0], key), 2),)
                layer_of[i] = planes.setdefault(plane, f'bp{tag}_{number}_{len(planes)}')
                loops.append((layer_of[i], {'center': prism['center'], 'normal': key, 'radius': prism['radius']}
                              if 'radius' in prism else prism['points']))
            path = work / f'bp{tag}_{number}.dxf'
            write_dxf(loops, path)
            core.native_import_file(str(path))
            with core.connection(True):
                sketches = {r['name']: r for r in _items() if r['class'] == 'MTSketchPlaneItem'}
                picks = defaultdict(list)
                for i in group:
                    prism = placed[i]
                    normal = sketches[layer_of[i]]['plane_normal']
                    sign = 1 if _dot(normal, prism['vector']) > 0 else -1
                    picks[sign].append((pick_points(prism, normal), normal))
                for sign, chosen in picks.items():
                    before = set(_bodies())
                    _extrude(chosen, sign * length)
                    new = set(_bodies()) - before
                    if len(new) != len(chosen):
                        raise RuntimeError(f'Extrude made {len(new)} bodies for {len(chosen)} regions')
                    made |= new
        with core.connection(True):
            now = _bodies()
            made = [i for i in now if i not in existing]
            free = set(range(len(placed)))
            named = defaultdict(list)
            level_ids = defaultdict(list)
            wrong = []
            for body in made:
                box = _mm_box(now[body])
                fit = [(error, n) for n in free if (error := misfit(box, placed[n])) is not None]
                if fit:
                    best = min(fit)[1]
                    free.remove(best)
                    named[placed[best]['name']].append(body)
                    level_ids[level_of[best]].append(body)
                else:
                    wrong.append([[round(v) for v in side] for side in box])
            if wrong or free:
                raise RuntimeError(f'{len(wrong)} bodies have the wrong shape and {len(free)} parts are missing, e.g. '
                                   f'{[prisms[n]["name"] for n in sorted(free)][:5]} {wrong[:3]}')
            for level, ids in sorted(level_ids.items()):
                if lifts[level]:
                    _patient_translate(ids, -lifts[level])
            for name, ids in named.items():
                rows = [r for r in _items() if r['class'] == 'MTBodyItem' and r['body_ids'][0] in set(ids)]
                core.call('module_rename_item', item_refs=[r['item_ref'] for r in rows], name=name, timeout=120)
                time.sleep(.5)
            grouped = False
            if folder and made:
                wanted = set(made)
                grouped = _new_folder([r['item_ref'] for r in _items()
                                       if r['class'] == 'MTBodyItem' and r['body_ids'][0] in wanted], folder)
                sketches = [r['item_ref'] for r in _items()
                            if r['class'] == 'MTFolderItem' and r['name'].startswith(f'bp{tag}_')]
                if sketches:
                    _new_folder(sketches, f'{folder} sketches')
            faults = sum(bool(_bodies()[i]['has_faults']) for i in made)
        return {'completed': True, 'built': True, **summary, 'bodies': len(made), 'faulty_bodies': faults,
                'folder': folder if grouped else None, 'body_ids': made,
                'seconds': round(time.monotonic() - started, 1), 'restore_point': point}
    except Exception as error:
        # A half-built result leaves sketches that disturb the next attempt, so take it back.
        try:
            core.cancel_tool()
            core.native_restore(point)
            outcome = 'the project was restored to its state before the call'
        except Exception as failure:
            outcome = f'automatic restore failed ({failure}); use native_restore("{point}") or inspect the project'
        raise RuntimeError(f'{error}; {outcome}') from error
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _match(body_ids, name):
    if bool(body_ids) == bool(name):
        raise ValueError('Give either body_ids or an exact body name')
    rows = _bodies()
    chosen = body_ids if body_ids else [i for i, r in rows.items() if r['name'] == name]
    missing = [i for i in chosen if i not in rows]
    if missing or not chosen:
        raise ValueError(f'No such bodies: {missing or name}')
    return rows, chosen


def _command_on(body_ids, command_id):
    core.select_bodies(body_ids)
    core.call('module_command', command_id=command_id)
    time.sleep(.5)
    core.call('module_command', command_id=43)


def native_delete_bodies(body_ids: list[str] | None = None, name: str | None = None) -> dict:
    """Delete bodies, chosen by IDs or by exact name (all with that name). Adds a Delete step; a restore point is saved."""
    core.native_extras._store_checkpoint(f'before delete {time.strftime("%H:%M:%S")}', False)
    with core.connection(True):
        core.call('module_command', command_id=43)
        rows, chosen = _match(body_ids, name)
        _command_on(chosen, 32)
        left = set(_bodies())
        if left & set(chosen) or len(left) != len(rows) - len(chosen):
            raise RuntimeError('Delete did not remove exactly the chosen bodies; inspect the project')
        return {'completed': True, 'deleted': len(chosen), 'bodies_left': len(left)}


def native_set_visibility(visible: bool, body_ids: list[str] | None = None, name: str | None = None) -> dict:
    """Show or hide bodies, chosen by IDs or exact name."""
    with core.connection(True):
        core.call('module_command', command_id=43)
        rows, chosen = _match(body_ids, name)
        change = [i for i in chosen if bool(rows[i]['hidden']) == visible]
        if change:
            _command_on(change, 195)
        now = _bodies()
        if any(bool(now[i]['hidden']) == visible for i in chosen):
            raise RuntimeError('Visibility did not change as requested')
        return {'completed': True, 'changed': len(change), 'visible': visible}


def obj_boxes(text, rotate_z=0):
    """Extent of every group of an OBJ export (metres in, mm out), in a frame turned by rotate_z."""
    angle = math.radians(-rotate_z)
    c, s = math.cos(angle), math.sin(angle)
    points, groups, current = [], defaultdict(set), None
    for line in text.splitlines():
        if line.startswith('v '):
            x, y, z = map(float, line.split()[1:4])
            points.append(((c * x - s * y) * 1000, (s * x + c * y) * 1000, z * 1000))
        elif line.startswith('g '):
            current = line[2:].strip()
        elif line.startswith('f ') and current is not None:
            groups[current].update(int(t.split('/')[0]) - 1 for t in line.split()[1:])
    return {name: bounds([points[i] for i in ids]) for name, ids in groups.items()}


def native_check_geometry(prefix: str, rotate_z: float = 0, tolerance_mm: float = 8, limit: int = 15) -> dict:
    """Extent of all visible bodies whose name starts with prefix, and what they overlap, measured on a fresh mesh export.

    rotate_z gives the angle of a building grid (e.g. 45), so boxes are tight there. Overlap is a box test:
    sloped or L-shaped parts can be reported although they do not touch."""
    folder = Path(tempfile.mkdtemp(prefix='check-'))
    try:
        target = folder / 'check.obj'
        core.native_export('obj', str(target), True)
        boxes = obj_boxes(target.read_text(errors='replace'), rotate_z)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    key = prefix.replace(' ', '_')
    mine = [n for n in boxes if n.startswith(key)]
    if not mine:
        raise ValueError(f'No visible body name starts with {prefix!r}')
    low, high = bounds([p for n in mine for p in boxes[n]])
    pairs = Counter()
    base = lambda n: n.split('_(')[0]
    chosen = set(mine)
    for a in mine:
        for b, box in boxes.items():
            if b == a or (b in chosen and b < a):
                continue
            if all(min(boxes[a][1][k], box[1][k]) - max(boxes[a][0][k], box[0][k]) > tolerance_mm for k in range(3)):
                pairs[(base(a), base(b))] += 1
    return {'bodies': len(mine), 'minimum_mm': [round(v, 1) for v in low], 'maximum_mm': [round(v, 1) for v in high],
            'rotate_z': rotate_z, 'overlap_pairs': sum(pairs.values()),
            'overlaps': [{'a': a, 'b': b, 'count': n} for (a, b), n in pairs.most_common(limit)]}


def register(module):
    global core
    core = module
    for function in (native_build_parts, native_delete_bodies, native_set_visibility, native_check_geometry):
        core.server.tool()(function)
        setattr(core, function.__name__, function)

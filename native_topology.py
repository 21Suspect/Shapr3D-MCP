"""Turn ray hits into described faces and edges, and select them by meaning.

Pure functions (millimeters, Z up) so they can be tested without Shapr3D.
Face/edge identity changes when a body is recomputed, so references are stored
as questions ("straight edges at the top") and answered again each time.
"""
import math

AXES = 'xyz'
EDGE, FACE = 0, 1
SIDES = {'left': (0, -1), 'right': (0, 1), 'front': (1, -1), 'back': (1, 1),
         'bottom': (2, -1), 'top': (2, 1)}
FACING = {**{f'{s}{a}': (i, 1 if s == '+' else -1) for i, a in enumerate(AXES) for s in '+-'}, **SIDES}


TILT = 0.35


def face_box(rows):
    """True extent of a body: the union of the app's per-face boxes (meters in, mm out).

    The app's whole-body box is padded in some directions but not others, so it
    cannot be corrected by a fixed amount. Per-face boxes are exact.
    """
    boxes = [r['box_m'] for r in rows if r['entity_type'] == FACE and r.get('box_m')]
    if not boxes:
        return None
    return ([round(min(b[0][i] for b in boxes) * 1000, 4) for i in range(3)],
            [round(max(b[1][i] for b in boxes) * 1000, 4) for i in range(3)])


def ray_grids(minimum, maximum, max_cells=60):
    """Ray grids over a bounding box, plus the pick radius.

    A ray only reports what it meets first, so each axis is cast from both sides,
    and again slightly tilted to see walls inside holes and pockets.
    """
    extent = [max(maximum[i] - minimum[i], 0) for i in range(3)]
    if not all(math.isfinite(v) for v in extent) or max(extent) <= 0:
        raise ValueError('The body has no usable bounding box')
    # Large (building-sized) bodies keep the same cell count with wider spacing.
    spacing = max(max(extent) / max_cells, 0.1)
    if max(extent) <= 150:
        spacing = min(spacing, 2.5)
    radius = round(min(0.75 * spacing, 1.5), 4)
    grids = []
    for axis in range(3):
        u, v = [i for i in range(3) if i != axis]
        # Reach slightly past the box so silhouette edges are inside the grid.
        origin = [(minimum[i] + maximum[i]) / 2 for i in range(3)]
        origin[u], origin[v] = minimum[u] - radius / 2, minimum[v] - radius / 2
        width = {i: extent[i] + radius for i in (u, v)}
        for sign in (1, -1):
            for tilt, step in ((None, spacing), (u, spacing * 1.5), (v, spacing * 1.5)):
                for lean in ((0,) if tilt is None else (TILT, -TILT)):
                    direction = [0, 0, 0]
                    direction[axis] = sign
                    if tilt is not None:
                        direction[tilt] = lean
                    grids.append({
                        'origin_mm': origin,
                        'u_mm': [width[u] if i == u else 0 for i in range(3)],
                        'v_mm': [width[v] if i == v else 0 for i in range(3)],
                        'nu': min(math.ceil(width[u] / step) + 1, 400),
                        'nv': min(math.ceil(width[v] / step) + 1, 400),
                        'direction': direction,
                    })
    return grids, radius


def extents(parts, minimum, maximum):
    """The real extent of the scanned body: where its faces and edges actually are."""
    if not parts:
        return minimum, maximum
    return ([min(p['min'][i] for p in parts) for i in range(3)],
            [max(p['max'][i] for p in parts) for i in range(3)])


def describe(rows, tolerance):
    """Summarize raw scan rows as faces and edges."""
    parts = []
    for row in rows:
        if row['entity_type'] not in (EDGE, FACE) or not row['samples']:
            continue
        points = [s['p'] for s in row['samples']]
        low = [min(p[i] for p in points) for i in range(3)]
        high = [max(p[i] for p in points) for i in range(3)]
        # Tap near the middle of the part, away from corners shared with neighbours.
        mean = [sum(p[i] for p in points) / len(points) for i in range(3)]
        middle = min(row['samples'], key=lambda s: math.dist(s['p'], mean))
        part = {
            'part_ref': row['part_ref'], 'body_id': row['body_id'],
            'tap': {'ray_mm': middle.get('ray'), 'direction': middle.get('dir')},
            'kind': 'edge' if row['entity_type'] == EDGE else 'face',
            'min': [round(v, 4) for v in low], 'max': [round(v, 4) for v in high],
            'center': [round((a + b) / 2, 4) for a, b in zip(low, high)],
            'hits': row['hits'],
        }
        if part['kind'] == 'face':
            if row.get('box_m'):
                part['min'] = [round(v * 1000, 4) for v in row['box_m'][0]]
                part['max'] = [round(v * 1000, 4) for v in row['box_m'][1]]
                part['center'] = [round((a + b) / 2, 4) for a, b in zip(part['min'], part['max'])]
            normals = [n for n in row.get('normals', []) if isinstance(n, list)]
            planar = bool(normals) and all(abs(sum(a * b for a, b in zip(n, normals[0]))) > 0.9999 for n in normals)
            part['shape'] = 'planar' if planar else 'curved'
            if planar:
                # A planar face has no extent along its normal.
                n = normals[0]
                part['normal'] = [round(v, 4) for v in n]
        else:
            flat = [i for i in range(3) if high[i] - low[i] <= tolerance]
            if len(flat) == 2:
                part['shape'] = 'straight'
                part['parallel'] = AXES[next(i for i in range(3) if i not in flat)]
            else:
                part['shape'] = 'straight' if _collinear(points, tolerance) else 'curved'
        parts.append(part)
    return sorted(parts, key=lambda p: (p['kind'], p['center'][2], p['center'][1], p['center'][0]))


def _collinear(points, tolerance):
    a = points[0]
    b = max(points, key=lambda p: math.dist(a, p))
    length = math.dist(a, b)
    if length <= tolerance:
        return False
    d = [(b[i] - a[i]) / length for i in range(3)]
    for p in points:
        t = sum((p[i] - a[i]) * d[i] for i in range(3))
        if math.dist(p, [a[i] + t * d[i] for i in range(3)]) > tolerance:
            return False
    return True


def query(parts, kind, where, minimum, maximum, tolerance):
    """Return the parts of one kind that satisfy every condition in `where`."""
    if kind not in ('face', 'edge'):
        raise ValueError('kind must be face or edge')
    where = dict(where or {})
    unknown = set(where) - {'at', 'facing', 'parallel', 'shape', 'near', 'limit'}
    if unknown:
        raise ValueError(f'Unknown conditions: {sorted(unknown)}')
    matches = [p for p in parts if p['kind'] == kind]
    if 'at' in where:
        sides = where['at'] if isinstance(where['at'], list) else [where['at']]
        for side in sides:
            if side not in SIDES:
                raise ValueError(f'"at" must be one of {sorted(SIDES)}')
            axis, sign = SIDES[side]
            limit = maximum[axis] if sign > 0 else minimum[axis]
            key = 'min' if sign > 0 else 'max'
            matches = [p for p in matches if abs(p[key][axis] - limit) <= tolerance]
    if 'facing' in where:
        if kind != 'face' or where['facing'] not in FACING:
            raise ValueError(f'"facing" applies to faces and must be one of {sorted(FACING)}')
        axis, sign = FACING[where['facing']]
        matches = [p for p in matches if p.get('normal') and p['normal'][axis] * sign > 0.999]
    if 'parallel' in where:
        if kind != 'edge' or where['parallel'] not in AXES:
            raise ValueError('"parallel" applies to edges and must be x, y or z')
        matches = [p for p in matches if p.get('parallel') == where['parallel']]
    if 'shape' in where:
        matches = [p for p in matches if p.get('shape') == where['shape']]
    if 'near' in where:
        target = where['near']
        matches.sort(key=lambda p: _box_distance(p, target))
        matches = matches[:int(where.get('limit', 1))]
    elif 'limit' in where:
        matches = matches[:int(where['limit'])]
    return matches


def _box_distance(part, point):
    return math.dist(point, [min(max(point[i], part['min'][i]), part['max'][i]) for i in range(3)])

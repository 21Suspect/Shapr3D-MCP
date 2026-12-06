"""Section drawings from a mesh export: cut surfaces filled 100 % black, visible edges behind as thin lines.

Pure Python (no numpy). The geometry code does not need Shapr3D, so it is unit tested offline.

Frame: a building grid turned by rotate_z degrees. along="u" draws the u axis left to right and cuts at a v
coordinate; along="v" is the other way round. Coordinates are millimetres in that grid (for rotate_z=45,
u = (x + y)/sqrt2 and v = (y - x)/sqrt2). look=+1 views towards +v (or +u), look=-1 the opposite way.
"""
import math
import shutil
import tempfile
import zlib
from collections import defaultdict
from pathlib import Path

FEATURE_ANGLE = 25          # degrees between neighbouring faces for a drawn edge
CONTEXT = ('Land', 'Uferkante', 'Wasser')
DEFAULT_SKIP = ('Rowing', 'Motor', 'Restaurant')


# ---------------------------------------------------------------- mesh

def parse_obj(text):
    """Vertices (metres to mm) and faces: [(group, [vertex indices])]."""
    verts, faces, group = [], [], 'body'
    for line in text.splitlines():
        if line.startswith('v '):
            x, y, z = line.split()[1:4]
            verts.append((float(x) * 1000, float(y) * 1000, float(z) * 1000))
        elif line.startswith('g '):
            group = line[2:].strip()
        elif line.startswith('f '):
            idx = [int(t.split('/')[0]) - 1 for t in line.split()[1:]]
            faces.append((group, idx))
    return verts, faces


class Frame:
    def __init__(self, rotate_z, along, at, look):
        if along not in ('u', 'v') or look not in (1, -1):
            raise ValueError('along must be "u" or "v", look 1 or -1')
        t = math.radians(rotate_z)
        self.u = (math.cos(t), math.sin(t))
        self.v = (-math.sin(t), math.cos(t))
        a, n = (self.u, self.v) if along == 'u' else (self.v, self.u)
        self.a, self.n, self.at, self.look = a, n, at, look
        # Facing +n with z up, the right-hand direction is n x z: +u when n = v, but -v when n = u.
        self.xs = look * (1 if along == 'u' else -1)

    def project(self, p):
        """(paper x, height, depth). Depth is 0 on the cut plane and grows away from the viewer."""
        x = (p[0] * self.a[0] + p[1] * self.a[1]) * self.xs
        w = (p[0] * self.n[0] + p[1] * self.n[1] - self.at) * self.look
        return x, p[2], w


class PlanFrame:
    """A horizontal cut seen from above: paper x is the grid axis u, paper y the grid axis v (up)."""

    def __init__(self, rotate_z, at):
        t = math.radians(rotate_z)
        self.u = (math.cos(t), math.sin(t))
        self.v = (-math.sin(t), math.cos(t))
        self.at, self.xs, self.look = at, 1, 1

    def project(self, p):
        """(paper x, paper y, depth). Depth is 0 on the cut plane and grows downwards."""
        return (p[0] * self.u[0] + p[1] * self.u[1], p[0] * self.v[0] + p[1] * self.v[1], self.at - p[2])


def make_frame(spec, bodies=()):
    """The frame of a view: 'section' (vertical cut), 'plan' (horizontal cut) or 'elevation' (no cut)."""
    view = spec.get('view', 'section')
    rotate_z = spec.get('rotate_z', 0 if view == 'plan' else 45)
    if view == 'plan':
        if 'at' not in spec:
            raise ValueError('A plan needs at, the height of the cut in mm')
        return PlanFrame(rotate_z, spec['at'])
    along, look = spec.get('along', 'u'), spec.get('look', 1)
    if view == 'elevation':
        probe = Frame(rotate_z, along, 0, look)
        depths = [probe.project(p)[2] for b in bodies for p in b.points]
        if not depths:
            raise ValueError('No bodies selected')
        # The plane lies just in front of the nearest point, so nothing is cut.
        return Frame(rotate_z, along, spec['at'] if 'at' in spec else (min(depths) - 1) * look, look)
    if 'at' not in spec:
        raise ValueError('A section needs at, the position of the cut in mm')
    return Frame(rotate_z, along, spec['at'], look)


def _normal(a, b, c):
    u = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
    v = (c[0] - a[0], c[1] - a[1], c[2] - a[2])
    n = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
    length = math.sqrt(n[0] ** 2 + n[1] ** 2 + n[2] ** 2)
    return None if length < 1e-9 else (n[0] / length, n[1] / length, n[2] / length)


class Body:
    """One named group: welded vertices, triangles, feature edges."""

    def __init__(self, name, verts, faces):
        self.name = name
        weld, self.points, self.tris = {}, [], []
        for idx in faces:
            ids = []
            for i in idx:
                p = verts[i]
                key = (round(p[0] * 50), round(p[1] * 50), round(p[2] * 50))
                if key not in weld:
                    weld[key] = len(self.points)
                    self.points.append(p)
                ids.append(weld[key])
            for k in range(1, len(ids) - 1):
                if len({ids[0], ids[k], ids[k + 1]}) == 3:
                    self.tris.append((ids[0], ids[k], ids[k + 1]))
        self._edges = None

    def feature_edges(self):
        if self._edges is None:
            sides = defaultdict(list)
            for t in self.tris:
                n = _normal(*(self.points[i] for i in t))
                if n is None:
                    continue
                for a, b in ((t[0], t[1]), (t[1], t[2]), (t[2], t[0])):
                    sides[(min(a, b), max(a, b))].append(n)
            limit = math.cos(math.radians(FEATURE_ANGLE))
            out = []
            for edge, ns in sides.items():
                if len(ns) != 2 or ns[0][0] * ns[1][0] + ns[0][1] * ns[1][1] + ns[0][2] * ns[1][2] < limit:
                    out.append(edge)
            self._edges = out
        return self._edges


def bodies_from(verts, faces):
    grouped = defaultdict(list)
    for group, idx in faces:
        grouped[group].append(idx)
    return [Body(name, verts, f) for name, f in grouped.items()]


def keep_body(name, include, exclude, context):
    base = name.split('_(')[0]
    if exclude and any(base.startswith(p) or name.startswith(p) for p in exclude):
        return False
    if any(base.startswith(c) for c in CONTEXT):
        return context != 'none'
    if any(base.startswith(c) for c in DEFAULT_SKIP) and not include:
        return False
    return not include or any(name.startswith(p) or base.startswith(p) for p in include)


# ---------------------------------------------------------------- cut

def cut_loops(body, frame, shift=.02):
    """Closed outlines of the body where the cut plane crosses it, as lists of (paper x, height)."""
    pts = [frame.project(p) for p in body.points]
    w = [q[2] - shift for q in pts]
    cross = {}

    def at(a, b):
        key = (a, b) if a < b else (b, a)
        if key not in cross:
            p, q = key
            t = w[p] / (w[p] - w[q])
            cross[key] = (round(pts[p][0] + (pts[q][0] - pts[p][0]) * t, 3), round(pts[p][1] + (pts[q][1] - pts[p][1]) * t, 3))
        return cross[key]

    segs = []
    for t in body.tris:
        s = [w[i] > 0 for i in t]
        if s[0] == s[1] == s[2]:
            continue
        hits = [at(t[i], t[(i + 1) % 3]) for i in range(3) if s[i] != s[(i + 1) % 3]]
        if len(hits) == 2 and hits[0] != hits[1]:
            segs.append(hits)
    nxt = defaultdict(list)
    for a, b in segs:
        nxt[a].append(b)
        nxt[b].append(a)
    loops, used = [], set()
    for a, b in segs:
        key = (a, b) if a <= b else (b, a)
        if key in used:
            continue
        loop, prev, cur = [a], None, a
        while True:
            options = [q for q in nxt[cur] if (min(cur, q), max(cur, q)) not in used]
            if not options:
                break
            q = options[0]
            used.add((min(cur, q), max(cur, q)))
            prev, cur = cur, q
            if cur == loop[0]:
                break
            loop.append(cur)
        if len(loop) >= 3:
            loops.append(loop)
    return loops


# ---------------------------------------------------------------- visibility

class Depth:
    """A depth map of everything in front, to decide which edge pieces are visible."""

    def __init__(self, x0, x1, z0, z1, res):
        self.x0, self.z1, self.res = x0, z1, res
        self.nx = int((x1 - x0) / res) + 3
        self.ny = int((z1 - z0) / res) + 3
        self.buf = [1e18] * (self.nx * self.ny)

    def triangle(self, a, b, c):
        res, x0, z1, nx, ny, buf = self.res, self.x0, self.z1, self.nx, self.ny, self.buf
        pa = ((a[0] - x0) / res, (z1 - a[1]) / res, a[2])
        pb = ((b[0] - x0) / res, (z1 - b[1]) / res, b[2])
        pc = ((c[0] - x0) / res, (z1 - c[1]) / res, c[2])
        det = (pb[0] - pa[0]) * (pc[1] - pa[1]) - (pc[0] - pa[0]) * (pb[1] - pa[1])
        if abs(det) < 1e-6:
            return                                         # seen edge-on
        dmin, dmax = min(pa[2], pb[2], pc[2]), max(pa[2], pb[2], pc[2])
        # plane: depth = d0 + dx * (x - xa) + dy * (y - ya)
        dx = ((pb[2] - pa[2]) * (pc[1] - pa[1]) - (pc[2] - pa[2]) * (pb[1] - pa[1])) / det
        dy = ((pc[2] - pa[2]) * (pb[0] - pa[0]) - (pb[2] - pa[2]) * (pc[0] - pa[0])) / det
        ymin = max(int(math.floor(min(pa[1], pb[1], pc[1]))), 0)
        ymax = min(int(math.ceil(max(pa[1], pb[1], pc[1]))), ny - 1)
        edges = ((pa, pb), (pb, pc), (pc, pa))
        for y in range(ymin, ymax + 1):
            yc = y + .5
            xs = []
            for p, q in edges:
                if (p[1] <= yc < q[1]) or (q[1] <= yc < p[1]):
                    xs.append(p[0] + (yc - p[1]) / (q[1] - p[1]) * (q[0] - p[0]))
            if len(xs) < 2:
                continue
            xl, xr = max(int(math.ceil(min(xs) - .5)), 0), min(int(math.floor(max(xs) - .5)), nx - 1)
            row = y * nx
            base = pa[2] + dy * (yc - pa[1])
            for x in range(xl, xr + 1):
                d = base + dx * (x + .5 - pa[0])
                d = dmin if d < dmin else (dmax if d > dmax else d)       # steep faces must not extrapolate
                if d < buf[row + x]:
                    buf[row + x] = d

    def visible(self, x, z, depth, tol):
        """An edge point is hidden only if most of the pixels around it show something clearly nearer.

        Edges often run along the border of a nearer face; looking at every neighbour would drop them."""
        ix, iy = int((x - self.x0) / self.res), int((self.z1 - z) / self.res)
        if not (0 <= ix < self.nx and 0 <= iy < self.ny):
            return True
        limit = depth - tol
        hidden = 0
        for jx, jy, weight in ((ix, iy, 2), (ix - 1, iy, 1), (ix + 1, iy, 1), (ix, iy - 1, 1), (ix, iy + 1, 1)):
            if 0 <= jx < self.nx and 0 <= jy < self.ny and self.buf[jy * self.nx + jx] < limit:
                hidden += weight
        return hidden < 4


def clip_polygon(poly, near):
    """Keep the part of a projected polygon with depth >= near."""
    out = []
    for i, p in enumerate(poly):
        q = poly[(i + 1) % len(poly)]
        pin, qin = p[2] >= near, q[2] >= near
        if pin:
            out.append(p)
        if pin != qin:
            t = (near - p[2]) / (q[2] - p[2])
            out.append((p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t, near))
    return out


# ---------------------------------------------------------------- drawing

def build_section(verts, faces, spec):
    """Everything needed to draw: black loops, visible lines, context lines, extents."""
    view = spec.get('view', 'section')
    context = spec.get('context', 'line' if view == 'section' else 'none')
    window = spec.get('window')
    depth_limit = spec.get('depth')
    bodies = [b for b in bodies_from(verts, faces) if keep_body(b.name, spec.get('include'), spec.get('exclude'), context)]
    frame = make_frame(spec, bodies)
    cut, ground = {}, []
    for body in bodies:
        loops = cut_loops(body, frame)
        if not loops:
            continue
        if body.name.split('_(')[0].startswith(CONTEXT):
            ground.append((body.name, loops))
        else:
            cut[body.name] = loops
    allx = [p[0] for loops in cut.values() for lp in loops for p in lp]
    allz = [p[1] for loops in cut.values() for lp in loops for p in lp]
    if view == 'elevation' or (view == 'plan' and not allx):
        shown = [frame.project(p) for b in bodies if not b.name.split('_(')[0].startswith(CONTEXT) for p in b.points]
        allx, allz = [q[0] for q in shown], [q[1] for q in shown]
    if not allx:
        raise ValueError('The cut plane does not meet any selected body')
    if window:
        x0, x1, z0, z1 = window                   # given in grid coordinates along the drawn axis
        if frame.xs < 0:
            x0, x1 = -x1, -x0
    else:
        pad = max(150, .04 * max(max(allx) - min(allx), max(allz) - min(allz)))
        x0, x1, z0, z1 = min(allx) - pad, max(allx) + pad, min(allz) - pad, max(allz) + pad
    # depth map from all faces behind the plane that fall in the view
    res = max(4.0, max(x1 - x0, z1 - z0) / 2600)
    depth = Depth(x0, x1, z0, z1, res)
    far = depth_limit if depth_limit else 1e9
    solids = [b for b in bodies if not b.name.split('_(')[0].startswith(CONTEXT)]
    projected = {}
    for body in solids:
        pts = [frame.project(p) for p in body.points]
        projected[body.name] = pts
        for t in body.tris:
            poly = [pts[i] for i in t]
            if max(p[2] for p in poly) < 0 or min(p[2] for p in poly) > far:
                continue
            if max(p[0] for p in poly) < x0 or min(p[0] for p in poly) > x1 or max(p[1] for p in poly) < z0 or min(p[1] for p in poly) > z1:
                continue
            poly = clip_polygon(poly, 0)
            for k in range(1, len(poly) - 1):
                depth.triangle(poly[0], poly[k], poly[k + 1])
    lines, above = [], []
    step = res
    show_above = spec.get('above') or []
    for body in solids:
        pts = projected[body.name]
        for a, b in body.feature_edges():
            p, q = pts[a], pts[b]
            if show_above and min(p[2], q[2]) < 0 and any(body.name.startswith(k) for k in show_above):
                # Parts above a plan's cut plane are drawn dashed, without hidden-line removal.
                if max(p[2], q[2]) > 0:
                    t = (0 - p[2]) / (q[2] - p[2])
                    m = (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t, 0.0)
                    p, q = (p, m) if p[2] < 0 else (m, q)
                if not (max(p[0], q[0]) < x0 or min(p[0], q[0]) > x1 or max(p[1], q[1]) < z0 or min(p[1], q[1]) > z1):
                    above.append(((p[0], p[1]), (q[0], q[1]), body.name))
                continue
            if max(p[2], q[2]) <= 0 or min(p[2], q[2]) > far:
                continue
            if p[2] < 0 or q[2] < 0:                      # cut off at the plane
                t = (0 - p[2]) / (q[2] - p[2])
                m = (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t, 0.0)
                p, q = (m, q) if p[2] < 0 else (p, m)
            if max(p[0], q[0]) < x0 or min(p[0], q[0]) > x1 or max(p[1], q[1]) < z0 or min(p[1], q[1]) > z1:
                continue
            length = math.hypot(q[0] - p[0], q[1] - p[1])
            if length < res * .5:
                continue
            n = max(1, int(length / step))
            flags = []
            for i in range(n + 1):
                t = i / n
                flags.append(depth.visible(p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t, p[2] + (q[2] - p[2]) * t, 6 + res))
            for i in range(1, n):                                  # a single hidden sample inside a visible run is noise
                if not flags[i] and flags[i - 1] and flags[i + 1]:
                    flags[i] = True
            run, run_depth = None, None
            for i, seen in enumerate(flags):
                t = i / n
                x, z = p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t
                if seen:
                    run = [(x, z), (x, z)] if run is None else [run[0], (x, z)]
                    d = p[2] + (q[2] - p[2]) * t
                    run_depth = d if run_depth is None else min(run_depth, d)
                elif run is not None:
                    lines.append((run[0], run[1], body.name, max(run_depth, 0))); run = None; run_depth = None
            if run is not None:
                lines.append((run[0], run[1], body.name, max(run_depth, 0)))
    return {'cut': cut, 'ground': ground, 'lines': [l for l in lines if math.dist(l[0], l[1]) > res * .4],
            'above': above, 'window': (x0, x1, z0, z1), 'frame': frame, 'bodies': len(cut), 'view': view}


def _clip_line(p, q, x0, x1, z0, z1):
    """Liang-Barsky clipping to the drawing window; None if nothing is left."""
    dx, dz = q[0] - p[0], q[1] - p[1]
    t0, t1 = 0.0, 1.0
    for d, lo in ((-dx, p[0] - x0), (dx, x1 - p[0]), (-dz, p[1] - z0), (dz, z1 - p[1])):
        if abs(d) < 1e-12:
            if lo < 0:
                return None
            continue
        t = lo / d
        if d < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
        if t0 > t1:
            return None
    return (p[0] + dx * t0, p[1] + dz * t0), (p[0] + dx * t1, p[1] + dz * t1)


def clip_to_window(loop, x0, x1, z0, z1):
    """Sutherland-Hodgman clipping of a cut outline to the drawing window."""
    out = loop
    for axis, bound, keep_above in ((0, x0, True), (0, x1, False), (1, z0, True), (1, z1, False)):
        poly, out = out, []
        inside = lambda p: p[axis] >= bound if keep_above else p[axis] <= bound
        for i, p in enumerate(poly):
            q = poly[(i + 1) % len(poly)]
            if inside(p):
                out.append(p)
            if inside(p) != inside(q):
                t = (bound - p[axis]) / (q[axis] - p[axis])
                out.append((p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t))
        if not out:
            return []
    return out


def render(result, spec, fmt):
    """SVG text or PDF bytes. Paper millimetres: 1 model mm = 1/scale paper mm."""
    scale = spec.get('scale', 100)
    x0, x1, z0, z1 = result['window']
    labels = [label for z, label in spec.get('levels', []) if z0 <= z <= z1]
    margin = max(26, 12 + 1.55 * max((len(l) for l in labels), default=0))   # paper mm; room for the level labels
    title_h = 14
    caption = f"{spec.get('title') or 'Schnitt'}   M 1:{scale}"
    font = min(4.2, max(2.6, ((x1 - x0) / scale + margin) / (.6 * len(caption))))   # caption fitted to the drawing
    w = max((x1 - x0) / scale + 2 * margin, margin * 2 + .6 * font * len(caption))
    h = (z1 - z0) / scale + 2 * margin + title_h
    X = lambda x: margin + (x - x0) / scale
    Y = lambda z: margin + (z1 - z) / scale
    line_w = spec.get('line_width', .13)
    cut_w = spec.get('cut_line', 0)
    rules = [(r['name'].replace(' ', '_'), r) for r in spec.get('weights', [])]

    def weight(name, key, default):
        base = name.split('_(')[0]
        for prefix, rule in rules:
            if key in rule and (name.startswith(prefix) or base.startswith(prefix)):
                return rule[key]
        return default

    def fill_of(name):
        value = weight(name, 'fill', spec.get('cut_fill', 'black'))
        if value in (None, 'none', 'white'):
            return None                                        # white, but still hides what lies behind the cut
        if value == 'black':
            return '#000000'
        if not (isinstance(value, str) and len(value) == 7 and value[0] == '#' and all(c in '0123456789abcdefABCDEF' for c in value[1:])):
            raise ValueError('cut_fill must be "black", "none" or a colour like "#808080"')
        return value

    by_width = {}                                              # paper mm -> clipped edge lines
    for p, q, name, *_ in result['lines']:
        c = _clip_line(p, q, x0, x1, z0, z1)
        if c:
            by_width.setdefault(round(weight(name, 'edge', line_w), 3), []).append(c)
    loops_out = []                                             # (loops, outline width)
    for name, loops in result['cut'].items():
        clipped_loops = [clip_to_window(loop, x0, x1, z0, z1) for loop in loops]
        clipped_loops = [lp for lp in clipped_loops if len(lp) >= 3]
        if clipped_loops:
            fill = fill_of(name)
            outline = weight(name, 'cut', cut_w)
            if fill != '#000000' and not outline:
                outline = .35                                  # without a black body the outline is what shows the cut
            loops_out.append(([[(X(x), Y(z)) for x, z in lp] for lp in clipped_loops], outline, fill))
    ground = []
    for _, loops in result['ground']:
        for loop in loops:
            for p, q in zip(loop, loop[1:] + loop[:1]):
                c = _clip_line(p, q, x0, x1, z0, z1)
                if c:
                    ground.append(((X(c[0][0]), Y(c[0][1])), (X(c[1][0]), Y(c[1][1]))))
    levels = [(z, label) for z, label in spec.get('levels', []) if z0 <= z <= z1]
    if fmt == 'svg':
        out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w:.2f}mm" height="{h:.2f}mm" viewBox="0 0 {w:.2f} {h:.2f}">',
               '<rect width="100%" height="100%" fill="white"/>']
        for z, label in levels:
            out.append(f'<line x1="{margin - 6:.2f}" x2="{margin + (x1 - x0) / scale:.2f}" y1="{Y(z):.2f}" y2="{Y(z):.2f}" '
                       f'stroke="#666" stroke-width=".08" stroke-dasharray="2 1.2"/>'
                       f'<text x="{margin - 7:.2f}" y="{Y(z) - .6:.2f}" font-family="Helvetica" font-size="2.6" text-anchor="end">{label}</text>')
        for width, group in sorted(by_width.items()):
            out.append(f'<g stroke="black" stroke-width="{width}" stroke-linecap="round" fill="none">')
            for p, q in group:
                out.append(f'<path d="M{X(p[0]):.2f} {Y(p[1]):.2f}L{X(q[0]):.2f} {Y(q[1]):.2f}"/>')
            out.append('</g>')
        if ground:
            d = ''.join(f'M{p[0]:.2f} {p[1]:.2f}L{q[0]:.2f} {q[1]:.2f}' for p, q in ground)
            out.append(f'<path d="{d}" fill="none" stroke="#555" stroke-width="{line_w * 1.6:.2f}" stroke-dasharray="3 1.5"/>')
        for body, outline, fill in loops_out:
            d = ''.join('M' + 'L'.join(f'{x:.2f} {y:.2f}' for x, y in loop) + 'Z' for loop in body)
            edge = f' stroke="#000" stroke-width="{outline}" stroke-linejoin="miter"' if outline else ''
            out.append(f'<path d="{d}" fill="{fill or "#ffffff"}" fill-rule="evenodd"{edge}/>')
        out.append(f'<text x="{margin}" y="{margin - 8:.2f}" font-family="Helvetica" font-size="{font:.2f}" font-weight="bold">{caption}</text>')
        out.append('</svg>')
        return '\n'.join(out)
    # PDF: points, origin bottom left
    k = 72 / 25.4
    ops = ['0 g 0 G']
    py = lambda y: (h - y) * k
    for width, group in sorted(by_width.items()):
        ops.append(f'{width * k:.3f} w 1 J')
        for p, q in group:
            ops.append(f'{X(p[0]) * k:.2f} {py(Y(p[1])):.2f} m {X(q[0]) * k:.2f} {py(Y(q[1])):.2f} l S')
    ops.append('.33 G %.3f w' % (line_w * 1.6 * k))
    ops.append('[3 2] 0 d')
    for p, q in ground:
        ops.append(f'{p[0] * k:.2f} {py(p[1]):.2f} m {q[0] * k:.2f} {py(q[1]):.2f} l S')
    ops.append('[] 0 d')
    ops.append('0 G .4 G [2 2] 0 d .2 w')
    for z, label in levels:
        ops.append(f'{(margin - 6) * k:.2f} {py(Y(z)):.2f} m {(margin + (x1 - x0) / scale) * k:.2f} {py(Y(z)):.2f} l S')
    ops.append('[] 0 d 0 g 0 G')
    for body, outline, fill in loops_out:
        for loop in body:
            ops.append(' '.join(f'{x * k:.2f} {py(y):.2f} {"m" if i == 0 else "l"}' for i, (x, y) in enumerate(loop)) + ' h')
        rgb = '1 1 1' if fill is None else ' '.join(f'{int(fill[i:i + 2], 16) / 255:.3f}' for i in (1, 3, 5))
        ops.append(f'{rgb} rg 0 0 0 RG {outline * k:.3f} w 0 j ' + ('B*' if outline else 'f*'))
    ops.append('0 g 0 G')                                       # the fill colour of the last cut must not colour the text
    esc = lambda s: s.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
    ops.append(f'BT /F1 {font * k:.1f} Tf {margin * k:.1f} {py(margin - 8):.1f} Td ({esc(caption)}) Tj ET')
    for z, label in levels:
        ops.append(f'BT /F1 7 Tf {(margin - 7) * k - 3.7 * len(label):.1f} {py(Y(z)) + 1.5:.1f} Td ({esc(label)}) Tj ET')
    stream = zlib.compress('\n'.join(ops).encode('latin-1', 'replace'))
    objs = [b'<</Type/Catalog/Pages 2 0 R>>', b'<</Type/Pages/Kids[3 0 R]/Count 1>>',
            b'<</Type/Page/Parent 2 0 R/MediaBox[0 0 %.2f %.2f]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>' % (w * k, h * k),
            b'<</Filter/FlateDecode/Length %d>>\nstream\n' % len(stream) + stream + b'\nendstream',
            b'<</Type/Font/Subtype/Type1/BaseFont/Helvetica-Bold/Encoding/WinAnsiEncoding>>']
    pdf = bytearray(b'%PDF-1.4\n')
    offsets = []
    for n, body in enumerate(objs, 1):
        offsets.append(len(pdf))
        pdf += b'%d 0 obj\n' % n + body + b'\nendobj\n'
    xref = len(pdf)
    pdf += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objs) + 1)
    for o in offsets:
        pdf += b'%010d 00000 n \n' % o
    pdf += b'trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n' % (len(objs) + 1, xref)
    return bytes(pdf)


def black_area(result, scale=1):
    """Total area of the black cut surfaces (holes subtracted), for tests."""
    total = 0.0
    for loops in result['cut'].values():
        for loop in loops:
            a = sum(p[0] * q[1] - q[0] * p[1] for p, q in zip(loop, loop[1:] + loop[:1])) / 2
            total += abs(a)
    return total


def write(result, spec, path):
    path = Path(path).expanduser()
    if not path.is_absolute() or path.suffix.lower() not in ('.svg', '.pdf'):
        raise ValueError('Give an absolute path ending in .svg or .pdf')
    if not path.parent.is_dir():
        raise ValueError(f'Folder does not exist: {path.parent}')
    if path.exists() and not spec.get('overwrite'):
        raise ValueError(f'{path.name} exists; pass overwrite=true')
    data = render(result, spec, path.suffix.lower()[1:])
    if isinstance(data, str):
        data = data.encode()
    path.write_bytes(data)
    return len(data)


# ---------------------------------------------------------------- tools

def _specs(specs):
    if not isinstance(specs, list) or not specs or len(specs) > 60:
        raise ValueError('Give 1-60 section specs')
    for s in specs:
        if not isinstance(s.get('path'), str) or 'at' not in s:
            raise ValueError('Every spec needs path and at')
    return specs


def native_section_drawings(specs: list, mesh_path: str | None = None) -> dict:
    """Cut the visible model along several planes and write drawings with the cut surfaces filled 100 % black.

    One mesh export is shared by all specs (or pass mesh_path of an earlier OBJ export). Spec keys:
    path (absolute, .pdf or .svg), at (mm, the cut position in the grid), along ("u" or "v": the axis drawn left to
    right; the plane is perpendicular to the other one), look (1 or -1: viewing direction), rotate_z (grid angle,
    default 45), include / exclude (name prefixes; spaces count as underscores), scale (default 100), window
    [x0, x1, z0, z1] in mm, depth (mm behind the plane to draw), context ("line" draws land and water as lines,
    "none" omits them), levels [[z_mm, "label"]...], title, overwrite, line_width (edges behind, paper mm, default .13),
    cut_line (outline around every cut surface in paper mm, default 0), cut_fill ("black" by default, "none" for a white
    cut surface with only an outline of 0.35 mm unless cut_line says otherwise, or a colour such as "#808080"),
    weights [{"name": prefix, "cut": mm, "edge": mm, "fill": "black" | "none" | "#rrggbb"}]
    to give single object types other thicknesses (first matching rule wins; thicker outlines make small, dense members read heavier). Beware: visible bodies only; hidden ones are not drawn."""
    specs = _specs(specs)
    folder = Path(tempfile.mkdtemp(prefix='sections-'))
    try:
        target = Path(mesh_path) if mesh_path else folder / 'model.obj'
        if not mesh_path:
            core.native_export('obj', str(target), True)
        verts, faces = parse_obj(target.read_text(errors='replace'))
        done = []
        for spec in specs:
            spec = dict(spec)
            for key in ('include', 'exclude'):
                if key in spec:
                    spec[key] = [p.replace(' ', '_') for p in spec[key]]
            result = build_section(verts, faces, spec)
            size = write(result, spec, spec['path'])
            done.append({'path': spec['path'], 'bodies_cut': result['bodies'], 'edge_lines': len(result['lines']), 'bytes': size})
        return {'completed': True, 'drawings': done}
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def native_section_drawing(path: str, at: float, along: str = 'u', look: int = 1, rotate_z: float = 45,
                           include: list[str] | None = None, exclude: list[str] | None = None, scale: int = 100,
                           window: list[float] | None = None, depth: float | None = None, context: str = 'line',
                           levels: list | None = None, title: str | None = None, overwrite: bool = False,
                           line_width: float | None = None, cut_line: float | None = None,
                           weights: list | None = None, cut_fill: str | None = None) -> dict:
    """One section drawing with the cut surfaces filled 100 % black; see native_section_drawings for the details."""
    spec = {'path': path, 'at': at, 'along': along, 'look': look, 'rotate_z': rotate_z, 'scale': scale,
            'context': context, 'overwrite': overwrite}
    for key, value in (('include', include), ('exclude', exclude), ('window', window), ('depth', depth),
                       ('levels', levels), ('title', title), ('line_width', line_width), ('cut_line', cut_line),
                       ('weights', weights), ('cut_fill', cut_fill)):
        if value is not None:
            spec[key] = value
    return native_section_drawings([spec])


def register(module):
    global core
    core = module
    for function in (native_section_drawing, native_section_drawings):
        core.server.tool()(function)
        setattr(core, function.__name__, function)

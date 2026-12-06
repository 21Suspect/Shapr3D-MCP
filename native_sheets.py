"""Architectural drawing sheets from a mesh export: plans, sections and elevations.

The geometry (cuts, hidden lines) comes from native_section. This module adds what makes a drawing read
like an architect's sheet: material hatching chosen from body names, line weights that fall off with depth,
a title block with scale bar and north arrow, and a multi-page PDF or one SVG per sheet.

Everything is drawn into a small list of primitives in paper millimetres (the "items"), so the PDF and the
SVG writers stay short and the layout code does not care about the output format.
"""
import math
import re
import shutil
import tempfile
import zlib
from pathlib import Path

import native_section as S

PAPER = {'A4': (297, 210), 'A3': (420, 297), 'A2': (594, 420), 'A1': (841, 594)}
SCALES = [1, 2, 5, 10, 20, 25, 50, 75, 100, 125, 150, 200, 250, 500, 750, 1000, 1500, 2000, 5000]
BAR_LENGTHS = [.01, .02, .05, .1, .2, .25, .5, 1, 2, 2.5, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000]  # metres
TITLE_BLOCK = 32          # paper mm from the bottom edge to the rule above the title block
MARGIN = 12

# (pattern on the lower-cased body name, style). First match wins; user rules come before these.
MATERIALS = [
    (r'^(land|erde|earth|ground|gelaende|gelände|terrain)', {'hatch': 'weave'}),
    (r'^(wasser|water)', {'hatch': 'water'}),
    (r'beton|concrete|fundament|bodenplatte|estrich|sockel', {'hatch': 'concrete'}),
    (r'ziegel|brick|klinker|mauerwerk|backstein', {'hatch': 'brick'}),
    (r'stahl|steel|edelstahl|alu|metal|blech|bolzen|schraube', {'hatch': 'solid'}),
    (r'glas|glass|fenster|verglasung|scheibe', {'hatch': 'none', 'fill': '#e8e8e8'}),
    (r'daemm|dämm|insul|wolle', {'hatch': 'insulation'}),
    (r'kies|gravel|schotter', {'hatch': 'gravel'}),
    (r'holz|timber|wood|sparren|pfosten|balken|diele|bohle|brett|schalung|lattung|holm|strebe|traeger|träger'
     r'|kreuzholm|pfahl|stuetze|stütze|riegel|pfette|latte|kantholz|bsh|sparr|steg|rahmen|tuer|tür|boden',
     {'hatch': 'timber'}),
]


# ---------------------------------------------------------------- polygon helpers (paper or model units)

def inside(point, loops):
    """Even-odd test against several loops."""
    x, y = point
    hit = False
    for loop in loops:
        for a, b in zip(loop, loop[1:] + loop[:1]):
            if (a[1] > y) != (b[1] > y) and x < a[0] + (y - a[1]) / (b[1] - a[1]) * (b[0] - a[0]):
                hit = not hit
    return hit


def clip_segment(p, q, loops):
    """The parts of the segment p-q that lie inside the loops (even-odd)."""
    d = (q[0] - p[0], q[1] - p[1])
    cuts = [0.0, 1.0]
    for loop in loops:
        for a, b in zip(loop, loop[1:] + loop[:1]):
            e = (b[0] - a[0], b[1] - a[1])
            den = d[0] * e[1] - d[1] * e[0]
            if abs(den) < 1e-12:
                continue
            t = ((a[0] - p[0]) * e[1] - (a[1] - p[1]) * e[0]) / den
            u = ((a[0] - p[0]) * d[1] - (a[1] - p[1]) * d[0]) / den
            if 0 < t < 1 and 0 <= u < 1:
                cuts.append(t)
    cuts.sort()
    out = []
    for t0, t1 in zip(cuts, cuts[1:]):
        if t1 - t0 < 1e-9:
            continue
        m = (t0 + t1) / 2
        if inside((p[0] + d[0] * m, p[1] + d[1] * m), loops):
            piece = ((p[0] + d[0] * t0, p[1] + d[1] * t0), (p[0] + d[0] * t1, p[1] + d[1] * t1))
            if out and math.dist(out[-1][1], piece[0]) < 1e-6:
                out[-1] = (out[-1][0], piece[1])
            else:
                out.append(piece)
    return out


def area(loop):
    return sum(p[0] * q[1] - q[0] * p[1] for p, q in zip(loop, loop[1:] + loop[:1])) / 2


def simplify(loop, tol=.02):
    """Drop vertices that lie on the line between their neighbours."""
    out = list(loop)
    changed = True
    while changed and len(out) > 3:
        changed = False
        for i in range(len(out)):
            a, b, c = out[i - 1], out[i], out[(i + 1) % len(out)]
            length = math.dist(a, c)
            if length < 1e-9 or abs((c[0] - a[0]) * (a[1] - b[1]) - (a[0] - b[0]) * (c[1] - a[1])) / length < tol:
                del out[i]
                changed = True
                break
    return out


def rectangle_of(loop, tolerance=12):
    """The four corners if the loop is (nearly) a rectangle, else None."""
    pts = simplify(loop, .05)
    if len(pts) != 4:
        return None
    for i in range(4):
        a, b, c = pts[i - 1], pts[i], pts[(i + 1) % 4]
        u, v = (a[0] - b[0], a[1] - b[1]), (c[0] - b[0], c[1] - b[1])
        n = math.hypot(*u) * math.hypot(*v)
        if n < 1e-9 or abs(math.degrees(math.acos(max(-1, min(1, (u[0] * v[0] + u[1] * v[1]) / n)))) - 90) > tolerance:
            return None
    return pts


def groups_with_holes(loops):
    """[(outer, [holes])]: a loop inside an odd number of others is a hole."""
    boxes = [(min(p[0] for p in l), min(p[1] for p in l), max(p[0] for p in l), max(p[1] for p in l)) for l in loops]
    parent = []
    for i, loop in enumerate(loops):
        depth_in = []
        for j, other in enumerate(loops):
            if i != j and boxes[j][0] <= boxes[i][0] and boxes[j][1] <= boxes[i][1] and boxes[j][2] >= boxes[i][2] \
                    and boxes[j][3] >= boxes[i][3] and abs(area(other)) > abs(area(loop)) and inside(loop[0], [other]):
                depth_in.append(j)
        parent.append(depth_in)
    out = []
    for i, loop in enumerate(loops):
        if len(parent[i]) % 2 == 0:
            holes = [loops[j] for j in range(len(loops)) if len(parent[j]) == len(parent[i]) + 1 and i in parent[j]]
            out.append((loop, holes))
    return out


# ---------------------------------------------------------------- hatching (all in paper mm)

def _lines_at(angle, spacing, box, offset=0.0):
    """Long parallel segments across the box, as ((x, y), (x, y))."""
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    r = math.hypot(box[2] - box[0], box[3] - box[1]) / 2 + spacing
    d = (math.cos(math.radians(angle)), math.sin(math.radians(angle)))
    n = (-d[1], d[0])
    count = int(2 * r / spacing) + 1
    base = -((count // 2) * spacing) + offset
    return [((cx + n[0] * (base + k * spacing) - d[0] * r, cy + n[1] * (base + k * spacing) - d[1] * r),
             (cx + n[0] * (base + k * spacing) + d[0] * r, cy + n[1] * (base + k * spacing) + d[1] * r))
            for k in range(count)]


def hatch_segments(pattern, loops, seed=0):
    """Hatch strokes for one region (outer loop plus holes) in paper mm: [(p, q, width, dash)]."""
    flat = [p for l in loops for p in l]
    box = (min(p[0] for p in flat), min(p[1] for p in flat), max(p[0] for p in flat), max(p[1] for p in flat))
    w, h = box[2] - box[0], box[3] - box[1]
    out = []

    def add(p, q, width=.09, dash=None):
        for a, b in clip_segment(p, q, loops):
            a, b = [(min(max(x, box[0]), box[2]), min(max(y, box[1]), box[3])) for x, y in (a, b)]
            if a != b:
                out.append((a, b, width, dash))

    def dots(spacing, size, width):
        count = max(1, int(w / spacing) + 1) * max(1, int(h / spacing) + 1)
        if count > 8000:
            spacing *= math.sqrt(count / 8000)
        k = 0
        y = box[1] + spacing / 2
        while y < box[3]:
            x = box[0] + spacing / 2
            while x < box[2]:
                k += 1
                jx = ((k * 7919 + seed) % 100) / 100 - .5
                jy = ((k * 104729 + seed) % 100) / 100 - .5
                px, py = x + jx * spacing * .8, y + jy * spacing * .8
                if inside((px, py), loops):
                    ang = ((k * 31 + seed) % 180)
                    dx, dy = math.cos(math.radians(ang)) * size / 2, math.sin(math.radians(ang)) * size / 2
                    out.append(((px - dx, py - dy), (px + dx, py + dy), width, None))
                x += spacing
            y += spacing

    if pattern == 'diag':
        for p, q in _lines_at(45, 1.1, box):
            add(p, q)
    elif pattern == 'cross':
        for p, q in _lines_at(45, 1.4, box) + _lines_at(-45, 1.4, box):
            add(p, q)
    elif pattern == 'insulation':
        for p, q in _lines_at(45, 1.8, box) + _lines_at(-45, 1.8, box):
            add(p, q, .07)
    elif pattern == 'brick':
        row = 1.1
        y, n = box[1], 0
        while y <= box[3] + row:
            add((box[0] - 1, y), (box[2] + 1, y))
            x = box[0] + (2.2 if n % 2 else 0) - 2.2
            while x <= box[2] + 2.2:
                add((x, y), (x, y + row))
                x += 4.4
            y += row
            n += 1
    elif pattern == 'concrete':
        dots(1.5, .45, .16)
        dots(2.6, .0, .3)
    elif pattern == 'gravel':
        dots(1.2, .8, .12)
    elif pattern == 'water':
        y = box[1] + .8
        while y < box[3]:
            add((box[0] - 1, y), (box[2] + 1, y), .09, (2.2, 1.2))
            y += 1.5
    elif pattern == 'weave':
        tile, bars = 6.0, 5
        i = 0
        x = box[0] - (box[0] % tile)
        while x < box[2]:
            j = 0
            y = box[1] - (box[1] % tile)
            while y < box[3]:
                horizontal = (i + j) % 2 == 0
                for b in range(bars):
                    off = (b + .5) * tile / bars
                    if horizontal:
                        add((x, y + off), (x + tile, y + off))
                    else:
                        add((x + off, y), (x + off, y + tile))
                y += tile
                j += 1
            x += tile
            i += 1
    elif pattern == 'timber':
        # Cut timber: a box with crossed diagonals; anything else gets a sparse diagonal.
        if len(loops) == 1 and (corners := rectangle_of(loops[0])) is not None and min(w, h) > .6:
            add(corners[0], corners[2], .1)
            add(corners[1], corners[3], .1)
        else:
            for p, q in _lines_at(45, 1.6, box):
                add(p, q, .08)
    return out


# ---------------------------------------------------------------- styles

def style_of(name, materials, preset):
    base = name.split('_(')[0]
    for rule in materials or []:
        prefix = rule.get('name', '').replace(' ', '_')
        if prefix and (name.startswith(prefix) or base.startswith(prefix)):
            return {**rule, 'hatch': rule.get('hatch', 'none')}
    lower = base.lower()
    chosen = {'hatch': 'diag'}
    for pattern, style in MATERIALS:
        if re.search(pattern, lower):
            chosen = dict(style)
            break
    if preset == 'poche' and not name.split('_(')[0].lower().startswith(('land', 'wasser')):
        chosen = {'hatch': 'solid'}
    return chosen


def _hex(value):
    return tuple(int(value[i:i + 2], 16) / 255 for i in (1, 3, 5))


# ---------------------------------------------------------------- one view as items

class Items(list):
    """Primitives in paper mm: ('L', points, width, dash, grey) ('P', loops, fill, outline) ('T', x, y, size, text, anchor, bold)
    ('C', x, y, r, width, fill)."""

    def line(self, pts, width, dash=None, grey=0):
        self.append(('L', pts, width, dash, grey))

    def poly(self, loops, fill, outline=0):
        self.append(('P', loops, fill, outline))

    def text(self, x, y, size, text, anchor='l', bold=False):
        self.append(('T', x, y, size, text, anchor, bold))

    def circle(self, x, y, r, width, fill=None):
        self.append(('C', x, y, r, width, fill))


def view_items(result, spec, ox, oy, scale, materials, preset):
    """Draw one built view with its window's top-left corner at paper (ox, oy)."""
    x0, x1, z0, z1 = result['window']
    X = lambda x: ox + (x - x0) / scale
    Y = lambda z: oy + (z1 - z) / scale
    items = Items()
    ink = spec.get('line_width', .13)

    # visible edges, heavier the nearer they are to the cut plane or the viewer
    depths = [l[3] for l in result['lines'] if len(l) > 3]
    far = max(depths) if depths else 1
    cue = spec.get('depth_cue', (.1, .4))
    by_width = {}
    for p, q, name, *rest in result['lines']:
        c = S._clip_line(p, q, x0, x1, z0, z1)
        if not c:
            continue
        d = rest[0] / far if rest and far > 0 else 1
        width = (ink * 2.2 if d < cue[0] else ink * 1.5 if d < cue[1] else ink)
        for rule in spec.get('weights', []):
            if 'edge' in rule and name.startswith(rule['name'].replace(' ', '_')):
                width = rule['edge']
                break
        by_width.setdefault(round(width, 3), []).append(((X(c[0][0]), Y(c[0][1])), (X(c[1][0]), Y(c[1][1]))))
    for width, group in sorted(by_width.items()):
        for p, q in group:
            items.line([p, q], width)

    for p, q, name in result.get('above', []):
        c = S._clip_line(p, q, x0, x1, z0, z1)
        if c:
            items.line([(X(c[0][0]), Y(c[0][1])), (X(c[1][0]), Y(c[1][1]))], ink * .8, (1.6, 1.0), .15)

    def region(name, loops, ground=False):
        style = style_of(name, materials, preset)
        clipped = [S.clip_to_window(l, x0, x1, z0, z1) for l in loops]
        paper = [simplify([(X(x), Y(z)) for x, z in l]) for l in clipped if len(l) >= 3]
        paper = [l for l in paper if len(l) >= 3 and abs(area(l)) > 1e-4]
        if not paper:
            return
        hatch, fill = style.get('hatch', 'diag'), style.get('fill')
        outline = style.get('cut', spec.get('cut_line', .35 if not ground else .18))
        for k, (outer, holes) in enumerate(groups_with_holes(paper)):
            members = [outer] + holes
            if hatch == 'solid':
                items.poly(members, (0, 0, 0), 0)
                continue
            items.poly(members, _hex(fill) if fill else (1, 1, 1), outline)
            if hatch not in ('none', None):
                for p, q, width, dash in hatch_segments(hatch, members, seed=k * 13 + len(name)):
                    items.line([p, q], width, dash)
    for name, loops in result['cut'].items():
        region(name, loops)
    for name, loops in result['ground']:
        region(name, loops, ground=True)
        for loop in loops:                       # the top edge of the ground reads heavier
            top = max(q[1] for q in loop)
            for p, q in zip(loop, loop[1:] + loop[:1]):
                if abs(p[1] - top) < .5 and abs(q[1] - top) < .5:
                    c = S._clip_line(p, q, x0, x1, z0, z1)
                    if c:
                        items.line([(X(c[0][0]), Y(c[0][1])), (X(c[1][0]), Y(c[1][1]))], .5)
    if 'ground' in spec and isinstance(spec['ground'], (int, float)) and z0 <= spec['ground'] <= z1:
        items.line([(X(x0), Y(spec['ground'])), (X(x1), Y(spec['ground']))], .5)
    for z, label in spec.get('levels', []):
        if z0 <= z <= z1:
            items.line([(X(x0) - 6, Y(z)), (X(x1), Y(z))], .08, (2, 1.2), .35)
            items.text(X(x0) - 7, Y(z) - .6, 2.4, label, 'r')
    return items


# ---------------------------------------------------------------- the sheet

def nice_scale(width, height, avail_w, avail_h):
    for s in SCALES:
        if width / s <= avail_w and height / s <= avail_h:
            return s
    return SCALES[-1]


def scale_bar(items, x, y, scale, label_size=2.8):
    """0 ---- N m, as long as a round number of metres, at most about 55 paper mm."""
    chosen = BAR_LENGTHS[0]
    for metres in BAR_LENGTHS:
        if metres * 1000 / scale <= 55:
            chosen = metres
    length = chosen * 1000 / scale
    items.line([(x + 4, y), (x + 4 + length, y)], .25)
    items.line([(x + 4, y - 1.2), (x + 4, y + 1.2)], .25)
    items.line([(x + 4 + length, y - 1.2), (x + 4 + length, y + 1.2)], .25)
    items.text(x, y + 1, label_size, '0')
    items.text(x + 7 + length, y + 1, label_size, f'{chosen:g}')
    return length + 20


def north_arrow(items, x, y, degrees, r=8):
    items.circle(x, y, r, .25)
    a = math.radians(degrees)
    tip = (x + math.sin(a) * r * .95, y - math.cos(a) * r * .95)
    items.line([(x, y), tip], 1.0)
    items.text(x, y - r - 1.6, 2.4, 'N', 'c')


def sheet_frame(items, paper, project, title, scale, plan_rotation):
    w, h = PAPER[paper]
    rule = h - TITLE_BLOCK
    items.line([(MARGIN, rule), (w - MARGIN, rule)], .25)
    base = h - 11
    x = MARGIN
    for k, line in enumerate(project.get('institution', [])[:5]):
        items.text(x, rule + 7 + k * 3.2, 7 if k == 0 else 1.9, line, 'l', k == 0)
    bar = scale_bar(items, x + (28 if project.get('institution') else 0), base, scale)
    cx = x + (28 if project.get('institution') else 0) + bar + 14
    if plan_rotation is not None:
        north_arrow(items, cx + 6, base - 3, project.get('north', 0) + plan_rotation)
    items.text(w / 2, base - 1.5, 6.5, project.get('title', ''), 'c', True)
    sub = '   '.join(t for t in (project.get('subtitle', ''), title, f'1:{scale}') if t)
    items.text(w / 2, base + 4, 3.0, sub, 'c')
    for k, name in enumerate(project.get('authors', [])[:3]):
        items.text(w - MARGIN, base - 1.5 + k * 5, 3.0, name, 'r')


def compose(result, spec, paper, project, materials, preset):
    """One page of items for a built view."""
    w, h = PAPER[paper]
    x0, x1, z0, z1 = result['window']
    avail_w, avail_h = w - 2 * MARGIN - 8, h - TITLE_BLOCK - MARGIN - 10
    scale = spec.get('scale') or nice_scale(x1 - x0, z1 - z0, avail_w, avail_h)
    pw, ph = (x1 - x0) / scale, (z1 - z0) / scale
    ox, oy = MARGIN + (w - 2 * MARGIN - pw) / 2, MARGIN + 4 + (avail_h - ph) / 2
    items = view_items(result, spec, ox, oy, scale, materials, preset)
    plan = result.get('view') == 'plan'
    sheet_frame(items, paper, project, spec.get('title') or '', scale, spec.get('rotate_z', 0) if plan else None)
    return items, scale, (pw, ph)


# ---------------------------------------------------------------- writers

def _esc_pdf(text):
    return text.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')


def _width_of(text, size, bold):
    return len(text) * size * (.58 if bold else .53)


def pdf_page(items, w, h):
    k = 72 / 25.4
    py = lambda y: (h - y) * k
    ops = ['1 J 1 j']
    for item in items:
        kind = item[0]
        if kind == 'L':
            _, pts, width, dash, grey = item
            ops.append(f'{grey:.2f} G {width * k:.3f} w ' + (f'[{dash[0] * k:.2f} {dash[1] * k:.2f}] 0 d' if dash else '[] 0 d'))
            ops.append(' '.join(f'{x * k:.2f} {py(y):.2f} {"m" if i == 0 else "l"}' for i, (x, y) in enumerate(pts)) + ' S')
        elif kind == 'P':
            _, loops, fill, outline = item
            for loop in loops:
                ops.append(' '.join(f'{x * k:.2f} {py(y):.2f} {"m" if i == 0 else "l"}' for i, (x, y) in enumerate(loop)) + ' h')
            ops.append('[] 0 d ' + f'{fill[0]:.3f} {fill[1]:.3f} {fill[2]:.3f} rg 0 G {outline * k:.3f} w ' + ('B*' if outline else 'f*'))
        elif kind == 'C':
            _, x, y, r, width, fill = item
            c = .5523 * r
            pts = [(x + r, y), (x + r, y + c, x + c, y + r, x, y + r), (x - c, y + r, x - r, y + c, x - r, y),
                   (x - r, y - c, x - c, y - r, x, y - r), (x + c, y - r, x + r, y - c, x + r, y)]
            path = f'{pts[0][0] * k:.2f} {py(pts[0][1]):.2f} m ' + ' '.join(
                f'{b[0] * k:.2f} {py(b[1]):.2f} {b[2] * k:.2f} {py(b[3]):.2f} {b[4] * k:.2f} {py(b[5]):.2f} c' for b in pts[1:])
            ops.append(f'0 G [] 0 d {width * k:.3f} w {path} ' + ('S' if fill is None else 'B'))
        elif kind == 'T':
            _, x, y, size, text, anchor, bold = item
            wide = _width_of(text, size, bold)
            x -= wide / 2 if anchor == 'c' else wide if anchor == 'r' else 0
            ops.append(f'0 g BT /{"F2" if bold else "F1"} {size * k:.2f} Tf {x * k:.2f} {py(y):.2f} Td ({_esc_pdf(text)}) Tj ET')
    return '\n'.join(ops)


def pdf_document(pages):
    """pages: [(w, h, items)] -> bytes."""
    objs = [None, None]                                    # catalog, page tree (filled below)
    kids = []
    fonts = b'<</Font<</F1 3 0 R/F2 4 0 R>>>>'
    objs += [b'<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>',
             b'<</Type/Font/Subtype/Type1/BaseFont/Helvetica-Bold/Encoding/WinAnsiEncoding>>']
    k = 72 / 25.4
    for w, h, items in pages:
        stream = zlib.compress(pdf_page(items, w, h).encode('latin-1', 'replace'))
        content = len(objs) + 2
        kids.append(len(objs) + 1)
        objs.append(b'<</Type/Page/Parent 2 0 R/MediaBox[0 0 %.2f %.2f]/Contents %d 0 R/Resources%s>>' % (w * k, h * k, content, fonts))
        objs.append(b'<</Filter/FlateDecode/Length %d>>\nstream\n' % len(stream) + stream + b'\nendstream')
    objs[0] = b'<</Type/Catalog/Pages 2 0 R>>'
    objs[1] = b'<</Type/Pages/Kids[%s]/Count %d>>' % (' '.join(f'{n} 0 R' for n in kids).encode(), len(kids))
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


def svg_page(items, w, h):
    esc = lambda t: t.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}mm" height="{h}mm" viewBox="0 0 {w} {h}">',
           '<rect width="100%" height="100%" fill="white"/>',
           '<g stroke-linecap="round" stroke-linejoin="round">']
    for item in items:
        kind = item[0]
        if kind == 'L':
            _, pts, width, dash, grey = item
            d = 'M' + 'L'.join(f'{x:.2f} {y:.2f}' for x, y in pts)
            g = int(grey * 255)
            out.append(f'<path d="{d}" fill="none" stroke="rgb({g},{g},{g})" stroke-width="{width:.3f}"'
                       + (f' stroke-dasharray="{dash[0]} {dash[1]}"' if dash else '') + '/>')
        elif kind == 'P':
            _, loops, fill, outline = item
            d = ''.join('M' + 'L'.join(f'{x:.2f} {y:.2f}' for x, y in loop) + 'Z' for loop in loops)
            color = 'rgb(%d,%d,%d)' % tuple(round(c * 255) for c in fill)
            out.append(f'<path d="{d}" fill="{color}" fill-rule="evenodd"' + (f' stroke="#000" stroke-width="{outline}"' if outline else '') + '/>')
        elif kind == 'C':
            _, x, y, r, width, fill = item
            out.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="{r}" fill="{"none" if fill is None else "#000"}" stroke="#000" stroke-width="{width}"/>')
        elif kind == 'T':
            _, x, y, size, text, anchor, bold = item
            out.append(f'<text x="{x:.2f}" y="{y:.2f}" font-family="Helvetica, Arial, sans-serif" font-size="{size}" '
                       f'text-anchor="{ {"l": "start", "c": "middle", "r": "end"}[anchor] }"' + (' font-weight="bold"' if bold else '') + f'>{esc(text)}</text>')
    out += ['</g>', '</svg>']
    return '\n'.join(out)


# ---------------------------------------------------------------- tool

def native_drawing_sheets(path: str, sheets: list, project: dict | None = None, style: str = 'line', paper: str = 'A3',
                          materials: list | None = None, mesh_path: str | None = None, svg_folder: str | None = None,
                          overwrite: bool = False) -> dict:
    """Architectural drawing sheets (plans, sections, elevations) from the visible model: one PDF page per sheet.

    One mesh export is shared by all sheets (or pass mesh_path of an earlier OBJ export). Hatching, line weights, scale bar,
    north arrow and title block are added automatically; nothing has to be modelled for them.
    path: absolute .pdf. svg_folder: also write one editable SVG per sheet there (for Illustrator or InDesign).
    paper: A4, A3 (default), A2 or A1, landscape. style: "line" (outlines with material hatching, default) or "poche" (cuts black).
    project: {"title", "subtitle", "authors": [..], "institution": ["School", "line 2", ..], "north": degrees the grid's +y is
    turned from true north}.
    sheets, each: {"view": "plan" | "section" | "elevation", "title", "scale" (default: the largest standard scale that fits),
    "at" (plan: height of the cut in mm; section: position of the cut), "along" ("u"/"v", section and elevation: the axis drawn
    left to right), "look" (1/-1), "rotate_z" (grid angle; default 0 for plans, 45 otherwise), "include"/"exclude" (name prefixes),
    "window" [x0, x1, y0, y1] in mm (plan: grid u and v; section/elevation: along-axis and height), "above": [name prefixes]
    (plan: parts above the cut, dashed), "levels": [[z_mm, "label"]], "ground": z_mm (elevation: heavy ground line), "depth": mm,
    "context": "line"|"none", "weights": [{"name": prefix, "cut": mm, "edge": mm}]}.
    materials: [{"name": body-name prefix, "hatch": "timber"|"concrete"|"brick"|"solid"|"weave"|"water"|"gravel"|"insulation"|
    "diag"|"cross"|"none", "fill": "#rrggbb"}] to override the hatch that is guessed from the body name
    (Beton/Holz/Ziegel/Stahl/Glas/Land/Wasser ... in German or English). Only visible bodies are drawn."""
    target = Path(path).expanduser()
    if not target.is_absolute() or target.suffix.lower() != '.pdf':
        raise ValueError('Give an absolute path ending in .pdf')
    if not target.parent.is_dir():
        raise ValueError(f'Folder does not exist: {target.parent}')
    if target.exists() and not overwrite:
        raise ValueError(f'{target.name} exists; pass overwrite=true')
    if paper not in PAPER or style not in ('line', 'poche'):
        raise ValueError('paper is A4, A3, A2 or A1; style is "line" or "poche"')
    if not isinstance(sheets, list) or not 1 <= len(sheets) <= 60:
        raise ValueError('Give 1-60 sheets')
    for sheet in sheets:
        if sheet.get('view', 'section') not in ('plan', 'section', 'elevation'):
            raise ValueError('view is "plan", "section" or "elevation"')
    project = project or {}
    folder = Path(tempfile.mkdtemp(prefix='sheets-'))
    try:
        source = Path(mesh_path) if mesh_path else folder / 'model.obj'
        if not mesh_path:
            core.native_export('obj', str(source), True)
        verts, faces = S.parse_obj(source.read_text(errors='replace'))
        pages, report = [], []
        for number, sheet in enumerate(sheets, 1):
            spec = dict(sheet)
            for key in ('include', 'exclude', 'above'):
                if key in spec:
                    spec[key] = [p.replace(' ', '_') for p in spec[key]]
            result = S.build_section(verts, faces, spec)
            items, scale, size = compose(result, spec, paper, project, materials, style)
            pages.append((*PAPER[paper], items))
            report.append({'sheet': number, 'view': result['view'], 'title': spec.get('title'), 'scale': f'1:{scale}',
                           'bodies_cut': result['bodies'], 'edge_lines': len(result['lines']), 'items': len(items)})
        target.write_bytes(pdf_document(pages))
        if svg_folder:
            out = Path(svg_folder).expanduser()
            if not out.is_absolute() or not out.is_dir():
                raise ValueError('svg_folder must be an existing absolute folder')
            for number, (w, h, items) in enumerate(pages, 1):
                (out / f'{target.stem}_{number:02d}.svg').write_text(svg_page(items, w, h))
        return {'completed': True, 'pdf': str(target), 'bytes': target.stat().st_size, 'sheets': report}
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def register(module):
    global core
    core = module
    core.server.tool()(native_drawing_sheets)
    setattr(core, 'native_drawing_sheets', native_drawing_sheets)

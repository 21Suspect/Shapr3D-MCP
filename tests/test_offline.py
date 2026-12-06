"""Tests that need no Shapr3D: script language, face/edge description, restore signature, tool registry."""
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import native_script
import native_topology as topology


def run(code, tools=None):
    interpreter = native_script.Interpreter(tools or {}, native_script.HELPERS)
    return interpreter, interpreter.run(code)


class ScriptTests(unittest.TestCase):
    def test_variables_loops_and_tool_calls(self):
        made = []
        code = '''
w = 40
for i in range(3):
    extrude(i * w / 2, depth=5)
xs = [x * 2 for x in range(4) if x]
print(f"made {len(xs)} at {w:.1f}")
'''
        interpreter, variables = run(code, {'extrude': lambda x, depth: made.append((x, depth))})
        self.assertEqual(made, [(0, 5), (20, 5), (40, 5)])
        self.assertEqual(variables['xs'], [2, 4, 6])
        self.assertEqual(interpreter.log, ['made 3 at 40.0'])

    def test_nested_comprehension(self):
        _, variables = run('p = [(x, y) for x in [1, 2] for y in [3, 4]]')
        self.assertEqual(variables['p'], [(1, 3), (1, 4), (2, 3), (2, 4)])

    def test_escapes_are_rejected(self):
        for code in ('import os', '__import__("os")', 'x = ().__class__', 'open("f")',
                     'def f(): pass', 'while True: pass', 'f = lambda: 1', 'x = "{0}".format(1)',
                     'eval("1")', 'range = 3', 'x = f"{1:999999999}"', 'del x', 'with a: pass'):
            with self.subTest(code=code), self.assertRaises(native_script.ScriptError):
                run(code)

    def test_runaway_values_are_stopped(self):
        for code in ('x = 10 ** 10000', 'x = "a" * 10**9', 'x = range(10**9)',
                     'x = 9999999\nfor i in range(30):\n    x = x * x',
                     'for i in range(1000):\n    for j in range(1000):\n        pass',
                     'x = "%999999999d" % 1'):
            with self.subTest(code=code), self.assertRaises(native_script.ScriptError):
                run(code)

    def test_nothing_runs_when_the_script_is_invalid(self):
        made = []
        with self.assertRaises(native_script.ScriptError):
            run('make()\nimport os', {'make': lambda: made.append(1)})
        self.assertEqual(made, [])

    def test_tool_failure_reports_the_line(self):
        def boom():
            raise RuntimeError('refused')
        with self.assertRaises(native_script.ScriptError) as caught:
            run('a = 1\nboom()', {'boom': boom})
        self.assertEqual(caught.exception.line, 2)

    def test_helpers_make_closed_profiles(self):
        self.assertEqual(len(native_script.rectangle(0, 0, 10, 4)), 4)
        self.assertEqual(native_script.polygon([[0, 0], [1, 0], [0, 1]])[-1]['x2'], 0)


def box_rows():
    """Hits for a 40 x 20 x 5 box: six faces and twelve edges."""
    low, high = (-20, -10, 0), (20, 10, 5)
    rows = []
    for axis in range(3):
        for side in (0, 1):
            points, normal = [], [0, 0, 0]
            normal[axis] = 1 if side else -1
            for a in (.2, .5, .8):
                for b in (.3, .7):
                    p = [0, 0, 0]
                    p[axis] = (low, high)[side][axis]
                    u, v = [i for i in range(3) if i != axis]
                    p[u] = low[u] + a * (high[u] - low[u])
                    p[v] = low[v] + b * (high[v] - low[v])
                    points.append(p)
            rows.append({'part_ref': f'F{axis}{side}', 'body_id': 'B', 'entity_type': 1, 'hits': 6,
                         'samples': [{'p': p} for p in points], 'normals': [normal] * 6})
    for axis in range(3):
        u, v = [i for i in range(3) if i != axis]
        for su in (0, 1):
            for sv in (0, 1):
                points = []
                for t in (.1, .5, .9):
                    p = [0, 0, 0]
                    p[axis] = low[axis] + t * (high[axis] - low[axis])
                    p[u], p[v] = (low, high)[su][u], (low, high)[sv][v]
                    points.append(p)
                rows.append({'part_ref': f'E{axis}{su}{sv}', 'body_id': 'B', 'entity_type': 0, 'hits': 3,
                             'samples': [{'p': p} for p in points], 'normals': []})
    return rows, list(low), list(high)


class TopologyTests(unittest.TestCase):
    def setUp(self):
        rows, self.low, self.high = box_rows()
        self.parts = topology.describe(rows, 0.5)

    def query(self, kind, **where):
        return topology.query(self.parts, kind, where, self.low, self.high, 0.5)

    def test_edge_queries(self):
        self.assertEqual(len(self.query('edge')), 12)
        self.assertEqual(len(self.query('edge', at='top')), 4)
        self.assertEqual(len(self.query('edge', parallel='z')), 4)
        self.assertEqual(len(self.query('edge', at=['top', 'front'])), 1)

    def test_face_queries(self):
        self.assertEqual([p['part_ref'] for p in self.query('face', facing='top')], ['F21'])
        self.assertEqual([p['part_ref'] for p in self.query('face', at='left')], ['F00'])
        self.assertEqual(self.query('face', near=[0, 0, 100])[0]['part_ref'], 'F21')

    def test_body_size_comes_from_face_boxes(self):
        rows = [{'entity_type': 1, 'box_m': [[-.003, -.003, 0], [.003, .003, 0]]},
                {'entity_type': 1, 'box_m': [[-.003, -.003, 0], [.003, .003, .01]]},
                {'entity_type': 0, 'box_m': [[-.004, -.004, -.001], [.004, .004, .001]]}]
        self.assertEqual(topology.face_box(rows), ([-3, -3, 0], [3, 3, 10]))

    def test_bad_conditions_are_errors(self):
        for where in ({'colour': 'red'}, {'at': 'middle'}, {'facing': 'top'}):
            with self.assertRaises(ValueError):
                topology.query(self.parts, 'edge', where, self.low, self.high, 0.5)

    def test_grids_cover_the_box_within_the_ray_budget(self):
        grids, radius = topology.ray_grids([-50, -50, 0], [50, 50, 100])
        self.assertEqual(len(grids), 30)
        self.assertLessEqual(sum(g['nu'] * g['nv'] for g in grids), 200000)
        self.assertTrue(0 < radius <= 1.5)


class FileTests(unittest.TestCase):
    def test_staging_copies_only_known_cad_files(self):
        import tempfile
        import native_mcp  # noqa: F401  (registers the file tools)
        import native_files
        with tempfile.TemporaryDirectory() as folder:
            original = native_files.EXCHANGE
            native_files.EXCHANGE = Path(folder) / 'exchange'
            try:
                good = Path(folder) / 'part.STEP'
                good.write_text('ISO-10303-21;')
                staged, unit_mm = native_files.stage(str(good))
                self.assertEqual(staged.read_text(), 'ISO-10303-21;')
                self.assertFalse(unit_mm)
                secret = Path(folder) / 'notes.txt'
                secret.write_text('x')
                link = Path(folder) / 'sneaky.stl'
                link.symlink_to(secret)
                for bad in (str(secret), str(link), 'relative.step', str(Path(folder) / 'missing.stl')):
                    with self.assertRaises(ValueError):
                        native_files.stage(bad)
            finally:
                native_files.EXCHANGE = original


    def test_export_destination_is_checked(self):
        import tempfile
        import native_mcp  # noqa: F401
        import native_files
        with tempfile.TemporaryDirectory() as folder:
            existing = Path(folder) / 'a.step'
            existing.write_text('x')
            self.assertEqual(native_files.destination(str(Path(folder) / 'b.STP'), ('.step', '.stp'), False).name, 'b.STP')
            self.assertEqual(native_files.destination(str(existing), ('.step',), True), existing)
            for bad in (str(existing), 'rel.step', str(Path(folder) / 'a.txt'), str(Path(folder) / 'no' / 'a.step')):
                with self.assertRaises(ValueError):
                    native_files.destination(bad, ('.step',), False)


class VariableTests(unittest.TestCase):
    def test_breaking_changes_are_detected(self):
        from native_variables import problems
        good = {'variables': {'w': {'value': 0.03}}, 'error': False, 'faults': 0, 'bodies': 1}
        self.assertEqual(problems(good, good), [])
        for broken in ({'variables': {'w': {'value': None}}}, {'error': True}, {'faults': 1}, {'bodies': 2}):
            self.assertEqual(len(problems(good, {**good, **broken})), 1, broken)


class ServerTests(unittest.TestCase):
    def test_tools_register_and_approval_is_not_scriptable(self):
        import native_mcp
        tools = {t.name: t for t in asyncio.run(native_mcp.server.list_tools())}
        for name in ('native_approve_project', 'native_scene', 'native_look', 'native_restore',
                     'native_find_parts', 'native_run_script', 'native_fillet_edges'):
            self.assertIn(name, tools)
        # wrapping for restore points must keep each tool's arguments
        self.assertIn('distance_mm', tools['native_extrude_profile'].inputSchema['properties'])
        self.assertIn('radius_mm', tools['native_fillet_edges'].inputSchema['properties'])
        scriptable = native_mcp.native_extras._script_tools()
        self.assertFalse({'approve_project', 'revoke_project', 'restore'} & set(scriptable))

    def test_restore_signature_ignores_volatile_ids(self):
        from native_extras import signature
        state = {'history': [{'name': 'Extrude', 'numeric_parameters': [{'label': 'd', 'evaluated_value': .005}], 'parameters': []}]}
        item = {'class': 'MTBodyItem', 'name': 'A', 'body_ids': ['1'], 'item_ref': '0:1',
                'bounding_box_m': {'minimum': [0, 0, 0], 'maximum': [1, 1, 1]}}
        other = dict(item, body_ids=['9'], item_ref='0:7')
        self.assertEqual(signature(state, [item], []), signature(state, [other], []))
        self.assertNotEqual(signature(state, [item], []), signature(state, [], []))




class BuildPlanTests(unittest.TestCase):
    def test_touching_parts_go_into_separate_extrudes(self):
        import native_build as b
        parts = b.expand([{'name': 'board', 'box': [0, 0, 0, 100, 1000, 20], 'repeat': {'count': 4, 'step': [100, 0, 0]}}])
        plan = b.batches(parts)
        self.assertEqual(len(parts), 4)
        self.assertEqual(sorted(len(group) for _, _, group in plan), [2, 2])

    def test_separate_parts_share_one_extrude(self):
        import native_build as b
        parts = b.expand([{'name': 'board', 'box': [0, 0, 0, 100, 1000, 20], 'repeat': {'count': 40, 'step': [106, 0, 0]}}])
        self.assertEqual(len(b.batches(parts)), 1)

    def test_sloped_profiles_and_rotated_frame(self):
        import native_build as b
        roof = {'name': 'rafter', 'profile': [[0, 0, 0], [1000, 0, 268], [1000, 0, 488], [0, 0, 220]], 'thickness': 60,
                'direction': [0, 1, 0]}
        parts = b.expand([roof], {'rotate_z': 90, 'origin': [10, 0, 0]})
        self.assertAlmostEqual(parts[0]['vector'][0], -60)
        low, high = b.bounds(b.corners(parts[0]))
        self.assertAlmostEqual(high[1], 1000)
        self.assertAlmostEqual(high[2], 488)
        # parallel sloped members 40 mm apart do not touch although their boxes do
        pair = b.expand([roof, {**roof, 'profile': [[p[0], 0, p[2] + 260] for p in roof['profile']]}])
        self.assertFalse(b.touching(pair[0], pair[1]))

    def test_cylinder_extent_circle_and_pick_points(self):
        import math, native_build as b, tempfile, pathlib
        flat = b.expand([{'name': 'peg', 'cylinder': {'center': [10, 20, 30], 'radius': 100, 'height': 50, 'axis': [1, 0, 0]},
                          'repeat': {'count': 2, 'step': [0, 500, 0]}}], {'rotate_z': 90})
        low, high = b.extent(flat[0])
        for got, want in zip(low + high, [-120, 10, -70, 80, 60, 130]):
            self.assertAlmostEqual(got, want)
        self.assertEqual(len(flat), 2)
        point = b.pick_points(flat[0], [0, 1, 0])[0]
        offset = math.dist(point, flat[0]['center'])
        self.assertTrue(20 < offset < 80)
        self.assertAlmostEqual(point[1], flat[0]['center'][1])        # stays in the circle's plane
        self.assertAlmostEqual(b.misfit([[-121, 9, -71], [81, 61, 131]], flat[0]), 6)
        self.assertIsNone(b.misfit([[-120, 10, -70], [80, 90, 130]], flat[0]))
        for axis in ([0, 0, 1], [1, 0, 0], [0, -1, 0], [1, 2, 3]):
            normal = b._unit(axis)
            x, y = b.circle_axes(normal)
            with tempfile.TemporaryDirectory() as folder:
                path = pathlib.Path(folder) / 'c.dxf'
                b.write_dxf([('a', {'center': [7, -8, 9], 'normal': normal, 'radius': 5})], path)
                lines = path.read_text().split('\n')
            body = lines[lines.index('CIRCLE') + 1:]
            values = {int(body[i]): body[i + 1] for i in range(0, 16, 2)}
            ocs = [float(values[c]) for c in (10, 20, 30)]
            world = [sum(ocs[i] * (x, y, normal)[i][k] for i in range(3)) for k in range(3)]
            for got, want in zip(world, [7, -8, 9]):
                self.assertAlmostEqual(got, want, places=5)

    def test_click_rays_stay_off_the_origin_axes(self):
        import native_build as b
        # a merlon centred on y=0 and a wall centred on x=0: their middles are in line with the Z axis
        merlon, wall = b.expand([{'name': 'm', 'box': [-74, -3, 34, -71, 3, 41]},
                                 {'name': 'w', 'box': [-56, 51, 0, 56, 59, 34]}])
        for prism, normal in ((merlon, [1, 0, 0]), (wall, [0, 1, 0])):
            middle = b.interior_point(prism['points'], normal)
            self.assertLess(b.axis_clearance(middle, normal), b.AXIS_CLEAR_MM)
            found = b.pick_points(prism, normal)
            self.assertGreaterEqual(b.axis_clearance(found[0], normal), b.AXIS_CLEAR_MM)
            self.assertTrue(all(b.inside(q, prism['points'], normal) for q in found))
        # a pin on the Z axis, too small to get clear: still offers its points, the farthest first
        pin = b.expand([{'name': 'p', 'cylinder': {'center': [0, 0, 5], 'radius': .5, 'height': 5}}])[0]
        distances = [b.axis_clearance(q, [0, 0, 1]) for q in b.pick_points(pin, [0, 0, 1])]
        self.assertEqual(distances, sorted(distances, reverse=True))
        self.assertAlmostEqual(b.axis_clearance([0, 5, 7], [1, 0, 0]), 5)

    def test_cylinders_that_touch_are_built_apart(self):
        import native_build as b
        peg = lambda x: {'name': 'p', 'cylinder': {'center': [x, 0, 0], 'radius': 50, 'height': 100}}
        self.assertEqual(len(b.batches(b.expand([peg(0), peg(300)]))), 1)
        self.assertEqual(len(b.batches(b.expand([peg(0), peg(100)]))), 2)
        for bad in ({'radius': 5, 'height': 5}, {'center': [0, 0, 0], 'radius': 0, 'height': 5},
                    {'center': [0, 0, 0], 'radius': 5, 'height': 5, 'sides': 24}):
            with self.assertRaises(ValueError):
                b.expand([{'name': 'x', 'cylinder': bad}])

    def test_bad_input_is_refused(self):
        import native_build as b
        with self.assertRaises(ValueError):
            b.expand([{'name': 'x', 'profile': [[100, 0, 1500], [100, 0, 1640], [460, 0, 2000], [320, 0, 2000]], 'thickness': 5}])
        for bad in ([{'name': 'x'}], [{'name': 'x', 'box': [0, 0, 0, 0, 1, 1]}],
                    [{'name': 'x', 'profile': [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 5]], 'thickness': 5}]):
            with self.assertRaises(ValueError):
                b.expand(bad)


class RestoreTests(unittest.TestCase):
    def restore(self, stuck, reachable=True):
        """Run native_restore against a pretend app whose history is a number of steps."""
        import contextlib
        from unittest import mock
        import native_extras as x
        app = {'steps': 3, 'stuck': stuck, 'unblocked': 0}

        def step(command_id, before):
            if command_id == 119:
                raise RuntimeError('Native command is currently unavailable')
            if not app['stuck'] and reachable:
                app['steps'] -= 1
            return app['steps']

        def unblock(current):
            app['unblocked'] += 1
            app['stuck'] = False

        core = mock.Mock(connection=lambda *a: contextlib.nullcontext())
        with mock.patch.multiple(x, core=core, _step=step, _unblock_undo=unblock, digest=lambda v: v,
                                 _active=lambda: {'project_id': 'p'}, _current_signature=lambda: app['steps'],
                                 _load_json=lambda path: {'p': [{'name': 'r', 'signature': 0}]}):
            return x.native_restore('r'), app

    def test_stuck_undo_is_unblocked(self):
        result, app = self.restore(stuck=True)
        self.assertEqual((result['undo_steps'], app['steps'], app['unblocked']), (3, 0, 1))
        result, app = self.restore(stuck=False)
        self.assertEqual((result['undo_steps'], app['unblocked']), (3, 0))

    def test_unreachable_point_reports_the_reason_not_the_redo_error(self):
        with self.assertRaisesRegex(RuntimeError, 'Undo no longer leads to this restore point'):
            self.restore(stuck=False, reachable=False)


class SectionTests(unittest.TestCase):
    CUBE = """g Wall
v 0 0 0
v 1 0 0
v 1 1 0
v 0 1 0
v 0 0 1
v 1 0 1
v 1 1 1
v 0 1 1
f 1 2 3 4
f 5 8 7 6
f 1 5 6 2
f 2 6 7 3
f 3 7 8 4
f 4 8 5 1
g Front
v 0 -1 0
v 1 -1 0
v 1 -0.5 0
v 0 -0.5 0
v 0 -1 1
v 1 -1 1
v 1 -0.5 1
v 0 -0.5 1
f 9 10 11 12
f 13 16 15 14
f 9 13 14 10
f 10 14 15 11
f 11 15 16 12
f 12 16 13 9
"""

    def test_cut_is_black_area_of_the_section(self):
        import native_section as s
        verts, faces = s.parse_obj(self.CUBE)
        r = s.build_section(verts, faces, {'at': 500, 'along': 'u', 'rotate_z': 0, 'look': 1, 'context': 'none'})
        self.assertAlmostEqual(s.black_area(r), 1000 * 1000, delta=10)
        self.assertEqual(r['bodies'], 1)

    def test_body_in_front_of_the_plane_is_not_drawn_and_hides_nothing(self):
        import native_section as s
        verts, faces = s.parse_obj(self.CUBE)
        # looking from the other side the front body is behind the plane and must not cut
        r = s.build_section(verts, faces, {'at': 500, 'along': 'u', 'rotate_z': 0, 'look': -1})
        self.assertAlmostEqual(s.black_area(r), 1000 * 1000, delta=10)
        self.assertTrue(r['lines'])

    def test_a_nearer_face_hides_what_is_behind_it(self):
        import native_section as s
        d = s.Depth(0, 1000, 0, 1000, 10)
        d.triangle((100, 100, 200), (900, 100, 200), (100, 900, 200))
        d.triangle((900, 100, 200), (900, 900, 200), (100, 900, 200))
        self.assertFalse(d.visible(500, 500, 700, 6))      # behind the plate
        self.assertTrue(d.visible(500, 500, 200, 6))       # on the plate itself
        self.assertTrue(d.visible(50, 50, 700, 6))         # next to the plate

    def test_pdf_and_svg_are_written(self):
        import native_section as s, tempfile, pathlib
        verts, faces = s.parse_obj(self.CUBE)
        spec = {'at': 500, 'along': 'v', 'rotate_z': 0, 'look': 1, 'scale': 50, 'title': 'Test'}
        r = s.build_section(verts, faces, spec)
        with tempfile.TemporaryDirectory() as d:
            for ext in ('svg', 'pdf'):
                n = s.write(r, spec, str(pathlib.Path(d) / f'x.{ext}'))
                self.assertGreater(n, 200)
            self.assertTrue((pathlib.Path(d) / 'x.pdf').read_bytes().startswith(b'%PDF'))
            self.assertIn('fill="#000000"', (pathlib.Path(d) / 'x.svg').read_text())




class SectionWeightTest(unittest.TestCase):
    def test_weights_change_outline_and_edge_widths(self):
        import native_section as s
        verts, faces = s.parse_obj(SectionTests.CUBE)
        spec = {'at': 500, 'along': 'u', 'rotate_z': 0, 'scale': 50, 'weights': [{'name': 'Wall', 'cut': .5, 'edge': .35}],
                'line_width': .1}
        svg = s.render(s.build_section(verts, faces, spec), spec, 'svg')
        self.assertIn('stroke-width="0.5"', svg)
        plain = s.render(s.build_section(verts, faces, {**spec, 'weights': []}), {**spec, 'weights': []}, 'svg')
        self.assertNotIn('stroke-width="0.5"', plain)
        import zlib
        pdf = s.render(s.build_section(verts, faces, spec), spec, 'pdf')
        body = pdf[pdf.index(b'stream\n') + 7:pdf.index(b'\nendstream')]
        self.assertIn(b'B*', zlib.decompress(body))


class SectionFillTest(unittest.TestCase):
    def test_fill_options(self):
        import native_section as s
        verts, faces = s.parse_obj(SectionTests.CUBE)
        base = {'at': 500, 'along': 'u', 'rotate_z': 0, 'scale': 50}
        black = s.render(s.build_section(verts, faces, base), base, 'svg')
        self.assertIn('fill="#000000"', black)
        none = {**base, 'cut_fill': 'none'}
        svg = s.render(s.build_section(verts, faces, none), none, 'svg')
        self.assertNotIn('fill="#000000"', svg)
        self.assertIn('fill="#ffffff"', svg)
        self.assertIn('stroke-width="0.35"', svg)             # an outline is added when nothing is filled
        import zlib
        pdf = s.render(s.build_section(verts, faces, none), none, 'pdf')
        text = zlib.decompress(pdf[pdf.index(b'stream\n') + 7:pdf.index(b'\nendstream')])
        self.assertTrue(text.split(b'BT')[0].rstrip().endswith(b'0 g 0 G'))      # text is black after white cuts
        mixed = {**base, 'weights': [{'name': 'Wall', 'fill': '#808080', 'cut': .2}]}
        self.assertIn('fill="#808080"', s.render(s.build_section(verts, faces, mixed), mixed, 'svg'))
        with self.assertRaises(ValueError):
            bad = {**base, 'cut_fill': 'red'}
            s.render(s.build_section(verts, faces, bad), bad, 'svg')


class SectionClipTest(unittest.TestCase):
    def test_cut_outlines_stay_inside_the_window(self):
        import native_section as s
        square = [(0, 0), (1000, 0), (1000, 1000), (0, 1000)]
        out = s.clip_to_window(square, 200, 600, 100, 900)
        self.assertEqual((min(p[0] for p in out), max(p[0] for p in out)), (200, 600))
        self.assertEqual((min(p[1] for p in out), max(p[1] for p in out)), (100, 900))
        self.assertEqual(s.clip_to_window(square, 2000, 3000, 0, 10), [])


class SectionHandednessTest(unittest.TestCase):
    def test_view_is_not_mirrored(self):
        import native_section as s
        # facing +v the right-hand side is +u; facing +u it is -v
        a = s.Frame(0, 'u', 0, 1); b = s.Frame(0, 'v', 0, 1)
        self.assertGreater(a.project((10, 0, 0))[0], a.project((0, 0, 0))[0])
        self.assertLess(b.project((0, 10, 0))[0], b.project((0, 0, 0))[0])
        c = s.Frame(0, 'v', 0, -1)
        self.assertGreater(c.project((0, 10, 0))[0], c.project((0, 0, 0))[0])


class ResponseTests(unittest.TestCase):
    def state(self, steps, bodies):
        history = [{'name': f'S{i}', 'parameters': [{'label': 'x', 'options': ['o'] * 500}],
                    'numeric_parameters': [{'label': 'd', 'evaluated_value': .005}]} for i in range(steps)]
        items = [{'class': 'MTBodyItem', 'name': f'B{i}', 'body_ids': [str(i)], 'item_ref': str(i)} for i in range(bodies)]
        return {'completed': True, 'history': history, 'items': items}

    def test_only_new_steps_and_bodies_are_returned(self):
        import json
        import native_responses as r
        full = self.state(200, 300)
        before = {'steps': {f'S{i}' for i in range(199)}, 'bodies': {str(i) for i in range(298)}}
        out = r.compact(full, before)
        self.assertEqual(out['new_steps'], [{'step': 'S199', 'values': {'d': .005}}])
        self.assertEqual([b['name'] for b in out['new_bodies']], ['B298', 'B299'])
        self.assertEqual((out['history_steps'], out['body_count']), (200, 300))
        self.assertLess(len(json.dumps(out)), 1000)

    def test_nested_state_and_unknown_before(self):
        import native_responses as r
        out = r.compact({'state': self.state(3, 2)}, {})
        self.assertEqual([s['step'] for s in out['state']['last_steps']], ['S2'])
        self.assertEqual(len(out['state']['bodies']), 2)

    def test_python_callers_keep_the_full_result(self):
        import native_responses as r
        server = r.CompactMCP('test')

        @server.tool()
        def native_probe(n: int = 3) -> dict:
            return self.state(n, 1)
        self.assertIn('history', native_probe())
        result = asyncio.run(server.call_tool('native_probe', {'n': 4}))
        text = str(result)
        self.assertIn('history_steps', text)
        self.assertNotIn('options', text)

    def test_transform_choices_are_listed_and_method_calls_explained(self):
        import native_mcp
        tools = {t.name: t for t in asyncio.run(native_mcp.server.list_tools())}
        self.assertEqual(tools['native_transform_bodies'].inputSchema['properties']['operation']['enum'],
                         ['translate', 'rotate'])
        self.assertIn('native_history', tools)
        with self.assertRaises(native_script.ScriptError) as caught:
            run('x = "a".upper()')
        self.assertIn('.upper()', str(caught.exception))


class SheetTests(unittest.TestCase):
    """Plans, elevations, hatching and the multi-page PDF, checked on the two-box test mesh."""
    SQUARE = [[(0, 0), (10, 0), (10, 10), (0, 10)]]

    def mesh(self):
        import native_section as s
        return s.parse_obj(SectionTests.CUBE)

    def test_hatch_strokes_stay_inside_the_region(self):
        import native_sheets as sh
        for pattern in ('timber', 'concrete', 'brick', 'weave', 'water', 'gravel', 'insulation', 'diag', 'cross'):
            strokes = sh.hatch_segments(pattern, self.SQUARE)
            self.assertTrue(strokes, pattern)
            for p, q, *_ in strokes:
                for x, y in (p, q):
                    self.assertTrue(-.25 <= x <= 10.25 and -.25 <= y <= 10.25, (pattern, p, q))

    def test_hatch_skips_holes(self):
        import native_sheets as sh
        loops = self.SQUARE + [[(3, 3), (7, 3), (7, 7), (3, 7)]]
        for p, q, *_ in sh.hatch_segments('diag', loops):
            mid = ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
            self.assertFalse(3.01 < mid[0] < 6.99 and 3.01 < mid[1] < 6.99, (p, q))

    def test_materials_are_guessed_from_german_and_english_names(self):
        import native_sheets as sh
        self.assertEqual(sh.style_of('Beton_Sockel', None, 'line')['hatch'], 'concrete')
        self.assertEqual(sh.style_of('Land_Ufer', None, 'line')['hatch'], 'weave')
        self.assertEqual(sh.style_of('Wasser', None, 'line')['hatch'], 'water')
        self.assertEqual(sh.style_of('Sparren_60x120', None, 'line')['hatch'], 'timber')
        self.assertEqual(sh.style_of('Beton_Sockel', None, 'poche')['hatch'], 'solid')
        rule = [{'name': 'Beton', 'hatch': 'gravel'}]
        self.assertEqual(sh.style_of('Beton_Sockel', rule, 'line')['hatch'], 'gravel')

    def test_plan_looks_down_and_elevation_needs_no_cut(self):
        import native_section as s
        verts, faces = self.mesh()
        plan = s.build_section(verts, faces, {'view': 'plan', 'at': 500, 'rotate_z': 0})
        self.assertEqual(plan['view'], 'plan')
        self.assertAlmostEqual(s.black_area(plan), 1500 * 1000, delta=10)
        elevation = s.build_section(verts, faces, {'view': 'elevation', 'along': 'u', 'rotate_z': 0, 'look': 1})
        self.assertEqual(elevation['bodies'], 0)
        self.assertTrue(elevation['lines'])

    def test_plan_above_parts_are_dashed(self):
        import native_section as s
        verts, faces = self.mesh()
        plan = s.build_section(verts, faces, {'view': 'plan', 'at': 5000, 'rotate_z': 0, 'above': ['Wall']})
        self.assertEqual(plan['bodies'], 0)

    def test_sheets_write_a_multi_page_pdf_and_svgs(self):
        import tempfile
        from pathlib import Path
        import native_mcp
        with tempfile.TemporaryDirectory() as folder:
            mesh = Path(folder) / 'm.obj'
            mesh.write_text(SectionTests.CUBE)
            pdf = Path(folder) / 'out.pdf'
            sheets = [{'view': 'plan', 'at': 500, 'title': 'Plan', 'rotate_z': 0},
                      {'view': 'section', 'at': 500, 'along': 'u', 'rotate_z': 0, 'title': 'Section'},
                      {'view': 'elevation', 'along': 'u', 'rotate_z': 0, 'title': 'Elevation'}]
            result = native_mcp.native_drawing_sheets(
                str(pdf), sheets, project={'title': 'T', 'authors': ['A']}, mesh_path=str(mesh), svg_folder=folder)
            data = pdf.read_bytes()
            self.assertTrue(data.startswith(b'%PDF'))
            self.assertEqual(data.count(b'/Type/Page/'), 3)
            self.assertEqual(len(result['sheets']), 3)
            self.assertEqual(len(list(Path(folder).glob('out_*.svg'))), 3)
            with self.assertRaises(ValueError):
                native_mcp.native_drawing_sheets(str(pdf), sheets, mesh_path=str(mesh))
            with self.assertRaises(ValueError):
                native_mcp.native_drawing_sheets(str(Path(folder) / 'x.png'), sheets, mesh_path=str(mesh))


if __name__ == '__main__':
    unittest.main()

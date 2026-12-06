"""Version-pinned experimental native Shapr3D commands over local stdio MCP."""
from contextlib import contextmanager
from pathlib import Path
import fcntl
import json
import math
import os
import plistlib
import subprocess
import sys
import time
from typing import Literal

import native_extras
import native_features
import native_files
import native_build
import native_responses
import native_section
import native_sheets
import native_variables as native_variable_tools
from native_client import LAB_ROOT, request

MODULE_VERSION = 77
server = native_responses.CompactMCP('Shapr3D Native Lab', instructions='Experimental native Shapr3D 26.180.0 build 11926 bridge. Operates on the project open in the isolated Native Lab app, once the user has allowed it (native_approve_project). Start with native_scene; use native_look to check shapes; prefer native_find_parts/native_fillet_edges over coordinates; To create more than a few solids, ALWAYS use native_build_parts with one list of boxes, prisms and cylinders (any direction, repeat, rotated frame): one call, no sketch-by-sketch work and no moving afterwards. Verify with native_check_geometry; remove or hide with native_delete_bodies and native_set_visibility instead of archiving into folders. native_run_script batches small edits; native_restore undoes to a restore point (it cannot reach far back in a long history). No UI input simulation. 2D profiles are imported as DXF curves; Shapr3D creates solids and native history. Other modeling commands are unsupported until individually tested. Edits answer with the new history steps and bodies only; native_history gives full step parameters. Never substitute external STEP solids or claim full tool coverage.')


def call(operation, **parameters):
    if operation=='module_distance':
        # Tool creation and native annotation focus complete asynchronously.
        wait_for(lambda s:bool(s.get('active_annotation_class')),timeout=5)
    result = request(operation, **parameters)
    if operation=='module_command' and parameters.get('command_id')==43:
        # Deselect has been refused once while the app was still busy; retry briefly.
        deadline=time.monotonic()+3
        while 'currently unavailable' in str(result.get('error','')) and time.monotonic()<deadline:
            time.sleep(.2)
            result = request(operation, **parameters)
    if 'error' in result:
        raise RuntimeError(result['error'])
    if operation=='module_finish' or (operation=='module_command' and parameters.get('command_id') in (220,228,223,224,274,236,243,266,227,269,263,258,270,233,229)):
        # Native tool switches have no completion callback. Allow their main-queue
        # state transition to settle before reading or editing the next parameter.
        time.sleep(.05)
    if operation=='module_command' and parameters.get('command_id')==43:
        deadline=time.monotonic()+5
        while call('geometry').get('has_selection'):
            if time.monotonic()>deadline:
                raise TimeoutError('Selection did not clear')
            time.sleep(.01)
    return result


def wait_for(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    interval=.01
    while time.monotonic() < deadline:
        state = call('module_inspect')
        if predicate(state):
            return state
        time.sleep(interval)
        interval=min(.1,interval*1.5)
    raise TimeoutError('Native completion could not be verified; inspect state before another mutation.')


@contextmanager
def connection(mutate=False, allow_missing_selection=False):
    LAB_ROOT.mkdir(mode=0o700, exist_ok=True)
    with open(LAB_ROOT/'mcp-operation.lock', 'a') as lock:
        deadline = time.monotonic()+10
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic()>deadline:
                    raise RuntimeError('Another native modeling operation is still running')
                time.sleep(.1)
        try:
            # Fail fast before queueing a request to a stopped app.
            process = subprocess.run(['pgrep','-f',str(LAB_ROOT/'Shapr3D Native Lab.app/Contents/MacOS/Shapr3D')], capture_output=True)
            if process.returncode:
                raise RuntimeError('Launch Shapr3D Native Lab, sign in, and open a project first.')
            for pid in process.stdout.decode().split():
                status=subprocess.run(['ps','-p',pid,'-o','stat='],capture_output=True,text=True).stdout.strip()
                if 'T' in status:
                    raise RuntimeError('The test app is stopped in the debugger; resolve the stop before sending commands.')
            parameters={'mutate':mutate, 'allow_missing_selection':allow_missing_selection}
            state=request('module_preflight',mutate=False)
            if state.get('error') in ('Unknown modeling module operation',
                                     'Operation is not enabled in this read-only prototype'):
                call('dev_load_module',version=MODULE_VERSION)
                state=call('module_preflight',**parameters)
            elif 'error' in state:
                raise RuntimeError(state['error'])
            elif state.get('module',0)<MODULE_VERSION:
                call('dev_load_module',version=MODULE_VERSION)
                state=call('module_preflight',**parameters)
            if mutate:
                state=call('module_preflight',**parameters)
                if 'error' in state:
                    raise RuntimeError(state['error'])
                if not state.get('can_mutate'):
                    raise RuntimeError('Open an approved project in Modeling.')
                if state.get('cleared_history_filter'):
                    time.sleep(.3)  # let the history list rebuild before it is read
                    state=call('module_inspect')
            yield state
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def cancel_tool():
    """Close a bridge-started tool after a failure, so the project is left usable."""
    try:
        call('module_cancel')
        wait_for(lambda s:s['project_session'].get('cancel_status',{}).get('pending') is False,timeout=5)
    except Exception:
        pass


def enter_distance(distance_mm):
    """Type a distance into the active tool and make sure it arrived."""
    call('module_distance',distance_mm=distance_mm)
    start=time.monotonic()
    def arrived(state):
        status=state['project_session'].get('distance_status',{})
        if status.get('pending') is False:
            if not status.get('callback_result'):
                raise RuntimeError('Shapr3D rejected the requested distance')
            return True
        # When the preview is a cut, the callback may never fire. Trust the field then.
        value=state.get('active_value')
        return time.monotonic()-start>1 and isinstance(value,(int,float)) and abs(value-distance_mm/1000)<1e-8
    wait_for(arrived,timeout=90)  # large projects take longer to preview


@server.tool()
def native_status() -> dict:
    """Read live state and selection of the approved project. The history is shortened; use native_history for its steps."""
    with connection(True) as state:
        return state


@server.tool()
@native_extras.restorable
def native_import_profile(name: str, entities: list[dict], z_mm: float=0) -> dict:
    """Import 2D curves into the authorized project. Entities: line{x1,y1,x2,y2}, circle{x,y,radius}, arc{x,y,radius,start_deg,end_deg}, each with kind. Millimeters. Solid creation is a separate native extrusion."""
    with connection(True) as before:
        call('module_profile',name=name,entities=entities,z_mm=z_mm)
        state=wait_for(lambda s: len(s['history'])>len(before['history']) and s.get('import_status',{}).get('callback_count',0)>=1)
        return {'completed':True,'history':state['history'],'bounding_box_m':state.get('bounding_box_m')}


@server.tool()
@native_extras.restorable
def native_extrude_profile(x_mm: float, y_mm: float, distance_mm: float, z_mm: float=0, result: str='new_body') -> dict:
    """Extrude a unique native sketch region. Result: new_body (default), union, subtract, or intersect. The result mode is explicitly applied through native history. Millimeters; Coordinates and nonzero distance up to ±200 m. No viewport clicks."""
    modes={'new_body':0,'union':1,'intersect':2,'subtract':3}
    if result not in modes:
        raise ValueError('Expected new_body, union, subtract, or intersect')
    if not all(math.isfinite(v) for v in (x_mm,y_mm,z_mm,distance_mm)) or not 0<abs(distance_mm)<=200000:
        raise ValueError('Invalid extrusion coordinates/distance')
    with connection(True) as before:
        call('module_command',command_id=43)
        before=call('module_inspect')
        pick_select(x_mm,y_mm,z_mm,'profile')
        call('module_command',command_id=220)
        try:
            enter_distance(distance_mm)
            call('module_finish')
        except Exception:
            cancel_tool()
            raise
        call('module_command',command_id=43)
        state=wait_for(lambda s:len(s['history'])>len(before['history']))
        new_steps=[s for s in state['history'] if s['name'] not in {p['name'] for p in before['history']}]
        if len(new_steps)!=1:
            raise RuntimeError('Extrusion completed but its new history step is ambiguous; inspect before editing the result mode')
        parameters=[p for p in new_steps[0]['parameters'] if p['type']==2 and p['label'] in ('Ergebnis','Result')]
        if len(parameters)!=1:
            raise RuntimeError('Extrusion completed but no unique result mode was found')
        state=set_history_choice(new_steps[0]['name'],parameters[0]['label'],modes[result])
        return {'completed':True,'result_mode':result,'history':state['history'],'bounding_box_m':state.get('bounding_box_m')}


@server.tool()
@native_extras.restorable
def native_edit_test_plate_height(distance_mm: float) -> dict:
    """Edit the verified two-step test plate's native extrusion dimension. Rejects other history structures."""
    with connection(True):
        call('module_history_value',distance_mm=distance_mm)
        state=wait_for(lambda s:s['project_session'].get('history_edit_status',{}).get('pending') is False)
        if state['project_session']['history_edit_status'].get('callback_status')!=0:
            raise RuntimeError('Native history edit failed')
        return state


@server.tool()
def native_command(action: str) -> dict:
    """Run an allowlisted native action: undo, redo, fit_view, clear_selection, isometric_view. Only the authorized project."""
    commands={'undo':277,'redo':119,'fit_view':292,'clear_selection':43,'isometric_view':89}
    if action not in commands:
        raise ValueError('Unsupported native action')
    with connection(True):
        call('module_command',command_id=commands[action])
        time.sleep(.25)
        return call('module_inspect')


@server.tool()
def native_history(step_name: str | None = None, last: int = 100) -> dict:
    """Read the history. Without step_name: the last steps with their values. With step_name: that step in full, including every parameter label and choice (for native_set_history_expression/choice)."""
    if not 1<=last<=2000:
        raise ValueError('last must be 1-2000')
    steps=native_extras._snapshot()[1]['history']
    if step_name is None:
        return {'history_steps':len(steps),'steps':[native_responses.step_row(s) for s in steps[-last:]]}
    found=[s for s in steps if s.get('name')==step_name]
    if not found:
        raise ValueError(f'No history step named {step_name!r}')
    return {'steps':found}


@server.tool()
def native_items() -> dict:
    """List native body IDs, names, selection, individual body bounds, and sketch-plane origin/normal/axes in meters. Item refs are transient; list again after geometry changes."""
    with connection(True):
        return call('module_items')


def select_bodies(body_ids):
    if not body_ids or len(set(body_ids))!=len(body_ids):
        raise ValueError("Supply distinct native body IDs from native_items")
    rows=call('module_items')['items']
    wanted=set(body_ids)
    matches=[r for r in rows if r['class']=='MTBodyItem' and set(r['body_ids']) & wanted]
    if set(b for r in matches for b in r['body_ids'])!=wanted:
        raise ValueError('Body IDs changed or are ambiguous; list native_items again')
    call('module_command',command_id=43)
    call('module_select_items',item_refs=[r['item_ref'] for r in matches])
    deadline=time.monotonic()+60
    while True:
        rows=call('module_items')['items']
        selected=[r for r in rows if r['class']=='MTBodyItem' and r['selection_type']==2]
        if {b for r in selected for b in r['body_ids']}==wanted:
            break
        if time.monotonic()>deadline:
            raise RuntimeError('Native selection did not match the requested bodies')
        time.sleep(.01)
    return {'completed':True,'selected':selected}


@server.tool()
def native_select_bodies(body_ids: list[str]) -> dict:
    """Select exactly the native solid IDs returned by native_items. Resolves current items and checks selected IDs; no screen picking."""
    with connection(True):
        return select_bodies(body_ids)


@server.tool()
@native_extras.restorable
def native_union_bodies(body_ids: list[str]) -> dict:
    """Unite 2-20 intersecting/touching native bodies, using exact current body IDs. Produces an editable Union feature and checks that they became one body."""
    if not 2<=len(body_ids)<=20:
        raise ValueError('Supply 2-20 distinct intersecting body IDs')
    with connection(True):
        call('module_command',command_id=43)
        before=call('module_inspect')
        count_before=sum(r['class']=='MTBodyItem' for r in call('module_items')['items'])
        select_bodies(body_ids)
        call('module_command',command_id=274)
        call('module_finish')
        call('module_command',command_id=43)
        state=wait_for(lambda s:len(s['history'])>len(before['history']))
        items=call('module_items')['items']
        count_after=sum(r['class']=='MTBodyItem' for r in items)
        if count_after!=count_before-len(body_ids)+1:
            raise RuntimeError('Union completed but body count differs from the requested single result; inspect before continuing')
        return {'completed':True,'history':state['history'],'items':items,'body_count':count_after}


def boolean_bodies(command_id, target_ids, other_ids):
    if not target_ids or not other_ids or set(target_ids)&set(other_ids) or len(target_ids)+len(other_ids)>20:
        raise ValueError('Supply two separate lists of body IDs, at most 20 in total')
    with connection(True):
        call('module_command',command_id=43)
        before=call('module_inspect')
        rows=[r for r in call('module_items')['items'] if r['class']=='MTBodyItem']
        others=[r for r in rows if set(r['body_ids'])&set(other_ids)]
        if {b for r in others for b in r['body_ids']}!=set(other_ids):
            raise ValueError('Body IDs changed or are ambiguous; list native_items again')
        other_refs=[r['item_ref'] for r in others]
        select_bodies(target_ids)
        call('module_command',command_id=command_id)
        try:
            # The selection at tool start is one group; what is selected next is the other.
            call('module_select_items',item_refs=other_refs)
            deadline=time.monotonic()+5
            while not request('check_command',command_id=96).get('can_perform'):
                if time.monotonic()>deadline:
                    raise RuntimeError('Shapr3D did not accept these bodies; do they overlap?')
                time.sleep(.02)
            call('module_finish')
        except Exception:
            cancel_tool()
            raise
        call('module_command',command_id=43)
        state=wait_for(lambda s:len(s['history'])>len(before['history']))
        return {'completed':True,'new_step':state['history'][-1]['name'],'history':state['history'],'items':call('module_items')['items']}


@server.tool()
@native_extras.restorable
def native_subtract_bodies(target_ids: list[str], tool_ids: list[str]) -> dict:
    """Cut the tool bodies out of the target bodies with the native Subtract tool, using current body IDs. Whether the tool bodies are kept or consumed follows Shapr3D's current Subtract setting; check the returned bodies and remove leftovers with native_delete_bodies."""
    return boolean_bodies(269,target_ids,tool_ids)


@server.tool()
@native_extras.restorable
def native_intersect_bodies(first_ids: list[str], second_ids: list[str]) -> dict:
    """Keep only the volume shared by two groups of bodies, with the native Intersect tool."""
    return boolean_bodies(227,first_ids,second_ids)


@server.tool()
def native_cancel_tool() -> dict:
    """Cancel the currently active tool started by this bridge. Refuses to cancel a tool it did not start."""
    with connection(True, allow_missing_selection=True):
        call('module_cancel')
        state=wait_for(lambda s:s['project_session'].get('cancel_status',{}).get('pending') is False)
        if call('module_debug_pointers').get('active_selection_weak_readable') is not True:
            raise RuntimeError('Tool cancelled but the native selection handler is not ready')
        return {'completed':True,'state':state}


@server.tool()
@native_extras.restorable
def native_transform_bodies(body_ids: list[str], operation: Literal['translate','rotate'], axis: Literal['x','y','z'], amount: float) -> dict:
    """Move or rotate current body IDs along/about world x/y/z. Translation in mm, rotation in degrees about the reported native gizmo center. Requires a gizmo axis parallel to the requested world axis; otherwise refuses. No screen input."""
    if operation not in ('translate','rotate') or axis not in ('x','y','z') or not math.isfinite(amount) or not 0<abs(amount)<=(200000 if operation=='translate' else 360):
        raise ValueError('Supply translate/rotate, world x/y/z and a nonzero bounded amount')
    with connection(True):
        call('module_command',command_id=43)
        before=call('module_inspect')
        count_before=sum(r['class']=='MTBodyItem' for r in call('module_items')['items'])
        select_bodies(body_ids)
        call('module_command',command_id=236)
        try:
            frame=call('module_gizmo')
            x,y=frame['x_axis'],frame['y_axis']
            z=[x[1]*y[2]-x[2]*y[1],x[2]*y[0]-x[0]*y[2],x[0]*y[1]-x[1]*y[0]]
            world='xyz'.index(axis)
            aligned=[(i,v[world]) for i,v in enumerate((x,y,z)) if abs(abs(v[world])-1)<1e-6 and sum(v[j]*v[j] for j in range(3) if j!=world)<1e-12]
            if len(aligned)!=1:
                raise RuntimeError('Native gizmo is not aligned to the requested world axis; transform refused')
            index,sign=aligned[0]
            call('module_transform_value',element_index=index+(3 if operation=='rotate' else 0),value=amount*sign)
            state=wait_for(lambda s:s['project_session'].get('transform_status',{}).get('pending') is False)
            if not state['project_session']['transform_status'].get('callback_result'):
                raise RuntimeError('Shapr3D rejected the transform value')
            call('module_finish')
        except Exception as error:
            try:
                call('module_cancel')
                wait_for(lambda s:s['project_session'].get('cancel_status',{}).get('pending') is False)
            except Exception as cleanup:
                raise RuntimeError(str(error)+'; native cancellation also failed: '+str(cleanup)) from error
            raise
        call('module_command',command_id=43)
        state=wait_for(lambda s:len(s['history'])>len(before['history']))
        items=call('module_items')['items']
        if sum(r['class']=='MTBodyItem' for r in items)!=count_before:
            raise RuntimeError('Transform changed the body count; inspect native copy settings before continuing')
        return {'completed':True,'operation':operation,'world_axis':axis,'amount':amount,'pivot_m':frame['origin_m'],'gizmo_frame':frame,'history':state['history'],'bounding_box_m':state.get('bounding_box_m'),'items':items}


@server.tool()
@native_extras.restorable
def native_rename_body(body_id: str, name: str) -> dict:
    """Rename one native solid identified by native_items, and verify its new name."""
    with connection(True):
        matches=[r for r in call('module_items')['items'] if body_id in r['body_ids']]
        if len(matches)!=1:
            raise ValueError('Expected one current body ID')
        call('module_rename_item',item_ref=matches[0]['item_ref'],name=name)
        deadline=time.monotonic()+3
        while True:
            after=[r for r in call('module_items')['items'] if body_id in r['body_ids']]
            if len(after)==1 and after[0]['name']==name:
                break
            if time.monotonic()>deadline:
                raise RuntimeError('Native rename was not verified')
            time.sleep(.02)
        return {'completed':True,'item':after[0]}


@server.tool()
def native_variables() -> dict:
    """Read native named variables with their expressions and evaluated values (length values are meters)."""
    with connection(True):
        return call('module_variables')


@server.tool()
@native_extras.restorable
def native_create_length_variable(name: str, expression: str) -> dict:
    """Create a native Shapr3D length variable, such as rotor_thickness = 3 mm. Normal Shapr3D expression validation applies."""
    with connection(True):
        if any(v['name']==name for v in call('module_variables')['variables']):
            raise ValueError('Variable already exists; edit its Wert/Value history parameter instead')
        call('module_create_variable',name=name,expression=expression,variable_type=1)
        state=wait_for(lambda s:s['project_session'].get('variable_status',{}).get('pending') is False)
        if state['project_session']['variable_status'].get('callback_status')!=0:
            raise RuntimeError('Shapr3D rejected the variable')
        values=[v for v in call('module_variables')['variables'] if v['name']==name]
        if len(values)!=1:
            raise RuntimeError('Created variable was not found')
        return {'completed':True,'variable':values[0]}


@server.tool()
@native_extras.restorable
def native_create_variable(name: str, expression: str, kind: str='length') -> dict:
    """Create a native length, angle, or number variable. Include units, e.g. 3 mm or 12 deg. Evaluated lengths are meters and angles are radians."""
    kinds={'number':0,'length':1,'angle':2}
    if kind not in kinds:
        raise ValueError('kind must be length, angle, or number')
    with connection(True):
        if any(v['name']==name for v in call('module_variables')['variables']):
            raise ValueError('Variable already exists; use native_set_history_expression')
        call('module_create_variable',name=name,expression=expression,variable_type=kinds[kind])
        state=wait_for(lambda s:s['project_session'].get('variable_status',{}).get('pending') is False)
        if state['project_session']['variable_status'].get('callback_status')!=0:
            raise RuntimeError('Shapr3D rejected the variable')
        values=[v for v in call('module_variables')['variables'] if v['name']==name]
        if len(values)!=1:
            raise RuntimeError('Created variable was not found')
        return {'completed':True,'variable':values[0]}


def pick_select(x_mm, y_mm, z_mm, kind, radius_mm=.001, direction=None, body_id=None):
    kinds={'edge':0,'face':1,'profile':3,'axis':7}
    if kind not in kinds:
        raise ValueError('Expected edge, face, profile, or axis')
    if kind=='profile':
        # Metres are single precision in the app: at 30 m and beyond a sketch can sit 2 um off.
        radius_mm=max(radius_mm,.02)
    call('module_pick',x_mm=x_mm,y_mm=y_mm,z_mm=z_mm,radius_mm=radius_mm,profiles_only=kind=='profile',entity_type=kinds[kind],**({'direction':direction} if direction is not None else {}),**({'body_id':body_id} if body_id is not None else {}))
    state=wait_for(lambda s:not s.get('last_pick',{}).get('pending',True))
    pick=state['last_pick']
    types={r['entity_type'] for r in pick.get('raw_results',[]) if r.get('matches_filter',True)}
    if not pick.get('selectable_candidate') or kinds[kind] not in types or (kind!='profile' and len(types)!=1):
        raise RuntimeError('Pick was empty, ambiguous or the wrong kind: '+json.dumps(pick))
    result=call('module_select')
    state=wait_for(lambda s:s.get('candidate_selection',{}).get('selected') is True,timeout=5)
    if state['candidate_selection']['part_ref']!=result['part_ref']:
        raise RuntimeError('Selection identity changed')
    return {'kind':kind,'part_ref':result['part_ref'],'description':pick['parts'][0]['description']}


@server.tool()
def native_select_part_at(x_mm: float, y_mm: float, z_mm: float, kind: str, radius_mm: float=.001, direction: list[float] | None=None, body_id: str | None=None) -> dict:
    """Select a unique native face, edge, profile, or axis near a world point, using a short ray along direction (default [0,0,1]). Optional body_id filters overlaps. No screen input. Try 0.2 mm radius for edges. Rejects ambiguity and verifies identity."""
    with connection(True):
        call('module_command',command_id=43)
        part=pick_select(x_mm,y_mm,z_mm,kind,radius_mm,direction,body_id)
        return {'completed':True,'selected':part}


@server.tool()
@native_extras.restorable
def native_loft_sections(sections: list[dict]) -> dict:
    """Loft 2-10 face/profile sections. Each section supplies x_mm,y_mm,z_mm,kind (face or profile), optional radius_mm. Creates native Loft history; requires pre-existing sections."""
    if not 2<=len(sections)<=10 or any(p.get('kind') not in ('face','profile') for p in sections):
        raise ValueError('Supply 2-10 face/profile section points')
    with connection(True):
        call('module_command',command_id=43)
        before=call('module_inspect')
        selected=[]
        for i,p in enumerate(sections):
            selected.append(pick_select(p['x_mm'],p['y_mm'],p['z_mm'],p['kind'],p.get('radius_mm',.001)))
            if i==0:
                call('module_command',command_id=228)
        call('module_finish')
        call('module_command',command_id=43)
        state=wait_for(lambda s:len(s['history'])>len(before['history']))
        return {'completed':True,'sections':selected,'history':state['history'],'bounding_box_m':state.get('bounding_box_m')}


@server.tool()
@native_extras.restorable
def native_fillet_edge_at(x_mm: float, y_mm: float, z_mm: float, radius_mm: float, pick_radius_mm: float=.2) -> dict:
    """Round one uniquely identified native edge with a positive radius in mm. Creates editable native Fillet history."""
    if not math.isfinite(radius_mm) or not 0<radius_mm<=50:
        raise ValueError('Fillet radius must be positive and at most 50 mm')
    with connection(True):
        call('module_command',command_id=43)
        before=call('module_inspect')
        edge=pick_select(x_mm,y_mm,z_mm,'edge',pick_radius_mm)
        # 222 is the plain Fillet command; the combined 223 can be blocked.
        call('module_command',command_id=222)
        tool_parameter()
        call('module_distance',distance_mm=radius_mm)
        state=wait_for(lambda s:s['project_session'].get('distance_status',{}).get('pending') is False)
        if not state['project_session']['distance_status'].get('callback_result'):
            raise RuntimeError('Shapr3D rejected the fillet radius; inspect active tool before continuing')
        call('module_finish')
        call('module_command',command_id=43)
        state=wait_for(lambda s:len(s['history'])>len(before['history']))
        return {'completed':True,'edge':edge,'history':state['history'],'bounding_box_m':state.get('bounding_box_m')}


@server.tool()
@native_extras.restorable
def native_set_history_expression(step_name: str, parameter_label: str, expression: str, occurrence: int | None = None) -> dict:
    """Set one unambiguous numeric history parameter to a Shapr3D expression or variable. Use native_status labels. When a label repeats (linear pattern: Abstand/Anzahl for X, Y, Z), occurrence picks 0, 1 or 2. Verifies the result."""
    with connection(True):
        call('module_command',command_id=43)
        state=call('module_inspect')
        matches=[i for i,s in enumerate(state['history']) if s['name']==step_name]
        if len(matches)!=1:
            raise ValueError('Expected a unique visible history step name; remove manual history filters if needed')
        def current(s):
            found=[(p.get('expression'),p.get('evaluated_value')) for p in s['history'][matches[0]]['numeric_parameters'] if p['label']==parameter_label]
            return found[occurrence:occurrence+1] if occurrence is not None else found
        old=current(state)
        extra={} if occurrence is None else {'occurrence':occurrence}
        call('module_history_value',step_index=matches[0],expected_step_name=step_name,label=parameter_label,expression=expression,**extra)
        state=wait_for(lambda s:s['project_session'].get('history_edit_status',{}).get('pending') is False)
        if state['project_session']['history_edit_status'].get('callback_status')!=0:
            raise RuntimeError('Shapr3D rejected the history expression')
        squash=lambda text:''.join(str(text).split())
        if old and squash(old[0][0])!=squash(expression):
            # Success has been reported for edits that were not applied, so check.
            try:
                state=wait_for(lambda s:current(s)!=old,timeout=3)
            except TimeoutError:
                raise RuntimeError('Shapr3D reported success but the value did not change; check native_scene, and undo or reopen the project if it persists') from None
        steps=[s for s in state['history'] if s['name']==step_name]
        return {'completed':True,'step':steps[0],'history':state['history'],'bounding_box_m':state.get('bounding_box_m')}


def set_history_choice(step_name, parameter_label, choice):
    state=call('module_inspect')
    matches=[(i,s) for i,s in enumerate(state['history']) if s['name']==step_name]
    if len(matches)!=1:
        raise ValueError('Expected one current history step')
    index,step=matches[0]
    params=[p for p in step['parameters'] if p['label']==parameter_label and p['type']==2]
    if len(params)!=1 or choice not in {o['key'] for o in params[0].get('options',[])}:
        raise ValueError('Choice is not offered by this native history parameter')
    if params[0]['choice']==choice:
        return state
    call('module_history_choice',step_index=index,expected_step_name=step_name,label=parameter_label,choice=choice)
    state=wait_for(lambda s:s['project_session'].get('history_edit_status',{}).get('pending') is False)
    if state['project_session']['history_edit_status'].get('callback_status')!=0:
        raise RuntimeError('Shapr3D rejected the choice; inspect the feature before continuing')
    steps=[s for s in state['history'] if s['name']==step_name]
    params=[p for s in steps for p in s['parameters'] if p['label']==parameter_label and p['type']==2]
    if len(params)!=1 or params[0]['choice']!=choice:
        raise RuntimeError('Native history did not apply the requested choice')
    return state


@server.tool()
@native_extras.restorable
def native_set_history_choice(step_name: str, parameter_label: str, choice: int) -> dict:
    """Set an offered native history choice by its key from native_status. Verified for extrusion Result, including new body and union. Other choice parameters need their first scoped test."""
    with connection(True):
        call('module_command',command_id=43)
        state=set_history_choice(step_name,parameter_label,choice)
        return {'completed':True,'history':state['history'],'bounding_box_m':state.get('bounding_box_m')}


@server.tool()
def native_capabilities() -> dict:
    """Distinguish verified operations from recovered but untested command names."""
    return {**json.loads(Path(__file__).with_name('capabilities.json').read_text()),'module':MODULE_VERSION}


@server.tool()
def native_pick_parts_at(x_mm: float, y_mm: float, z_mm: float, direction: list[float] | None=None, radius_mm: float=.001) -> dict:
    """Inspect native topology at a world point without selecting it. Reports part/body IDs, hit points and normals where available. Direction defaults to [0,0,1]; radius 0.001-1 mm."""
    with connection(True):
        call('module_pick',x_mm=x_mm,y_mm=y_mm,z_mm=z_mm,radius_mm=radius_mm,**({'direction':direction} if direction is not None else {}))
        return wait_for(lambda s:not s.get('last_pick',{}).get('pending',True))['last_pick']


@server.tool()
def native_measure_selection() -> dict:
    """Measure the current selection through Shapr3D's native Measure tool, then restore modeling. Returns native units and labels."""
    with connection(True):
        if not call('geometry').get('has_selection'):
            raise ValueError('Select the desired bodies or parts first')
        call('module_command',command_id=229)
        try:
            deadline=time.monotonic()+5
            while True:
                result=call('module_measurements')
                if result['measurements']:
                    return result
                if time.monotonic()>deadline:
                    raise TimeoutError('Native measurements did not become available')
                time.sleep(.01)
        finally:
            call('module_cancel')
            wait_for(lambda s:s['project_session'].get('cancel_status',{}).get('pending') is False)


def tool_parameter():
    start=time.monotonic()
    deadline=start+5
    while True:
        result=call('module_tool_parameter',activate=time.monotonic()-start>.5)
        if result.get('ready'):
            return result
        if time.monotonic()>deadline:
            raise TimeoutError('Native tool parameter did not become ready')
        time.sleep(.01)


def ensure_fillet_mode(expected):
    if tool_parameter()['fillet_chamfer_mode']==expected:
        return
    call('module_command',command_id=224)
    deadline=time.monotonic()+5
    while tool_parameter()['fillet_chamfer_mode']!=expected:
        if time.monotonic()>deadline:
            raise RuntimeError('Native fillet/chamfer mode did not change')
        time.sleep(.01)


def distance_feature(point, kind, command_id, value, radius, direction, body_id, fillet_mode=None):
    with connection(True):
        call('module_command',command_id=43)
        before=call('module_inspect')
        part=pick_select(*point,kind,radius,direction,body_id)
        call('module_command',command_id=command_id)
        try:
            parameter=tool_parameter()
            if fillet_mode is not None:
                ensure_fillet_mode(fillet_mode)
            initial_value=value
            if command_id==243:
                if not isinstance(parameter['value'],(int,float)):
                    raise RuntimeError('Native offset dimension could not be read')
                initial_value=parameter['value']*1000+value
            call('module_distance',distance_mm=initial_value)
            state=wait_for(lambda s:s['project_session'].get('distance_status',{}).get('pending') is False)
            if not state['project_session']['distance_status'].get('callback_result'):
                raise RuntimeError(f'Shapr3D rejected the value {value:g} mm for this {kind} and gave no reason. The tool was cancelled; a smaller value or another {kind} may work.')
            call('module_finish')
        except Exception:
            call('module_cancel')
            wait_for(lambda s:s['project_session'].get('cancel_status',{}).get('pending') is False)
            raise
        call('module_command',command_id=43)
        state=wait_for(lambda s:len(s['history'])>len(before['history']))
        if command_id==243:
            added=[step for step in state['history'] if step['name'] not in {s['name'] for s in before['history']}]
            if len(added)!=1:
                raise RuntimeError('The new face-offset feature is ambiguous')
            step=added[0]
            modes=[p for p in step['parameters'] if p['type']==2 and p['label'] in ('Abstandstyp','Distance Type')]
            if len(modes)!=1:
                raise RuntimeError('Native face-offset distance mode was not found')
            state=set_history_choice(step['name'],modes[0]['label'],0)
            step=next(s for s in state['history'] if s['name']==step['name'])
            numeric=step['numeric_parameters']
            if len(numeric)!=1:
                raise RuntimeError('Native offset distance is ambiguous')
            if abs(numeric[0].get('evaluated_value',float('inf'))-value/1000)>1e-9:
                index=next(i for i,s in enumerate(state['history']) if s['name']==step['name'])
                call('module_history_value',step_index=index,expected_step_name=step['name'],label=numeric[0]['label'],expression=f'{value:.9f} mm')
                state=wait_for(lambda s:s['project_session'].get('history_edit_status',{}).get('pending') is False)
                if state['project_session']['history_edit_status'].get('callback_status')!=0:
                    raise RuntimeError('The native offset distance was rejected')
        return {'completed':True,'selected':part,'history':state['history'],'items':call('module_items')['items']}


def native_chamfer_edge_at(x_mm: float, y_mm: float, z_mm: float, distance_mm: float, direction: list[float] | None=None, body_id: str | None=None, pick_radius_mm: float=.2) -> dict:
    """Development adapter, not registered with MCP: its mode mapping still needs verification."""
    if not math.isfinite(distance_mm) or not 0<distance_mm<=50:
        raise ValueError('Chamfer distance must be positive and at most 50 mm')
    return distance_feature((x_mm,y_mm,z_mm),'edge',223,distance_mm,pick_radius_mm,direction,body_id,fillet_mode=1)


@server.tool()
@native_extras.restorable
def native_offset_face_at(x_mm: float, y_mm: float, z_mm: float, distance_mm: float, direction: list[float] | None=None, body_id: str | None=None) -> dict:
    """Offset a uniquely selected native face. Signed distance in mm, bounded ±250; use direction for non-horizontal faces."""
    if not math.isfinite(distance_mm) or not 0<abs(distance_mm)<=250:
        raise ValueError('Offset must be nonzero and within ±250 mm')
    return distance_feature((x_mm,y_mm,z_mm),'face',243,distance_mm,.001,direction,body_id)


def native_shell_face_at(x_mm: float, y_mm: float, z_mm: float, thickness_mm: float, direction: list[float] | None=None, body_id: str | None=None) -> dict:
    """Development adapter, not registered with MCP: cavity geometry passed, final persistence still needs verification."""
    if not math.isfinite(thickness_mm) or not 0<thickness_mm<=50:
        raise ValueError('Shell thickness must be positive and at most 50 mm')
    return distance_feature((x_mm,y_mm,z_mm),'face',266,thickness_mm,.001,direction,body_id)


@server.tool()
def native_execute_steps(steps: list[dict]) -> dict:
    """Run 1-50 supported MCP operations sequentially in one call. Each step: {id,tool,arguments,return_fields?}. Arguments may reference earlier output with {"$ref":"step_id.items.0.body_ids"}. Stops on first error; completed edits remain. Returns compact summaries by default. No unrestricted native command execution."""
    supported={f.__name__:f for f in (
        native_status,native_capabilities,native_items,native_import_profile,
        native_extrude_profile,native_select_bodies,native_union_bodies,
        native_transform_bodies,native_rename_body,native_variables,
        native_create_variable,native_select_part_at,native_pick_parts_at,
        native_loft_sections,native_fillet_edge_at,native_set_history_expression,
        native_set_history_choice,native_command,native_measure_selection,
        native_offset_face_at,native_subtract_bodies,native_intersect_bodies,native_scene,native_topology_of,native_find_parts,
        native_select_parts,native_save_reference,native_fillet_edges,native_chamfer_edges,
        native_checkpoint)}
    if not 1<=len(steps)<=50:
        raise ValueError('Supply 1-50 steps')
    ids=[]
    for step in steps:
        name=step.get('id')
        if not isinstance(name,str) or not name or '.' in name or name in ids:
            raise ValueError('Step IDs must be distinct nonempty strings without dots')
        if step.get('tool') not in supported or not isinstance(step.get('arguments',{}),dict):
            raise ValueError('Unsupported batch tool or arguments')
        fields=step.get('return_fields')
        if fields is not None and (not isinstance(fields,list) or any(not isinstance(f,str) for f in fields)):
            raise ValueError('return_fields must be a list of result keys')
        ids.append(name)
    values={}; report=[]
    def resolve(value):
        if isinstance(value,dict):
            if set(value)=={'$ref'}:
                if not isinstance(value['$ref'],str):
                    raise ValueError('A result reference must be a dotted string')
                name,*path=value['$ref'].split('.')
                if name not in values:
                    raise ValueError('References must point to a completed earlier step')
                result=values[name]
                for part in path:
                    result=result[int(part)] if isinstance(result,list) else result[part]
                return result
            return {k:resolve(v) for k,v in value.items()}
        if isinstance(value,list):
            return [resolve(v) for v in value]
        return value
    for step in steps:
        start=time.monotonic()
        try:
            result=supported[step['tool']](**resolve(step.get('arguments',{})))
            values[step['id']]=result
            fields=step.get('return_fields')
            summary={k:result[k] for k in fields if k in result} if fields is not None else {k:result[k] for k in ('completed','selected','variable','body_count','measurements','can_mutate','module') if k in result}
            if fields is None and result.get('history'):
                summary['last_feature']=result['history'][-1]
            report.append({'id':step['id'],'tool':step['tool'],'elapsed_ms':round((time.monotonic()-start)*1000,2),'result':summary})
        except Exception as error:
            return {'completed':False,'completed_count':len(report),'failed_step':step['id'],'error':str(error),'steps':report,'recovery':'Inspect the failure before continuing. Earlier completed edits remain; do not replay the entire batch.'}
    return {'completed':True,'completed_count':len(report),'steps':report}


native_extras.register(sys.modules[__name__])
native_features.register(sys.modules[__name__])
native_files.register(sys.modules[__name__])
native_variable_tools.register(sys.modules[__name__])
native_build.register(sys.modules[__name__])
native_section.register(sys.modules[__name__])
native_sheets.register(sys.modules[__name__])


if __name__=='__main__':
    server.run(transport='stdio')

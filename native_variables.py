"""Variables that stay trustworthy: every change is checked and undone if it breaks the model."""
import time

import native_extras

core = None  # the native_mcp module, set by register()


def _read():
    """Variables, history error flag and body count, with nothing selected."""
    with core.connection(True):
        core.call('module_command', command_id=43)
        state = core.call('module_inspect')
        variables = core.call('module_variables')['variables']
        items = core.call('module_items')['items']
    bodies = [i for i in items if i['class'] == 'MTBodyItem']
    return {'variables': {v['name']: v for v in variables},
            'error': state.get('history_has_error', False),
            'faults': sum(i['has_faults'] for i in bodies), 'bodies': len(bodies)}


def problems(before, after):
    """Why a change should be rejected, or an empty list."""
    found = []
    blank = sorted(n for n, v in after['variables'].items() if not isinstance(v['value'], (int, float)))
    if blank:
        found.append(f'these variables no longer evaluate: {", ".join(blank)}')
    if after['error'] and not before['error']:
        found.append('a history step now has an error')
    if after['faults'] > before['faults']:
        found.append('a body now has geometry faults')
    if after['bodies'] != before['bodies']:
        found.append(f'the number of bodies changed from {before["bodies"]} to {after["bodies"]}')
    return found


def native_set_variable(name: str, expression: str) -> dict:
    """Change a variable, e.g. ("width", "60 mm") or ("hole_d", "width / 10"). The model recomputes; if a variable stops evaluating, a history step fails or bodies appear or vanish, the change is undone and an error is raised."""
    before = _read()
    if name not in before['variables']:
        raise ValueError(f'No variable named {name}; variables: {sorted(before["variables"])}')
    previous = before['variables'][name]['expression']
    native_extras.core.native_set_history_expression(name, 'Wert', expression)
    time.sleep(.3)  # dependent steps recompute after the value is accepted
    after = _read()
    found = problems(before, after)
    if found:
        with core.connection(True):
            core.call('module_command', command_id=277)
        time.sleep(.3)
        restored = _read()['variables'][name]['expression']
        if restored != previous:
            raise RuntimeError(f'{name} = {expression} broke the model ({"; ".join(found)}) and undo did not restore it; use native_restore')
        raise RuntimeError(f'Rejected {name} = {expression}: {"; ".join(found)}. {name} is back to {previous}.')
    changed = native_extras.core.native_scene()
    return {'completed': True, 'name': name, 'expression': expression,
            'variables': {v['name']: v['value_si'] for v in changed['variables']},
            'bodies': [{'name': b['name'], 'size_mm': (b['box_mm'] or {}).get('size')} for b in changed['bodies']]}


def register(module):
    global core
    core = module
    core.server.tool()(native_set_variable)
    core.native_set_variable = native_set_variable

"""Keep tool answers small.

Edits used to return the whole history with every parameter option, which can exceed a
client's token limit. Only what leaves through MCP is shortened: tools that call each other
in Python (scripts, batches, build_parts) still see everything.
"""
import functools

from mcp.server.fastmcp import FastMCP

# These answer with exactly what was asked for.
UNCHANGED = {'native_history', 'native_items', 'native_scene', 'native_capabilities',
             'native_variables', 'native_run_script'}
ALL_BODIES = 30      # list every body up to this count, otherwise only the new ones
MAX_BODIES = 200
MAX_STEPS = 20

# What the project held before the current call, noted by the restore point.
_before = {}


def note_before(state, items):
    if not _before:
        _before['steps'] = {s.get('name') for s in state['history']}
        _before['bodies'] = {b for i in items if i['class'] == 'MTBodyItem' for b in i['body_ids']}


def step_row(step):
    row = {'step': step.get('name')}
    values = {p['label']: (p['expression'] if p.get('expression') else p.get('evaluated_value'))
              for p in step.get('numeric_parameters', [])}
    if values:
        row['values'] = values
    return row


def _is_steps(value):
    return isinstance(value, list) and bool(value) and all(
        isinstance(s, dict) and 'name' in s and ('parameters' in s or 'numeric_parameters' in s) for s in value)


def _is_items(value):
    return isinstance(value, list) and bool(value) and all(
        isinstance(i, dict) and 'class' in i and 'body_ids' in i for i in value)


def _body_row(item):
    return {'name': item.get('name'), 'body_ids': item['body_ids'],
            **{key: True for key, source in (('hidden', 'hidden'), ('faulty', 'has_faults')) if item.get(source)}}


def compact(value, before):
    if isinstance(value, list):
        return [compact(v, before) for v in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for key, entry in value.items():
        if key == 'history' and _is_steps(entry):
            new = [s for s in entry if s['name'] not in before['steps']] if before else entry[-1:]
            out['history_steps'] = len(entry)
            out['new_steps' if before else 'last_steps'] = [step_row(s) for s in new[-MAX_STEPS:]]
        elif key == 'items' and _is_items(entry):
            bodies = [i for i in entry if i['class'] == 'MTBodyItem']
            out['body_count'] = value.get('body_count', len(bodies))
            if len(bodies) <= ALL_BODIES:
                out['bodies'] = [_body_row(i) for i in bodies]
            elif before:
                new = [i for i in bodies if set(i['body_ids']) - before['bodies']]
                out['new_bodies'] = [_body_row(i) for i in new[:MAX_BODIES]]
                out['new_body_count'] = len(new)
            else:
                out['bodies_omitted'] = 'use native_items'
        elif key == 'last_feature' and _is_steps([entry]):
            out[key] = step_row(entry)
        elif key not in out:
            out[key] = compact(entry, before)
    return out


def compacting(function):
    if function.__name__ in UNCHANGED:
        return function

    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        _before.clear()
        try:
            return compact(function(*args, **kwargs), dict(_before))
        finally:
            _before.clear()
    return wrapper


class CompactMCP(FastMCP):
    """Registers a shortened version of each tool and leaves the Python function as it was."""

    def tool(self, *args, **kwargs):
        register = super().tool(*args, **kwargs)

        def decorate(function):
            register(compacting(function))
            return function
        return decorate

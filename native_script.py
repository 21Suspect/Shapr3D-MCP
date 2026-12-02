"""A small modeling language: a Python subset interpreted node by node.

No eval/exec, imports, attribute access, function definitions or unbounded loops.
Only the functions handed in by the caller can be called.
"""
import ast
import math
import operator

MAX_OPERATIONS = 20000
MAX_TOOL_CALLS = 200
MAX_LENGTH = 1000

BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
          ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
          ast.Mod: operator.mod, ast.Pow: operator.pow}
COMPARE = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
           ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
           ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
           ast.Is: operator.is_, ast.IsNot: operator.is_not}


class ScriptError(Exception):
    def __init__(self, message, line=None):
        super().__init__(message)
        self.line = line


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


def _bounded(value):
    if isinstance(value, (str, list, tuple, dict)) and len(value) > MAX_LENGTH * 10:
        raise ScriptError('Value is too large')
    if isinstance(value, int) and not isinstance(value, bool) and value.bit_length() > 64:
        raise ScriptError('Number is too large')
    return value


def _safe_range(*args):
    result = range(*args)
    if len(result) > MAX_LENGTH:
        raise ScriptError(f'range() is limited to {MAX_LENGTH} items')
    return list(result)


class Interpreter:
    def __init__(self, tools, helpers=None):
        self.log = []
        self.calls = []
        self.operations = 0
        self.tools = dict(tools)
        self.functions = {
            'range': _safe_range, 'len': len, 'min': min, 'max': max, 'abs': abs,
            'round': round, 'sum': sum, 'sorted': sorted, 'int': int, 'float': float,
            'str': str, 'list': list, 'zip': lambda *a: list(zip(*a)),
            'enumerate': lambda a: list(enumerate(a)),
            'sin': lambda d: math.sin(math.radians(d)),
            'cos': lambda d: math.cos(math.radians(d)),
            'sqrt': math.sqrt, 'print': self._print,
        }
        self.functions.update(helpers or {})
        self.variables = {'pi': math.pi}

    def _print(self, *values):
        if len(self.log) < 200:
            self.log.append(' '.join(str(v) for v in values)[:2000])

    def check(self, source):
        """Parse and reject anything outside the language before running."""
        if len(source) > 20000:
            raise ScriptError('Script is too long')
        try:
            tree = ast.parse(source)
        except SyntaxError as error:
            raise ScriptError(f'Syntax error: {error.msg}', error.lineno) from None
        allowed = (ast.Module, ast.Expr, ast.Assign, ast.AugAssign, ast.For, ast.If,
                   ast.Break, ast.Continue, ast.Pass, ast.Constant, ast.Name, ast.Load,
                   ast.Store, ast.BinOp, ast.UnaryOp, ast.UAdd, ast.USub, ast.Not,
                   ast.BoolOp, ast.And, ast.Or, ast.Compare, ast.Call, ast.keyword,
                   ast.List, ast.Tuple, ast.Dict, ast.Subscript, ast.Slice,
                   ast.IfExp, ast.ListComp, ast.comprehension, ast.JoinedStr,
                   ast.FormattedValue, *BINARY, *COMPARE)
        known = set(self.functions) | set(self.tools)
        for node in ast.walk(tree):
            line = getattr(node, 'lineno', None)
            if not isinstance(node, allowed):
                raise ScriptError(f'{type(node).__name__} is not part of the modeling language', line)
            if isinstance(node, ast.Name) and node.id.startswith('__'):
                raise ScriptError('Names starting with __ are not allowed', line)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id in known:
                raise ScriptError(f'{node.id} is a function name', line)
            if isinstance(node, ast.Call):
                if not isinstance(node.func, ast.Name) or node.func.id not in known:
                    if isinstance(node.func, ast.Attribute):
                        raise ScriptError(f'Method calls such as .{node.func.attr}() are not part of the modeling language', line)
                    name = getattr(node.func, 'id', 'that expression')
                    raise ScriptError(f'Unknown function: {name}', line)
            if isinstance(node, ast.comprehension) and node.is_async:
                raise ScriptError('Async comprehensions are not allowed', line)
            if isinstance(node, ast.FormattedValue) and node.format_spec is not None:
                spec = node.format_spec.values
                if len(spec) != 1 or not isinstance(spec[0], ast.Constant) or len(spec[0].value) > 8 \
                        or any(len(part) > 3 for part in spec[0].value.replace('f', '').split('.')):
                    raise ScriptError('Only short fixed format specifiers are allowed', line)
        return tree

    def run(self, source):
        for statement in self.check(source).body:
            try:
                self._statement(statement)
            except (_Break, _Continue):
                raise ScriptError('break/continue outside a loop', statement.lineno) from None
        return {k: v for k, v in self.variables.items() if k != 'pi'}

    def _tick(self):
        self.operations += 1
        if self.operations > MAX_OPERATIONS:
            raise ScriptError('Script exceeded its operation limit')

    def _statement(self, node):
        self._tick()
        try:
            if isinstance(node, ast.Expr):
                self._value(node.value)
            elif isinstance(node, ast.Assign):
                value = self._value(node.value)
                for target in node.targets:
                    self._assign(target, value)
            elif isinstance(node, ast.AugAssign):
                if not isinstance(node.target, ast.Name):
                    raise ScriptError('Only plain names can be updated')
                current = self.variables[node.target.id]
                self.variables[node.target.id] = self._binary(node.op, current, self._value(node.value))
            elif isinstance(node, ast.If):
                for child in node.body if self._value(node.test) else node.orelse:
                    self._statement(child)
            elif isinstance(node, ast.For):
                if node.orelse:
                    raise ScriptError('for/else is not supported')
                for item in list(self._value(node.iter)):
                    self._tick()
                    self._assign(node.target, item)
                    try:
                        for child in node.body:
                            self._statement(child)
                    except _Continue:
                        continue
                    except _Break:
                        break
            elif isinstance(node, ast.Break):
                raise _Break
            elif isinstance(node, ast.Continue):
                raise _Continue
        except (ScriptError, _Break, _Continue) as error:
            if isinstance(error, ScriptError) and error.line is None:
                error.line = node.lineno
            raise
        except Exception as error:
            raise ScriptError(f'{type(error).__name__}: {error}', node.lineno) from error

    def _assign(self, target, value):
        if isinstance(target, ast.Name):
            self.variables[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            values = list(value)
            if len(values) != len(target.elts):
                raise ScriptError('Wrong number of values to unpack')
            for child, item in zip(target.elts, values):
                self._assign(child, item)
        else:
            raise ScriptError('Only plain names can be assigned')

    def _binary(self, op, left, right):
        if isinstance(op, ast.Pow) and (abs(right) > 16 or abs(left) > 1e6):
            raise ScriptError('Exponent is too large')
        if isinstance(op, ast.Mult):
            for sequence, count in ((left, right), (right, left)):
                if isinstance(sequence, (str, list, tuple)) and len(sequence) * count > MAX_LENGTH:
                    raise ScriptError('Repeated value is too large')
        if isinstance(op, ast.Mod) and isinstance(left, str):
            raise ScriptError('Use an f-string to format text')
        return _bounded(BINARY[type(op)](left, right))

    def _value(self, node):
        self._tick()
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id not in self.variables:
                raise ScriptError(f'{node.id} is not defined')
            return self.variables[node.id]
        if isinstance(node, ast.List):
            return [self._value(e) for e in node.elts]
        if isinstance(node, ast.Tuple):
            return tuple(self._value(e) for e in node.elts)
        if isinstance(node, ast.Dict):
            if any(k is None for k in node.keys):
                raise ScriptError('Dictionary unpacking is not supported')
            return {self._value(k): self._value(v) for k, v in zip(node.keys, node.values)}
        if isinstance(node, ast.BinOp):
            return self._binary(node.op, self._value(node.left), self._value(node.right))
        if isinstance(node, ast.UnaryOp):
            value = self._value(node.operand)
            if isinstance(node.op, ast.Not):
                return not value
            return -value if isinstance(node.op, ast.USub) else +value
        if isinstance(node, ast.BoolOp):
            result = None
            for child in node.values:
                result = self._value(child)
                if bool(result) != isinstance(node.op, ast.And):
                    break
            return result
        if isinstance(node, ast.Compare):
            left = self._value(node.left)
            for op, child in zip(node.ops, node.comparators):
                right = self._value(child)
                if not COMPARE[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.IfExp):
            return self._value(node.body if self._value(node.test) else node.orelse)
        if isinstance(node, ast.Subscript):
            return self._value(node.value)[self._value(node.slice)]
        if isinstance(node, ast.Slice):
            return slice(*(None if p is None else self._value(p) for p in (node.lower, node.upper, node.step)))
        if isinstance(node, ast.JoinedStr):
            return _bounded(''.join(str(self._value(v)) for v in node.values))
        if isinstance(node, ast.FormattedValue):
            spec = self._value(node.format_spec) if node.format_spec else ''
            return format(self._value(node.value), spec)
        if isinstance(node, ast.ListComp):
            saved, result = dict(self.variables), []

            def expand(depth):
                if depth == len(node.generators):
                    result.append(self._value(node.elt))
                    if len(result) > MAX_LENGTH:
                        raise ScriptError('List is too large')
                    return
                generator = node.generators[depth]
                for item in list(self._value(generator.iter)):
                    self._tick()
                    self._assign(generator.target, item)
                    if all(self._value(c) for c in generator.ifs):
                        expand(depth + 1)

            expand(0)
            self.variables = saved
            return result
        if isinstance(node, ast.Call):
            name = node.func.id
            args = [self._value(a) for a in node.args]
            if any(k.arg is None for k in node.keywords):
                raise ScriptError('Keyword unpacking is not supported')
            kwargs = {k.arg: self._value(k.value) for k in node.keywords}
            if name in self.tools:
                if len(self.calls) >= MAX_TOOL_CALLS:
                    raise ScriptError('Script exceeded its modeling-call limit')
                self.calls.append({'line': node.lineno, 'call': name})
                return self.tools[name](*args, **kwargs)
            return _bounded(self.functions[name](*args, **kwargs))
        raise ScriptError(f'{type(node).__name__} is not supported')


def rectangle(x, y, width, height):
    """Four lines for a rectangle centred on (x, y)."""
    a, b, c, d = ((x - width / 2, y - height / 2), (x + width / 2, y - height / 2),
                  (x + width / 2, y + height / 2), (x - width / 2, y + height / 2))
    return [{'kind': 'line', 'x1': p[0], 'y1': p[1], 'x2': q[0], 'y2': q[1]}
            for p, q in ((a, b), (b, c), (c, d), (d, a))]


def circle(x, y, radius):
    return [{'kind': 'circle', 'x': x, 'y': y, 'radius': radius}]


def polygon(points):
    """Closed polyline through [x, y] points."""
    if len(points) < 3:
        raise ValueError('A polygon needs at least three points')
    return [{'kind': 'line', 'x1': p[0], 'y1': p[1], 'x2': q[0], 'y2': q[1]}
            for p, q in zip(points, list(points[1:]) + [points[0]])]


HELPERS = {'rectangle': rectangle, 'circle': circle, 'polygon': polygon}

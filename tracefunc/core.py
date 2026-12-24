r"""Line-by-line Python execution tracing with hit counts and per-variable snapshots via `sys.monitoring`.

Call `tracefunc(fn, *args, **kwargs)` to record each executed AST statement (including separate statements on one line and per-iteration comprehension values) along with its hit count and up to 10 sampled `(type_name, repr_str)` values per variable. Pass `target_func` to trace calls to a specific inner function along with their call stack from `fn`.

```{python}
def _demo(n):
    total = sum(i * i for i in range(n))
    return total

traces = tracefunc(_demo, 4)
assert traces.exc is None and traces[0][1]["return total"][0] == 1
```

If `fn` raises, `tracefunc` stores the exception on `res.exc` and returns all traces gathered before the failure. Raises `RuntimeError` on Python < 3.12 and `ValueError` or `OSError` when source code for the target function cannot be read.
"""
# - order: 1
# - title: Tracing API

from itertools import accumulate
import ast, builtins, dis, inspect, os, sys, sysconfig, textwrap

__all__ = ['tracefunc', 'TraceResults']


class TraceResults(list):
    "Result of `tracefunc`: a list of `(stack_str, trace_dict)` per-call tuples; `exc` holds the exception `fn` raised, if any."
    exc = None


def tracefunc(
    fn, /, *args,
    target_func=None,      # Function whose calls are recorded (defaults to `fn`)
    incl_unhit:bool=False, # Include lines with 0 hits in each trace dict?
    **kwargs               # Keyword arguments forwarded to `fn`
) -> TraceResults:         # Up to 10 `(stack_str, trace_dict)` entries, with `exc` set if `fn` raised
    "Trace `fn(*args, **kwargs)` via `sys.monitoring`, returning a `TraceResults` list of `(stack_str, trace_dict)` pairs."
    if sys.version_info < (3, 12): raise RuntimeError("tracefunc requires Python 3.12+ (sys.monitoring instruction events).")
    stack_anchor = fn.__code__ if target_func is not None else None
    mon = _Monitor(fn if target_func is None else target_func, stack_anchor)
    exc = mon.run(fn, args, kwargs)
    res = TraceResults((stack, {k: (v["count"], v["vars"]) for k, v in data.items() if v["count"] or incl_unhit}) for stack,data in mon.calls)
    res.exc = exc
    return res

_comp_node_types = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_comp_code_names = {"<listcomp>", "<setcomp>", "<dictcomp>", "<genexpr>"}
_line_node_types = (ast.stmt, ast.ExceptHandler, ast.match_case) + _comp_node_types
_iter_opnames = {"LIST_APPEND", "SET_ADD", "MAP_ADD", "YIELD_VALUE"}
_MAX_SAMPLES = 10
_MAX_CALLS = 10

class _NameCollector(ast.NodeVisitor):
    "Collect identifier names for one AST line node without descending into nested line nodes, lambdas, or inner comprehensions."
    def __init__(self, root_node): self.root_node, self.names = root_node, set()

    def visit_Name(self, node): self.names.add(node.id)
    def visit_Global(self, node): self.names.update(node.names)
    visit_Nonlocal = visit_Global

    def visit(self, node):
        if node is not self.root_node and isinstance(node, (_line_node_types, ast.Lambda)): return
        super().visit(node)

    def visit_FunctionDef(self, node):
        self.names.add(node.name)
        self.generic_visit(node)
    visit_AsyncFunctionDef = visit_ClassDef = visit_FunctionDef

    def visit_ExceptHandler(self, node):
        if node.name: self.names.add(node.name)
        self.generic_visit(node)

    def visit_Import(self, node):
        for a in node.names: self.names.add(a.asname or a.name.partition('.')[0])
    visit_ImportFrom = visit_Import

class _LineInfo:
    def __init__(self, key, vars, span): self.key, self.vars, self.span = key, vars, span

def _line_nodes(root):
    for child in ast.iter_child_nodes(root):
        if isinstance(child, _line_node_types): yield child
        yield from _line_nodes(child)

def _find_target_node(target_func):
    try: src_lines, block_first_lineno = inspect.getsourcelines(target_func)
    except (OSError, TypeError) as e: raise ValueError("requires a Python function with retrievable source code.") from e
    src = textwrap.dedent("".join(src_lines))
    nonblank = [ln for ln in src_lines if ln.strip()]
    base_indent = min((len(ln) - len(ln.lstrip(" \t")) for ln in nonblank), default=0)
    want_rel = target_func.__code__.co_firstlineno - block_first_lineno + 1
    root = None
    for n in ast.parse(src).body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == target_func.__name__:
            if getattr(n, "lineno", None) == want_rel: return src, block_first_lineno, base_indent, n
            root = root or n
    if root is None: raise ValueError("Could not locate function definition in retrieved source.")
    return src, block_first_lineno, base_indent, root

def _analyze_target(target_func):
    "Parse `target_func` source into `_LineInfo` entries and line-to-id lookup maps."
    src, block_first_lineno, base_indent, root = _find_target_node(target_func)
    # AST and bytecode columns both count UTF-8 bytes, not characters.
    lines_text = src.encode()
    lines = lines_text.splitlines(keepends=True)
    offsets = list(accumulate(map(len, lines), initial=0))

    def pos(node):
        if not isinstance(node, ast.match_case): return node.lineno,node.col_offset
        # Only the pattern has coordinates. Include the case keyword and opening parentheses.
        ln = node.pattern.lineno
        while not lines[ln-1].lstrip().startswith(b'case'): ln -= 1
        line = lines[ln-1]
        return ln,len(line)-len(line.lstrip())

    def absolute(ln, col): return block_first_lineno + ln - 1, base_indent + col
    def idx(ln, col): return offsets[ln-1] + col

    infos, keys, stmts, comps = [], set(), {}, {}
    for node in _line_nodes(root):
        start = pos(node)
        body = node.cases if isinstance(node, ast.Match) else getattr(node, 'body', None)
        end = pos(body[0]) if body else (node.end_lineno, node.end_col_offset)
        key = lines_text[idx(*start):idx(*end)].decode().strip()
        if isinstance(node, ast.GeneratorExp) and not key.startswith('('): key = f'({key})'
        while key in keys: key += " "
        keys.add(key)
        collector = _NameCollector(node)
        collector.visit(node)
        a,b = absolute(*start),absolute(*end)
        tmap = comps if isinstance(node, _comp_node_types) else stmts
        for ln in range(a[0], b[0]+1): tmap.setdefault(ln, []).append(len(infos))
        infos.append(_LineInfo(key, tuple(sorted(collector.names)), (a,b)))

    def span_key(i):
        a,b = infos[i].span
        return b[0]-a[0], b[1]-a[1]
    for ids in (*stmts.values(), *comps.values()): ids.sort(key=span_key)
    return infos, stmts, comps

def _describe(value, max_len=50):
    try: r = repr(value)
    except Exception as e: r = f"<repr-error {type(e).__name__}: {e}>"
    if len(r) > max_len: r = r[:max(0, max_len - 3)] + "..."
    return (type(value).__name__, r)

def _lookup_name(name, frame):
    if name in frame.f_locals: return frame.f_locals[name]
    if name in frame.f_globals: return frame.f_globals[name]
    b = frame.f_builtins
    if isinstance(b, dict) and name in b: return b[name]
    if hasattr(builtins, name): return getattr(builtins, name)
    raise NameError(name)

def _path_replacements():
    repls = []
    if venv := os.environ.get("VIRTUAL_ENV"): repls.append((os.path.realpath(venv), "$VIRTUAL_ENV"))
    if home := os.path.expanduser("~"): repls.append((os.path.realpath(home), "~"))
    for p, label in ((sys.prefix, "$PYTHON_PREFIX"), (getattr(sys, "base_prefix", None), "$PYTHON_BASE"),
        (getattr(sys, "exec_prefix", None), "$PYTHON_EXEC_PREFIX"), (getattr(sys, "base_exec_prefix", None), "$PYTHON_BASE_EXEC_PREFIX")):
        if p: repls.append((os.path.realpath(p), label))
    paths = sysconfig.get_paths()
    for key, label in (("purelib", "$SITE_PACKAGES"), ("platlib", "$PLAT_SITE_PACKAGES"), ("stdlib", "$PYTHON_STDLIB"), ("platstdlib", "$PYTHON_PLAT_STDLIB")):
        if key in paths: repls.append((os.path.realpath(paths[key]), label))
    repls.sort(key=lambda x: len(x[0]), reverse=True)
    return repls

def _stack_str(frame, stack_anchor, stack_base, repls):
    if stack_anchor is None: return ""
    frames = []
    while frame:
        frames.append(frame)
        frame = frame.f_back
    frames.reverse()
    for i, fr in enumerate(frames):
        if fr.f_code is stack_anchor:
            frames = frames[i:]
            break
    else: return ""
    def _shorten(path):
        if stack_base and path.startswith(stack_base + os.sep): return os.path.relpath(path, stack_base)
        if not os.path.isabs(path): return path
        for base, label in repls:
            if path == base or path.startswith(base + os.sep): return label + path[len(base):]
        return path
    return "\n".join(f"{getattr(fr.f_code, 'co_qualname', fr.f_code.co_name)} ({_shorten(fr.f_code.co_filename)}:{fr.f_lineno})" for fr in frames)

def _lookup_id(lines, line_map, pos):
    for i in line_map.get(pos[0], ()):
        start,end = lines[i].span
        if start <= pos < end: return i

def _code_tree(code):
    yield code
    for child in code.co_consts:
        if inspect.iscode(child): yield from _code_tree(child)

class _Monitor:
    "Hold per-run monitoring state and callbacks for one tracefunc invocation."
    def __init__(self, target_func, stack_anchor):
        self.lines, self.stmts, self.comps = _analyze_target(target_func)
        self.target = target_func.__code__
        self.stack_anchor = stack_anchor
        self.stack_base = os.path.dirname(stack_anchor.co_filename) if stack_anchor else None
        self.repls = _path_replacements() if stack_anchor else []
        self.calls, self.frames, self.locations = [], {}, {}

    def _locations(self, code):
        "Map bytecode offsets to statement and comprehension indices once per code object."
        positions,iterations = {},set()
        for ins in dis.get_instructions(code):
            if ins.opname in _iter_opnames: iterations.add(ins.offset)
            p = ins.positions
            if p.lineno is not None and p.col_offset is not None: positions[ins.offset] = p.lineno,p.col_offset
        if code.co_name in _comp_code_names:
            for pos in positions.values():
                if (idx := _lookup_id(self.lines, self.comps, pos)) is not None:
                    return {off:(None,idx) for off in iterations}
            return {}
        return {off:(_lookup_id(self.lines, self.stmts, pos), _lookup_id(self.lines, self.comps, pos) if off in iterations else None)
                for off,pos in positions.items()}

    def _snapshot(self, data, line_id, frame):
        info = self.lines[line_id]
        entry = data[info.key]
        entry["count"] += 1
        if entry["count"] > _MAX_SAMPLES: return
        for name,samples in entry["vars"].items():
            try: samples.append(_describe(_lookup_name(name, frame)))
            except Exception: samples.append(("NameError", "<unavailable>"))

    def on_start(self, code, offset):
        frame = sys._getframe(1)
        if code is self.target:
            if len(self.calls) >= _MAX_CALLS: return
            data = {info.key: {"count": 0, "vars": {v: [] for v in info.vars}} for info in self.lines}
            self.calls.append((_stack_str(frame, self.stack_anchor, self.stack_base, self.repls), data))
        else:
            if not (parent := self.frames.get(id(frame.f_back))): return
            data = parent[0]
        if code not in self.locations: self.locations[code] = self._locations(code)
        self.frames[id(frame)] = data,None

    def on_end(self, code, offset, _arg):
        if code not in self.locations: return
        frame = sys._getframe(1)
        if not (state := self.frames.pop(id(frame), None)): return
        data,prev = state
        if prev is not None: self._snapshot(data, prev, frame)

    def on_instruction(self, code, offset):
        frame = sys._getframe(1)
        if not (state := self.frames.get(id(frame))): return
        data,prev = state
        cur,comp = self.locations[code].get(offset, (None,None))
        if comp is not None: self._snapshot(data, comp, frame)
        if cur is None or cur == prev: return
        if prev is not None: self._snapshot(data, prev, frame)
        self.frames[id(frame)] = data,cur

    def run(self, fn, args, kwargs):
        mon = sys.monitoring
        ev = mon.events
        codes = tuple(_code_tree(self.target))
        callbacks = {ev.PY_START:self.on_start, ev.PY_RETURN:self.on_end, ev.PY_UNWIND:self.on_end, ev.INSTRUCTION:self.on_instruction}
        for tid in range(6):
            try: mon.use_tool_id(tid, "tracefunc")
            except ValueError: continue
            break
        else: raise RuntimeError("tracefunc could not acquire a sys.monitoring tool id.")
        try:
            for event,cb in callbacks.items(): mon.register_callback(tid, event, cb)
            mon.set_events(tid, ev.PY_UNWIND)
            for code in codes: mon.set_local_events(tid, code, ev.INSTRUCTION | ev.PY_START | ev.PY_RETURN)
            try: fn(*args, **kwargs)
            except Exception as e: return e
        finally:
            mon.set_events(tid, ev.NO_EVENTS)
            for code in codes: mon.set_local_events(tid, code, ev.NO_EVENTS)
            for event in callbacks: mon.register_callback(tid, event, None)
            mon.free_tool_id(tid)


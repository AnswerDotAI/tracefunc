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
    res = TraceResults((st.stack, {k: (v["count"], v["vars"]) for k, v in st.data.items() if v["count"] or incl_unhit}) for st in mon.calls)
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

    def _root_only(fn): return lambda self, node, *a, **k: None if node is not self.root_node else fn(self, node, *a, **k)

    @_root_only
    def _visit_named_def(self, node):
        self.names.add(node.name)
        self.generic_visit(node)

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _visit_named_def

    @_root_only
    def visit_ExceptHandler(self, node):
        if isinstance(node.name, str): self.names.add(node.name)
        self.generic_visit(node)

    @_root_only
    def visit_Import(self, node):
        for a in node.names: self.names.add(a.asname or a.name.split(".")[0])

    @_root_only
    def visit_ImportFrom(self, node):
        for a in node.names: self.names.add(a.asname or a.name)

    def generic_visit(self, node):
        if node is not self.root_node:
            if isinstance(node, (_line_node_types, ast.Lambda)): return
            if isinstance(node, _comp_node_types) and not isinstance(self.root_node, _comp_node_types): return
        super().generic_visit(node)

class _LineInfo:
    def __init__(self, key, vars, span): self.key, self.vars, self.span = key, vars, span

def _header_end_pos(node):
    "End position for a line node: header boundary for compound statements, full span for simple statements and comprehensions."
    if isinstance(node, _comp_node_types): return getattr(node, "end_lineno", node.lineno), getattr(node, "end_col_offset", node.col_offset)
    for attr in ("body", "cases"):
        items = getattr(node, attr, None)
        if isinstance(items, list) and items: return getattr(items[0], "lineno", node.lineno), getattr(items[0], "col_offset", node.col_offset)
    return getattr(node, "end_lineno", node.lineno), getattr(node, "end_col_offset", node.col_offset)

def _to_index(src, line_offsets, n_lines, lineno, col):
    if lineno < 1: return 0
    if lineno > n_lines: return len(src)
    return min(line_offsets[lineno - 1] + max(col, 0), len(src))

def _segment_for(src, line_offsets, n_lines, node):
    start = _to_index(src, line_offsets, n_lines, getattr(node, "lineno", 1), getattr(node, "col_offset", 0))
    end_line, end_col = _header_end_pos(node)
    seg = src[start:_to_index(src, line_offsets, n_lines, end_line, end_col)].rstrip()
    if not seg.strip():
        seg = src[start:_to_index(src, line_offsets, n_lines, getattr(node, "end_lineno", getattr(node, "lineno", 1)), getattr(node, "end_col_offset", getattr(node, "col_offset", 0)))].rstrip()
    seg = seg.strip()
    if not seg and hasattr(ast, "unparse"):
        try: seg = ast.unparse(node).strip()
        except Exception: pass
    if isinstance(node, ast.GeneratorExp) and not (seg.startswith("(") and seg.endswith(")")): return f"({seg})"
    return seg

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
    "Parse `target_func` source into `_LineInfo` entries, line-to-id lookup maps, and source line bounds."
    src, block_first_lineno, base_indent, root = _find_target_node(target_func)
    src_lines_ded = src.splitlines(keepends=True)
    line_offsets = [0]
    for ln in src_lines_ded: line_offsets.append(line_offsets[-1] + len(ln))
    n_lines = len(src_lines_ded)

    line_nodes = []
    def _collect(n):
        for ch in ast.iter_child_nodes(n):
            if isinstance(ch, _line_node_types) and ch is not root: line_nodes.append(ch)
            _collect(ch)
    _collect(root)

    line_infos, used_keys, stmt_map, comp_map = [], set(), {}, {}
    for node in line_nodes:
        if not (seg := _segment_for(src, line_offsets, n_lines, node)): continue
        key = seg
        while key in used_keys: key += " "
        used_keys.add(key)
        collector = _NameCollector(node)
        collector.visit(node)
        sline = block_first_lineno + getattr(node, "lineno", 1) - 1
        scol = base_indent + getattr(node, "col_offset", 0)
        end_line, end_col = _header_end_pos(node)
        eline, ecol = block_first_lineno + end_line - 1, base_indent + end_col
        idx = len(line_infos)
        line_infos.append(_LineInfo(key=key, vars=tuple(sorted(collector.names)), span=(sline, scol, eline, ecol)))
        tmap = comp_map if isinstance(node, _comp_node_types) else stmt_map
        for ln in range(sline, eline + 1): tmap.setdefault(ln, []).append(idx)

    span_key = lambda i: (line_infos[i].span[2] - line_infos[i].span[0], line_infos[i].span[3] - line_infos[i].span[1])
    for ids in (*stmt_map.values(), *comp_map.values()): ids.sort(key=span_key)
    root_sline = block_first_lineno + getattr(root, "lineno", 1) - 1
    root_eline = block_first_lineno + getattr(root, "end_lineno", getattr(root, "lineno", 1)) - 1
    return line_infos, stmt_map, comp_map, root_sline, root_eline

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

def _contains(span, ln, col):
    sl, sc, el, ec = span
    return not (ln < sl or ln > el or (ln == sl and col < sc) or (ln == el and col >= ec))

def _lookup_id(line_infos, line_map, ln, col):
    for i in line_map.get(ln, ()):
        if _contains(line_infos[i].span, ln, col): return i
    return None

class _CallState:
    def __init__(self, data, current_stmt_by_fid, stack): self.data, self.current_stmt_by_fid, self.stack = data, current_stmt_by_fid, stack

class _Monitor:
    "Hold per-run monitoring state and callbacks for one `tracefunc` invocation."
    def __init__(self, target_func, stack_anchor):
        self.line_infos, self.stmt_map, self.comp_map, self.root_sline, self.root_eline = _analyze_target(target_func)
        self.target_code, self.root_filename = target_func.__code__, target_func.__code__.co_filename
        self.stack_anchor = stack_anchor
        self.stack_base = os.path.dirname(stack_anchor.co_filename) if stack_anchor else None
        self.repls = _path_replacements()
        self.pos_cache, self.iter_op_cache, self.calls, self.call_by_fid, self.comp_lineid_by_fid = {}, {}, [], {}, {}

    def _positions_for(self, code):
        return self.pos_cache.setdefault(code, {ins.offset: (pos.lineno, pos.col_offset) for ins in dis.get_instructions(code)
            if (pos := getattr(ins, "positions", None)) and pos.lineno is not None and pos.col_offset is not None})

    def _iter_op_offsets(self, code):
        return self.iter_op_cache.setdefault(code, {ins.offset for ins in dis.get_instructions(code) if ins.opname in _iter_opnames})

    def _in_scope(self, code): return code.co_filename == self.root_filename and self.root_sline <= code.co_firstlineno <= self.root_eline

    def _snapshot(self, call_idx, line_id, frame, *, force=False):
        info = self.line_infos[line_id]
        entry = self.calls[call_idx].data[info.key]
        entry["count"] += 1
        if entry["count"] > _MAX_SAMPLES and not force: return
        vd = entry["vars"]
        for name in info.vars:
            try: vd[name].append(_describe(_lookup_name(name, frame)))
            except Exception: vd[name].append(("NameError", "<unavailable>"))

def _mon_start(self, code, offset):
    if not self._in_scope(code): return
    frame = sys._getframe(1)
    fid, parent = id(frame), frame.f_back
    if parent is not None and (parent_call := self.call_by_fid.get(id(parent))) is not None:
        self.call_by_fid[fid] = parent_call
        self.calls[parent_call].current_stmt_by_fid[fid] = None
    if code is self.target_code:
        if len(self.calls) >= _MAX_CALLS: return
        data = {info.key: {"count": 0, "vars": {v: [] for v in info.vars}} for info in self.line_infos}
        self.calls.append(_CallState(data, {}, _stack_str(frame, self.stack_anchor, self.stack_base, self.repls)))
        call_idx = len(self.calls) - 1
        self.call_by_fid[fid] = call_idx
        self.calls[call_idx].current_stmt_by_fid[fid] = None
        return
    if self.call_by_fid.get(fid) is not None and code.co_name in _comp_code_names:
        for _, (ln, col) in sorted(self._positions_for(code).items()):
            if (line_id := _lookup_id(self.line_infos, self.comp_map, ln, col)) is not None:
                self.comp_lineid_by_fid[fid] = line_id
                break

def _mon_end(self, code, offset, _arg):
    if not self._in_scope(code): return
    frame = sys._getframe(1)
    fid = id(frame)
    if (call_idx := self.call_by_fid.pop(fid, None)) is None: return
    if (prev := self.calls[call_idx].current_stmt_by_fid.pop(fid, None)) is not None: self._snapshot(call_idx, prev, frame)
    self.comp_lineid_by_fid.pop(fid, None)

_Monitor.on_start, _Monitor.on_end = _mon_start, _mon_end

def _mon_instruction(self, code, offset):
    if not self._in_scope(code): return
    frame = sys._getframe(1)
    fid = id(frame)
    if (call_idx := self.call_by_fid.get(fid)) is None: return
    if code.co_name in _comp_code_names:
        if (line_id := self.comp_lineid_by_fid.get(fid)) is not None and offset in self._iter_op_offsets(code):
            self._snapshot(call_idx, line_id, frame)
        return
    if not (pos := self._positions_for(code).get(offset)): return
    ln, col = pos
    if offset in self._iter_op_offsets(code):
        if (comp_id := _lookup_id(self.line_infos, self.comp_map, ln, col)) is not None: self._snapshot(call_idx, comp_id, frame)
    if (cur := _lookup_id(self.line_infos, self.stmt_map, ln, col)) is None: return
    st = self.calls[call_idx]
    prev = st.current_stmt_by_fid.get(fid)
    if prev is None: st.current_stmt_by_fid[fid] = cur
    elif prev != cur:
        self._snapshot(call_idx, prev, frame)
        st.current_stmt_by_fid[fid] = cur

def _mon_run(self, fn, args, kwargs):
    mon = sys.monitoring
    tool_id = None
    for tid in range(16):
        try:
            mon.use_tool_id(tid, "tracefunc")
            tool_id = tid
            break
        except Exception: continue
    if tool_id is None: raise RuntimeError("tracefunc could not acquire a sys.monitoring tool id.")
    ev = mon.events
    mon.set_events(tool_id, ev.INSTRUCTION | ev.PY_START | ev.PY_RETURN | ev.PY_UNWIND)
    mon.register_callback(tool_id, ev.PY_START, self.on_start)
    mon.register_callback(tool_id, ev.PY_RETURN, self.on_end)
    mon.register_callback(tool_id, ev.PY_UNWIND, self.on_end)
    mon.register_callback(tool_id, ev.INSTRUCTION, self.on_instruction)
    exc = None
    try: fn(*args, **kwargs)
    except Exception as e: exc = e
    finally:
        mon.set_events(tool_id, ev.NO_EVENTS)
        mon.free_tool_id(tool_id)
    return exc

_Monitor.on_instruction, _Monitor.run = _mon_instruction, _mon_run


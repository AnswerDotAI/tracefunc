# Tracefunc: AST-level execution tracing via `sys.monitoring`

## Summary

This project provides a single entry point:

```py
tracefunc(fn, *args, target_func=None, **kwargs) -> list[tuple[str, dict[str, tuple[int, dict[str, list[tuple[str, str]]]]]]]
```

It runs the target function under instruction-level monitoring (`sys.monitoring`) and returns a `list` of per-call traces. Each element is a `(stack_str, trace_dict)` tuple where `trace_dict` is keyed by AST-level "lines" (statements and comprehensions), not physical lines in the source file. Each value is:

- `hit_count`: how many times that AST line was executed
- `vars_map`: `{var_name: [(type_name, truncated_repr), ...]}` capturing observed values on each hit, truncated to 50 characters, with up to 10 samples per variable per line.

Key behaviors:

- Multiple statements on one physical line (semicolon-separated) are treated as separate AST lines.
- Compound statements are keyed by their header only (e.g., `for ...:`).
- Comprehensions are treated as their own AST lines and are monitored per iteration.
- Snapshots are recorded after a line finishes, so assignments show updated values.
- Python 3.12+ only (`sys.monitoring` + `PEP 657` instruction positions).

---

## Output shape

- Return type: `list`, length <= 10
- Each element: `(stack_str, trace_dict)`
  - `stack_str`: call stack string with `fn` as the shallowest frame shown (empty when `target_func` is `None`)
  - `trace_dict`: `dict` mapping `AST line` source snippet -> (`hit_count`, `vars_map`)
- One element per call to `target_func` (including recursion). `target_func` defaults to `fn`.

Example value shape:

```py
(
    "main (example.py:10)\nfn (example.py:42)",
    {
        "x = 1": (1, {"x": [("int", "1")]})
    },
)
```

---

## "Line" definition (AST-level)

Traceable "lines" include:

- `ast.stmt` nodes (statements)
- `ast.ExceptHandler` (so `except ...:` is treated as a header line)
- `ast.match_case` (match/case headers)
- `ast.ListComp`, `ast.SetComp`, `ast.DictComp`, `ast.GeneratorExp` (comprehensions)

A single physical line can contain multiple AST statements, which become separate keys.  For compound statements, only the header is used as the key. For comprehensions, the full expression span is used and wrapped as needed (generator expressions are parenthesized in keys).

---

## Static analysis

### Source acquisition

`inspect.getsourcelines(code)` returns the definition that owns the monitored code object. Passing the function instead would follow `__wrapped__` to a different definition.

For a nested function or method, the parser adds an `if True:` line above the definition and subtracts one from `block_first_lineno`. This preserves the original byte columns even when a multiline string starts at column zero on a later line.

### Enumerate AST line nodes

The implementation recursively walks the AST under the function node and collects all nodes of the "line" types listed above, excluding the root function definition itself.

### Span slicing and key creation

- Simple statements and comprehensions use their full node span.
- Compound statements use a header-only span that stops at the first body element.
- Slice the original UTF-8 source at the same byte offsets used to match bytecode positions.
- Duplicate snippets are disambiguated by appending spaces until unique.

### `NameCollector` (variable discovery)

`NameCollector` is a module-level AST visitor used to collect identifier names for a given line node. Rules:

- Do not descend into nested line nodes (they are separate output lines).
- Do not descend into lambdas (separate scope).
- Do not descend into comprehensions unless the root node is the comprehension.
- For `def`/`class` nodes, include the defined name.
- For `import` nodes, include introduced names.
- For `except` handlers, include the exception name and any names referenced in the handler type.

This ensures statement lines record only the names relevant to that statement, while comprehension lines include the internal iteration variables.

---

## Dynamic tracing

### Monitoring scope

`sys.monitoring.set_local_events` enables `PY_START`, `INSTRUCTION` and `PY_RETURN` on the target code object and the code objects nested in its `co_consts`. Each call to the target starts a trace. A nested function, method, class body or generator contributes to its caller's trace when the caller is being traced.

`PY_UNWIND` is global because Python doesn't support it as a local event. The callback ignores untraced frames. Tracefunc clears the events and callbacks before releasing its monitoring ID.

### Call stack capture

Each recorded call includes a `stack_str` captured on call entry. The stack is a newline-joined
list of `qualname (file:line)` frames (so methods include the class name), filtered so `fn` is the
shallowest frame shown (frames above `fn` are omitted). For frames under `fn`'s directory, `file`
is shown relative to that directory. Remaining absolute paths are normalized by replacing the
longest matching prefixes first (e.g., `$SITE_PACKAGES`, `$VIRTUAL_ENV`, `~`, Python prefix paths).
If `target_func` is `None`, `stack_str` is empty.

### Mapping execution position to an AST line

The AST walk visits parents before children. Each physical line has a list of statement spans with their snippet keys. Searching the list in reverse finds the innermost statement containing an instruction’s line and UTF-8 byte column, even when several statements share a line.

On first use of a code object, `_Monitor` reads `dis.get_instructions` and caches the statement and comprehension keys for each bytecode offset.

### Statement transitions and snapshots

Each frame tracks its current statement key. When the key changes, the tracer samples the previous statement’s variables, after any assignments have taken effect. It samples the final statement on `PY_RETURN` or `PY_UNWIND`. Recursive calls share keys but keep separate counts and samples.

### Comprehension handling

CPython marks a comprehension's result instruction (`LIST_APPEND`, `SET_ADD`, `MAP_ADD` or `YIELD_VALUE`) with the position of the element expression. For a dictionary the position starts at the key. Tracefunc indexes those positions separately from statements.

For example, in `[[j for j in range(i)] for i in range(4)]`, the inner append points at `j`. The outer append points at the opening bracket of the inner list. Matching the innermost enclosing comprehension would attribute all ten hits to the inner loop. Matching result positions gives six inner hits and four outer hits.

### Variable value capture

For each line hit (up to 10 samples per variable per line):

1. Resolve names from `frame.f_locals`
2. Else `frame.f_globals`
3. Else `frame.f_builtins`

Values are recorded as (`type_name`, `truncated_repr`). Unavailable values (e.g., `del x`) produce (`NameError`, `"<unavailable>"`).

---

## Behavioral notes and caveats

- Header hit counts for compound statements can be non-obvious because they depend on compiler details; tests generally check presence rather than exact header counts.
- Builtins/globals are included when referenced by name (e.g., `len`, `range`).
- Opcode-level tracing is slower than line-level tracing and intended for debugging, not production.
- `sys.gettrace` is not disturbed; `sys.monitoring` is enabled and cleaned up inside a finally block.

---

## Test suite overview (`pytest`)

The tests emphasize:

- output shape (`list` of `dict`s) and sample formatting
- statement granularity (semicolon splits, one-line loop bodies)
- comprehension tracing (separate line, per-iteration values)
- generator expression key formatting
- nested defs/classes and nested execution
- globals and builtins resolution
- deletion/unavailable values
- duplicate key disambiguation
- sample cap and count growth
- recursion and `target_func` selection
- `NameCollector` behavior in isolation
- stack string capture and call-site differentiation

---

## Opportunities to simplify by changing the specification

If you want to reduce complexity while keeping core utility, the biggest levers are:

1) Treat "line" as physical line
- Use `sys.settrace` `"line"` events, drop instruction mapping.
- Tradeoff: cannot split semicolon-separated statements.

2) Drop per-iteration comprehension snapshots
- Keep comprehension as a single line hit per call.
- Tradeoff: lose iteration values.

3) Record only locals
- Avoid globals/builtins lookup.
- Tradeoff: less context for statements that reference globals or builtins.

4) Store only the last value per variable per line
- Drop sample lists and caps.
- Tradeoff: no history across iterations.

These are optional; the current implementation keeps the full, more precise behavior.

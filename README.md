# tracefunc

`tracefunc` executes a Python function and records which statements ran, how often they ran, and the variable values observed at each hit. It traces AST-level snippets, including separate statements on one physical line and per-iteration values in comprehensions.

The result is a `TraceResults` list of per-call traces. Each entry contains `(stack_str, trace_dict)`:

- `stack_str` shows the call stack with `fn` as the shallowest displayed frame. It is empty when `target_func` is `None`.
- `trace_dict` maps source snippets to `(hit_count, vars_map)`, including samples for individual hits.

Unexecuted statements are omitted unless `incl_unhit=True`. If the function raises, the result still contains the traces collected so far, and its `exc` attribute holds the exception.

## Install

``` sh
pip install tracefunc
```

Requires Python 3.12+ (uses sys.monitoring instruction events).

## How to use

``` python
from tracefunc import tracefunc
from pprint import pprint
```

### Simple function

Here’s a simple example tracing a loop:

``` python
def demo(n):
    total = 0
    for i in range(n): total += i
    return total
```

``` python
def show_res(x):
    for snippet, (hits, vars_map) in x.items():
        print('-', repr(snippet), hits)
        pprint(vars_map)
```

``` python
stack, result = tracefunc(demo, 3, target_func=demo)[0]
print(stack)
show_res(result)
```

    demo (2643322203.py:1)
    - 'total = 0' 1
    {'total': [('int', '0')]}
    - 'for i in range(n):' 4
    {'i': [('int', '0'), ('int', '1'), ('int', '2'), ('int', '2')],
     'n': [('int', '3'), ('int', '3'), ('int', '3'), ('int', '3')],
     'range': [('type', "<class 'range'>"),
               ('type', "<class 'range'>"),
               ('type', "<class 'range'>"),
               ('type', "<class 'range'>")]}
    - 'total += i' 3
    {'i': [('int', '0'), ('int', '1'), ('int', '2')],
     'total': [('int', '0'), ('int', '1'), ('int', '3')]}
    - 'return total' 1
    {'total': [('int', '3')]}

### Multiple statements on one physical line

Semicolon-separated statements are tracked separately.

``` python
def one_liner(): x = 1; y = 2; return x + y

_, res = tracefunc(one_liner)[0]
show_res(res)
```

    - 'x = 1' 1
    {'x': [('int', '1')]}
    - 'y = 2' 1
    {'y': [('int', '2')]}
    - 'return x + y' 1
    {'x': [('int', '1')], 'y': [('int', '2')]}

### Targeted tracing and call stacks

You can trace a specific target function and see the call stack for each call. Stack paths are shown relative to `fn`’s directory when possible.

``` python
def target(x):
    return x + 1

def another(x): return target(x)

def wrapper(n):
    out = []
    for i in range(n): out.append(target(i))
    out.append(another(10))
    return out

for stack, res in tracefunc(wrapper, 2, target_func=target):
    print(stack)
    show_res(res)
```

    wrapper (1041865549.py:8)
    target (1041865549.py:1)
    - 'return x + 1' 1
    {'x': [('int', '0')]}
    wrapper (1041865549.py:8)
    target (1041865549.py:1)
    - 'return x + 1' 1
    {'x': [('int', '1')]}
    wrapper (1041865549.py:9)
    another (1041865549.py:4)
    target (1041865549.py:1)
    - 'return x + 1' 1
    {'x': [('int', '10')]}

### Nested function

Nested definitions appear as statements, and their bodies are traced when called.

``` python
def outer(x):
    def inner(y):
        return x + y
    return inner(5)

_, res = tracefunc(outer, 10)[0]
show_res(res)
```

    - 'def inner(y):' 1
    {'inner': [('function', '<function outer.<locals>.inner>')]}
    - 'return x + y' 1
    {'x': [('int', '10')], 'y': [('int', '5')]}
    - 'return inner(5)' 1
    {'inner': [('function', '<function outer.<locals>.inner>')]}

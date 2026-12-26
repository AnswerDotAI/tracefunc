import os
import sys
import pytest

from tracefunc import tracefunc


pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 12),
    reason="tracefunc requires Python 3.12+ (sys.monitoring instruction events).",
)


GLOB = 10


# ----------------------------
# Sample functions to trace
# ----------------------------

def _basic():
    x = 1
    y = x + 2
    return y


def _comp_expr(n):
    [{j:i for j in range(i)} for i in range(n)]
    return n


def _builtin_global(seq):
    g = GLOB
    n = len(seq)
    return g + n


def _del_var():
    x = 1
    del x
    return 0


def _dupes():
    x = 1
    x = 1
    return x


def _many_hits():
    x = 0
    for i in range(20):
        x += i
    return x


def _class_and_method():
    class C:
        y = 7

        def inc(self, z):
            t = z + self.y
            return t

    c = C()
    r = c.inc(5)
    return r


def _raises():
    x = 1
    raise ValueError("boom")


def _first_call_demo(n):
    total = 0
    for i in range(n): total += i
    return total


def _targeted_inner(x):
    y = x + 1
    return y


def _wrapper_calls_target_two_places():
    _targeted_inner(10)
    _targeted_inner(1)


class _StackClass:
    def inc(self, x):
        return x + 1


def _wrapper_calls_method(x):
    obj = _StackClass()
    return obj.inc(x)


def test_tracefunc_preserves_trace_on_success():
    before = sys.gettrace()
    (stack, result), = tracefunc(_basic)
    assert sys.gettrace() is before and stack == ""
    assert result["y = x + 2"] == (1, {"x": [("int", "1")], "y": [("int", "3")]})


def test_match_and_non_ascii_columns():
    def choose(π):
        match π:
            case (
                casey
            ): v = 'λ'; return v
    _,trace = tracefunc(choose, 1, incl_unhit=True)[0]
    match, case, assign, ret = trace
    assert (match, ' '.join(case.split()), assign, ret) == ('match π:', 'case ( casey ):', "v = 'λ'", 'return v')
    assert trace[case][1]['casey'] == [('int', '1')]
    assert trace['return v'][0] == 1

def test_traces_wrappers_own_source():
    from functools import wraps
    @wraps(_basic)
    def wrapped():
        text = """first
second"""
        return text
    _,trace = tracefunc(wrapped)[0]
    assert trace['return text'][0] == 1
    def factory(): return lambda x: x+1
    with pytest.raises(ValueError): tracefunc(factory(), 2)

def test_nested_comprehension_hits():
    _, res = tracefunc(_comp_expr, 4)[0]
    expr = "[{j:i for j in range(i)} for i in range(n)]"
    assert len(res) == 4
    assert res[expr] == (1, {})
    outer, outer_vars = res[expr + " "]
    inner, inner_vars = res["{j:i for j in range(i)}"]
    assert outer == 4 and [v for _,v in outer_vars["i"]] == ["0", "1", "2", "3"]
    assert inner == 6 and [v for _,v in inner_vars["j"]] == ["0", "0", "1", "0", "1", "2"]


def test_generator_snapshots():
    def total(): return sum(i for i in range(3))
    _, trace = tracefunc(total)[0]
    count, values = trace['(i for i in range(3))']
    assert count == 3 and values['i'] == [('int', str(i)) for i in range(3)]

def test_calls_past_limit_do_not_count_towards_parent():
    def recurse(n):
        if n: return recurse(n-1)
        return None
    calls = tracefunc(recurse, 10)
    assert len(calls) == 10
    assert all('return None' not in trace for _,trace in calls)

def test_records_builtins_and_globals_as_variables():
    _, res = tracefunc(_builtin_global, [1, 2, 3])[0]
    assert res["g = GLOB"] == (1, {"GLOB": [("int", "10")], "g": [("int", "10")]})
    _, values = res["n = len(seq)"]
    assert values["n"] == [("int", "3")]
    assert values["seq"] == [("list", "[1, 2, 3]")]
    assert values["len"][0][0] in {"builtin_function_or_method", "builtin_function"}


def test_deleting_a_variable_records_unavailable_value():
    _, res = tracefunc(_del_var)[0]
    assert res["del x"] == (1, {"x": [("NameError", "<unavailable>")]})


def test_duplicate_source_lines_are_disambiguated_with_unique_keys():
    _, res = tracefunc(_dupes)[0]
    assignments = [v for k,v in res.items() if k.strip() == "x = 1"]
    assert assignments == [(1, {"x": [("int", "1")]})] * 2


def test_max_10_samples_per_line_but_count_keeps_growing():
    _, res = tracefunc(_many_hits)[0]
    count, values = res["x += i"]
    assert count == 20
    assert [int(v) for _,v in values["i"]] == list(range(10))
    assert [int(v) for _,v in values["x"]] == [0, 1, 3, 6, 10, 15, 21, 28, 36, 45]


def test_traces_class_body_and_method_body_when_method_is_called():
    _, res = tracefunc(_class_and_method)[0]
    _, cls = res["class C:"]
    _, method = res["def inc(self, z):"]
    _, values = res["t = z + self.y"]
    assert cls["C"][0][0] == "type" and method["inc"][0][0] == "function"
    assert res["y = 7"] == (1, {"y": [("int", "7")]})
    assert values["self"][0][0] == "C"
    assert values["z"] == [("int", "5")]
    assert values["t"] == [("int", "12")]
    assert res["return t"] == (1, {"t": [("int", "12")]})


def test_exception_returns_traces_and_restores_trace():
    before = sys.gettrace()

    res = tracefunc(_raises)

    assert sys.gettrace() is before
    assert isinstance(res.exc, ValueError)
    _, trace = res[0]
    c_x, v_x = trace["x = 1"]
    assert c_x == 1 and v_x["x"] == [("int", "1")]


def test_first_call_records_hits_and_second_call_is_consistent():
    _, res1 = tracefunc(_first_call_demo, 3)[0]
    _, res2 = tracefunc(_first_call_demo, 3)[0]

    c_total, _ = res1["total = 0"]
    c_for, _ = res1["for i in range(n):"]
    c_add, _ = res1["total += i"]
    c_ret, _ = res1["return total"]
    assert (c_total, c_add, c_ret) == (1, 3, 1)
    assert c_for >= 3

    assert res1 == res2


def test_stack_traces_include_target_and_show_two_call_sites():
    res_list = tracefunc(_wrapper_calls_target_two_places, target_func=_targeted_inner)
    assert len(res_list) == 2
    stacks = [entry[0] for entry in res_list]
    assert len(set(stacks)) == 2
    base_dir = os.path.dirname(__file__)
    for stack in stacks:
        lines = stack.splitlines()
        assert lines[-1].startswith("_targeted_inner (")
        assert any("_wrapper_calls_target_two_places (" in line for line in lines)
        assert base_dir not in stack


def test_stack_traces_include_class_name_for_methods():
    res_list = tracefunc(_wrapper_calls_method, 3, target_func=_StackClass.inc)
    assert len(res_list) == 1
    stack = res_list[0][0]
    assert any(line.startswith("_StackClass.inc (") for line in stack.splitlines())

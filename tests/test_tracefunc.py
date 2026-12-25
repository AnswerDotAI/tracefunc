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
    [i for i in range(n)]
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


# ----------------------------
# Helpers
# ----------------------------

def _assert_shape(call_res):
    assert isinstance(call_res, dict)
    for key, (count, variables) in call_res.items():
        assert isinstance(key, str) and isinstance(count, int) and count >= 0
        assert isinstance(variables, dict)
        for name, samples in variables.items():
            assert isinstance(name, str) and isinstance(samples, list)
            assert len(samples) == min(count, 10)
            for tname, r in samples:
                assert isinstance(tname, str) and isinstance(r, str) and len(r) <= 50


# ----------------------------
# Tests
# ----------------------------

def test_tracefunc_returns_list_shape_and_restores_trace_on_success():
    before = sys.gettrace()
    res_list = tracefunc(_basic)
    after = sys.gettrace()
    assert after is before  # must not disturb sys.settrace users (coverage/debugger)

    assert isinstance(res_list, list)
    assert len(res_list) == 1
    stack, call_res = res_list[0]
    assert stack == ""
    _assert_shape(call_res)


def test_match_and_non_ascii_columns():
    def choose(π):
        match π:
            case 1: v = 'λ'; return v
    _,trace = tracefunc(choose, 1, incl_unhit=True)[0]
    assert list(trace) == ['match π:', 'case 1:', "v = 'λ'", 'return v']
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

def test_comprehension_expression_statement_now_records_the_comprehension_line():
    _, res = tracefunc(_comp_expr, 4)[0]

    # Now: Expr stmt + comprehension node + return
    assert len(res) == 3

    # Expr(ListComp) statement itself has no vars (we don't descend into comp for that stmt).
    count_stmt, vars_stmt = res["[i for i in range(n)]"]
    assert count_stmt == 1
    assert vars_stmt == {}

    # The comprehension node line is separate and shows internal i iteration values.
    count_comp, vars_comp = res["[i for i in range(n)] "]
    assert count_comp == 4
    assert "i" in vars_comp
    assert [t[1] for t in vars_comp["i"]] == ["0", "1", "2", "3"]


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

    assert len(res) == 3

    # g = GLOB
    c1, v1 = res["g = GLOB"]
    assert c1 == 1
    assert set(v1) == {"GLOB", "g"}
    assert v1["GLOB"] == [("int", "10")]
    assert v1["g"] == [("int", "10")]

    # n = len(seq)
    c2, v2 = res["n = len(seq)"]
    assert c2 == 1
    assert set(v2) == {"len", "n", "seq"}
    assert v2["n"] == [("int", "3")]
    assert v2["seq"][0][0] == "list"
    assert v2["len"][0][0] in {"builtin_function_or_method", "builtin_function"}  # impl-dependent


def test_deleting_a_variable_records_unavailable_value():
    _, res = tracefunc(_del_var)[0]

    assert len(res) == 3

    # del x should record x as unavailable after deletion.
    c, v = res["del x"]
    assert c == 1
    assert set(v) == {"x"}
    assert v["x"] == [("NameError", "<unavailable>")]


def test_duplicate_source_lines_are_disambiguated_with_unique_keys():
    _, res = tracefunc(_dupes)[0]

    assert len(res) == 3

    # Two distinct keys whose .strip() is the same text.
    keys = [k for k in res.keys() if k.strip() == "x = 1"]
    assert len(keys) == 2
    assert keys[0] != keys[1]

    # Both should have count==1 and record x.
    for k in keys:
        count, vars_map = res[k]
        assert count == 1
        assert set(vars_map) == {"x"}
        assert vars_map["x"] == [("int", "1")]


def test_max_10_samples_per_line_but_count_keeps_growing():
    _, res = tracefunc(_many_hits)[0]

    # x = 0, for..., x += i, return x
    assert len(res) == 4

    count, vars_map = res["x += i"]
    assert count == 20
    assert set(vars_map) == {"i", "x"}

    # Only first 10 samples kept.
    assert len(vars_map["i"]) == 10
    assert len(vars_map["x"]) == 10

    # i samples should be 0..9 (snapshotted after the statement each iteration).
    assert [t[1] for t in vars_map["i"]] == [str(i) for i in range(10)]

    # x values after each of first 10 increments: 0,1,3,6,10,15,21,28,36,45
    expected = [0, 1, 3, 6, 10, 15, 21, 28, 36, 45]
    assert [int(t[1]) for t in vars_map["x"]] == expected


def test_traces_class_body_and_method_body_when_method_is_called():
    _, res = tracefunc(_class_and_method)[0]

    # Outer: class C, c=..., r=..., return r (4)
    # Class body: y=..., def inc (2)
    # Method body: t=..., return t (2)
    assert len(res) == 8

    # Class header line exists and is hit.
    c_cls, v_cls = res["class C:"]
    assert c_cls == 1
    assert set(v_cls) == {"C"}
    assert v_cls["C"] and v_cls["C"][0][0] == "type"

    # Class body assignment hit once.
    c_y, v_y = res["y = 7"]
    assert c_y == 1
    assert set(v_y) == {"y"}
    assert v_y["y"] == [("int", "7")]

    # Method def line hit once (definition executed during class body execution).
    c_def, v_def = res["def inc(self, z):"]
    assert c_def == 1
    assert set(v_def) == {"inc"}
    assert v_def["inc"] and v_def["inc"][0][0] == "function"

    # Method body is traced when called.
    c_t, v_t = res["t = z + self.y"]
    assert c_t == 1
    assert set(v_t) == {"self", "t", "z"}
    assert v_t["z"] == [("int", "5")]
    assert v_t["t"] == [("int", "12")]
    assert v_t["self"][0][0] == "C"  # instance type name

    c_ret, v_ret = res["return t"]
    assert c_ret == 1
    assert set(v_ret) == {"t"}
    assert v_ret["t"] == [("int", "12")]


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

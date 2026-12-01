"""求解器与兜底逻辑的单元测试。

运行: python -m pytest tests/ -q
（本机无 pytest 时也可直接执行: python tests/test_solver.py）
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.solver import Endpoint, fallback_balance, solve_assignment  # noqa: E402


def ep(eid, zone, cap=100.0, ready=True):
    return Endpoint(id=eid, zone=zone, capacity=cap, ready=ready)


def test_all_local_assignment_zero_cross_zone():
    """每区都有足够本地端点时，最优解跨区速率应为 0。"""
    eps = [ep("a1", "A"), ep("a2", "A"), ep("b1", "B"), ep("c1", "C")]
    plan = solve_assignment({"A": 50.0, "B": 40.0, "C": 30.0}, eps)
    assert plan is not None
    assert plan.cross_zone_rate == 0.0
    assert plan.endpoint_zone["a1"] == "A"
    assert plan.endpoint_zone["b1"] == "B"
    assert plan.endpoint_zone["c1"] == "C"


def test_cross_zone_needed_and_minimized():
    """B 区没有本地端点，必须借调；选择借调数量/跨区速率最低的方案。"""
    eps = [ep("a1", "A"), ep("a2", "A"), ep("a3", "A"), ep("c1", "C")]
    rates = {"A": 100.0, "B": 50.0, "C": 100.0}
    plan = solve_assignment(rates, eps)
    assert plan is not None
    # B 的 50 速率全部来自跨区；A、C 可本地化 => 跨区恰为 50
    assert abs(plan.cross_zone_rate - 50.0) < 1e-9
    b_eps = plan.zone_endpoints["B"]
    assert len(b_eps) == 1  # 一个容量 100 的端点即可承载 50，无需多借
    assert all(plan.endpoint_load[eid] <= 100 + 1e-9 for eid in plan.endpoint_load)


def test_infeasible_when_capacity_too_small():
    eps = [ep("a1", "A", cap=10.0), ep("b1", "B", cap=10.0)]
    assert solve_assignment({"A": 100.0, "B": 100.0}, eps) is None


def test_share_evenly_and_capacity_boundary():
    """均摊负载等于容量边界时视为可行。"""
    eps = [ep("a1", "A", cap=50.0), ep("a2", "A", cap=50.0)]
    plan = solve_assignment({"A": 100.0}, eps)
    assert plan is not None
    assert abs(plan.zone_share["A"] - 50.0) < 1e-9


def test_unready_endpoints_excluded():
    eps = [ep("a1", "A", ready=False), ep("b1", "B"), ep("b2", "B")]
    plan = solve_assignment({"A": 50.0, "B": 50.0}, eps)
    assert plan is not None
    assert "a1" not in plan.endpoint_zone
    # A 区只能借用 B 区端点 => 存在跨区流量
    assert plan.cross_zone_rate > 0
    assert all(eid in ("b1", "b2") for eid in plan.endpoint_zone)


def test_no_ready_returns_none():
    eps = [ep("a1", "A", ready=False)]
    assert solve_assignment({"A": 50.0}, eps) is None


def test_zero_rate_zones_get_no_endpoints():
    eps = [ep("a1", "A"), ep("b1", "B")]
    plan = solve_assignment({"A": 50.0, "B": 0.0}, eps)
    assert plan is not None
    assert plan.zone_endpoints["B"] == []
    assert all(z == "A" for z in plan.endpoint_zone.values())


def test_every_ready_endpoint_assigned_when_traffic_exists():
    eps = [ep(f"e{i}", "A") for i in range(10)]
    plan = solve_assignment({"A": 30.0}, eps)
    assert plan is not None
    assert len(plan.endpoint_zone) == 10
    assert abs(plan.zone_share["A"] - 3.0) < 1e-9


def test_fallback_marks_overload():
    eps = [ep("a1", "A", cap=10.0), ep("b1", "B", cap=100.0)]
    fb = fallback_balance({"A": 100.0, "B": 100.0}, eps, "infeasible")
    assert fb["mode"] == "fallback"
    assert fb["reachable"] is True
    assert fb["endpoint_load"]["a1"] == 100.0
    assert fb["overloaded"] == ["a1"]
    # A 的 100 速率发到 B 区端点属于跨区
    cross_items = [x for z in fb["per_zone"].values() for x in z if x["cross_zone"]]
    assert cross_items


def test_fallback_unreachable_without_ready_endpoints():
    fb = fallback_balance({"A": 100.0}, [ep("a1", "A", ready=False)], "computing")
    assert fb["reachable"] is False
    assert fb["endpoint_load"] == {}


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"PASS {fn.__name__}")
    print(f"\n{len(fns)} tests passed")


if __name__ == "__main__":
    _run_all()

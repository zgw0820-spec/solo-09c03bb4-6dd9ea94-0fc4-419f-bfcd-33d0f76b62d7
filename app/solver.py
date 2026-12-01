"""拓扑路由核心求解逻辑（纯函数，无状态，便于单元测试）。

业务规则
--------
1. 每个 *就绪* 端点必须分配给一个 *有流量*（请求速率 > 0）的来源区；
2. 某来源区的请求速率在分给它的所有端点之间均摊；
3. 端点均摊到的负载不得超过其承载上限；
4. 在所有可行分配中，选择 *跨区请求速率总和最低* 的一种。

规模上限：来源区 <= 3、就绪端点 <= 10，
最坏 3^10 = 59049 种分配，DFS + 最优值剪枝即可在毫秒级枚举完。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

MAX_ZONES = 3
MAX_ENDPOINTS = 10


class ValidationError(ValueError):
    """导入/配置数据不合法。"""


@dataclass(frozen=True)
class Endpoint:
    id: str
    zone: str
    capacity: float
    ready: bool = True


@dataclass
class AssignmentPlan:
    """一次成功求解的结果（hints 模式）。"""

    mode: str = "hints"
    feasible: bool = True
    # endpoint_id -> 来源区
    endpoint_zone: Dict[str, str] = field(default_factory=dict)
    # 来源区 -> [endpoint_id]
    zone_endpoints: Dict[str, List[str]] = field(default_factory=dict)
    # endpoint_id -> 均摊负载
    endpoint_load: Dict[str, float] = field(default_factory=dict)
    # 来源区 -> 单端点均摊负载
    zone_share: Dict[str, float] = field(default_factory=dict)
    cross_zone_rate: float = 0.0
    total_rate: float = 0.0


def solve_assignment(
    zone_rates: Dict[str, float],
    endpoints: List[Endpoint],
) -> Optional[AssignmentPlan]:
    """寻找满足全部约束且跨区速率最低的分配；无解返回 None。"""

    ready = [e for e in endpoints if e.ready]
    active_zones = [z for z, r in zone_rates.items() if r > 0]
    total_rate = sum(zone_rates.values())

    # 没有就绪端点 / 没有任何流量：不存在可求解的分配
    if not ready or not active_zones:
        return None

    cap = {e.id: e.capacity for e in ready}
    ezone = {e.id: e.zone for e in ready}
    ep_ids = [e.id for e in ready]

    best_cost: Optional[float] = None
    best_assignment: Optional[List[str]] = None
    current: List[str] = []

    def dfs(i: int, groups: Dict[str, List[str]], cost: float) -> None:
        nonlocal best_cost, best_assignment
        # 注意：不能在入口处按 cost >= best_cost 剪枝——同代价分支的可行性
        # 只有走到叶节点才能判定，必须让同代价分支全部参与可行性比较。
        if i == len(ep_ids):
            for z in active_zones:
                if not groups[z]:  # 有流量的区一个端点都没分到 => 不可行
                    return
            # 校验容量约束
            for z in active_zones:
                share = zone_rates[z] / len(groups[z])
                for eid in groups[z]:
                    if share > cap[eid] + 1e-9:
                        return
            # 仅当严格更优才替换；同代价保留先找到的分配（结果确定）
            if best_cost is None or cost < best_cost - 1e-9:
                best_cost = cost
                best_assignment = list(current)
            return

        eid = ep_ids[i]
        for z in active_zones:
            added = zone_rates[z] if ezone[eid] != z else 0.0
            # 跨区代价单调不减：严格高于已知最优的分支可直接舍弃，
            # 同代价分支必须保留（可行性在叶节点才知道）
            if best_cost is not None and cost + added > best_cost:
                continue
            current.append(z)
            groups[z].append(eid)
            dfs(i + 1, groups, cost + added)
            groups[z].pop()
            current.pop()

    dfs(0, {z: [] for z in active_zones}, 0.0)

    if best_assignment is None:
        return None

    endpoint_zone = dict(zip(ep_ids, best_assignment))
    zone_endpoints: Dict[str, List[str]] = {z: [] for z in zone_rates}
    for eid, z in endpoint_zone.items():
        zone_endpoints[z].append(eid)

    endpoint_load: Dict[str, float] = {}
    zone_share: Dict[str, float] = {}
    cross = 0.0
    for z in active_zones:
        share = zone_rates[z] / len(zone_endpoints[z])
        zone_share[z] = share
        for eid in zone_endpoints[z]:
            endpoint_load[eid] = share
            if ezone[eid] != z:
                cross += share

    return AssignmentPlan(
        endpoint_zone=endpoint_zone,
        zone_endpoints=zone_endpoints,
        endpoint_load=endpoint_load,
        zone_share=zone_share,
        cross_zone_rate=round(cross, 9),
        total_rate=total_rate,
    )


def fallback_balance(
    zone_rates: Dict[str, float],
    endpoints: List[Endpoint],
    reason: str,
) -> dict:
    """重算中或无解时的兜底路由：在 *全体就绪端点* 间均摊全部流量。

    reason: "computing" | "infeasible"
    """

    ready = [e for e in endpoints if e.ready]
    total_rate = sum(zone_rates.values())
    result = {
        "mode": "fallback",
        "reason": reason,
        "feasible": False,
        "reachable": bool(ready),
        "total_rate": total_rate,
        "endpoint_load": {},
        "overloaded": [],
        "cross_zone_rate": 0.0,
        "per_zone": {z: [] for z in zone_rates},
    }
    if not ready:
        return result

    share = total_rate / len(ready)
    for e in ready:
        load = round(share, 9)
        result["endpoint_load"][e.id] = load
        if load > e.capacity + 1e-9:
            result["overloaded"].append(e.id)
        for z, rate in zone_rates.items():
            if rate <= 0:
                continue
            part = round(rate / len(ready), 9)
            result["per_zone"][z].append(
                {
                    "endpoint_id": e.id,
                    "endpoint_zone": e.zone,
                    "load_from_zone": part,
                    "cross_zone": e.zone != z,
                }
            )
            if e.zone != z:
                result["cross_zone_rate"] += part
    result["cross_zone_rate"] = round(result["cross_zone_rate"], 9)
    return result


def plan_to_payload(plan: AssignmentPlan, endpoints: List[Endpoint]) -> dict:
    """把 AssignmentPlan 转成 API 响应结构。"""
    ezone = {e.id: e.zone for e in endpoints}
    cap = {e.id: e.capacity for e in endpoints}
    return {
        "mode": "hints",
        "reason": None,
        "feasible": True,
        "reachable": True,
        "total_rate": plan.total_rate,
        "cross_zone_rate": plan.cross_zone_rate,
        "endpoint_zone": plan.endpoint_zone,
        "zone_endpoints": plan.zone_endpoints,
        "endpoint_load": plan.endpoint_load,
        "zone_share": plan.zone_share,
        "overloaded": [
            eid
            for eid, load in plan.endpoint_load.items()
            if load > cap[eid] + 1e-9
        ],
        "hints": [
            {
                "endpoint_id": eid,
                "endpoint_zone": ezone[eid],
                "for_zones": [plan.endpoint_zone[eid]],
            }
            for eid in plan.endpoint_zone
        ],
    }

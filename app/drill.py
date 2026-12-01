"""逐区换表演练的纯函数：转发表视角计算与换表超载校验。

演练模型
--------
- 每个来源区维护一张自己的转发表（目标端点列表），区速率在表内端点间均摊；
- 发往 *不就绪* 端点、或转发表为空（无落点）的流量算丢失，不补分；
- 端点合计负载 = 各来源区按手头转发表真正送达该端点的速率之和（就绪端点的份额）；
- 换表时用 *当前* 的全局状态（速率、就绪态、容量、其它区的旧表）计算换表后的
  合计负载，任何一个就绪端点若因此 *新增* 超载或 *加重* 超载（负载比换表前更高
  且仍超载），就拒绝本次换表并保留旧表。
"""

from __future__ import annotations

from typing import Dict, List, Mapping, Optional, Sequence

# 浮点均摊（如 100/3）累加后的边界容差；容量边界视为可行
OVERLOAD_EPS = 1e-6


class DrillError(Exception):
    """换表演练的状态/校验冲突，由 API 层映射为 HTTP 状态码。"""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 409,
        endpoints: Optional[List[dict]] = None,
        extra: Optional[dict] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.endpoints = endpoints or []
        self.extra = extra or {}

    def detail(self) -> dict:
        payload = {"code": self.code, "message": self.message}
        payload.update(self.extra)
        payload["endpoints"] = self.endpoints
        return payload


def _round(value: float) -> float:
    return round(float(value), 9)


def compute_drill_view(
    tables: Mapping[str, Sequence[str]],
    zone_rates: Mapping[str, float],
    endpoints: Sequence[dict],
) -> dict:
    """按各来源区手头的转发表，计算送达 / 丢失速率与端点合计负载。

    endpoints 为状态里的端点字典（id / zone / capacity / ready）。
    """
    ep_map: Dict[str, dict] = {e["id"]: e for e in endpoints}
    per_zone: Dict[str, dict] = {}
    endpoint_load: Dict[str, float] = {e["id"]: 0.0 for e in endpoints}
    total_delivered = 0.0
    total_lost = 0.0

    for zone, raw_rate in zone_rates.items():
        rate = float(raw_rate)
        targets = list(tables.get(zone, []))
        lost_endpoints: List[dict] = []
        share = 0.0
        delivered = 0.0
        lost = 0.0
        if not targets:
            # 无处可发：该区全部流量丢失
            lost = rate
        else:
            share = rate / len(targets)
            for eid in targets:
                ep = ep_map.get(eid)
                if ep is not None and bool(ep["ready"]):
                    delivered += share
                    endpoint_load[eid] += share
                else:
                    lost += share
                    lost_endpoints.append(
                        {
                            "endpoint_id": eid,
                            "reason": "unready" if ep is not None else "unknown_endpoint",
                        }
                    )
        total_delivered += delivered
        total_lost += lost
        per_zone[zone] = {
            "zone": zone,
            "rate": _round(rate),
            "targets": targets,
            "share": _round(share),
            "delivered_rate": _round(delivered),
            "lost_rate": _round(lost),
            "lost_endpoints": lost_endpoints,
            "no_target": not targets,
        }

    overloaded: List[str] = []
    loads: Dict[str, float] = {}
    for ep in endpoints:
        eid = ep["id"]
        load = endpoint_load[eid]
        loads[eid] = _round(load)
        if bool(ep["ready"]) and load > float(ep["capacity"]) + OVERLOAD_EPS:
            overloaded.append(eid)

    return {
        "per_zone": per_zone,
        "endpoint_load": loads,
        "overloaded": overloaded,
        "total_rate": _round(sum(float(r) for r in zone_rates.values())),
        "total_delivered_rate": _round(total_delivered),
        "total_lost_rate": _round(total_lost),
    }


def evaluate_switch(
    tables: Mapping[str, Sequence[str]],
    source_zone: str,
    new_table: Sequence[str],
    zone_rates: Mapping[str, float],
    endpoints: Sequence[dict],
) -> tuple[List[dict], dict, dict]:
    """换表前的超载校验。

    返回 (违规端点列表, 换表前视角, 换表后视角)。违规列表为空表示允许换表。
    """
    before = compute_drill_view(tables, zone_rates, endpoints)
    after_tables = {z: list(t) for z, t in tables.items()}
    after_tables[source_zone] = list(new_table)
    after = compute_drill_view(after_tables, zone_rates, endpoints)

    offending: List[dict] = []
    for ep in endpoints:
        if not bool(ep["ready"]):
            continue
        eid = ep["id"]
        cap = float(ep["capacity"])
        b = float(before["endpoint_load"].get(eid, 0.0))
        a = float(after["endpoint_load"].get(eid, 0.0))
        was_over = b > cap + OVERLOAD_EPS
        is_over = a > cap + OVERLOAD_EPS
        if is_over and (not was_over or a > b + OVERLOAD_EPS):
            offending.append(
                {
                    "endpoint_id": eid,
                    "endpoint_zone": ep["zone"],
                    "capacity": _round(cap),
                    "before_load": _round(b),
                    "after_load": _round(a),
                    "reason": "new_overload" if not was_over else "worsened_overload",
                }
            )
    return offending, before, after

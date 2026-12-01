"""EndpointSlice JSON 导入解析。

兼容两种拓扑字段写法：
- 现代写法: endpoint.hints / endpoint.nodeName 之外的 endpoint.zone
  （Kubernetes 1.27+ 的 EndpointSlice 在 endpoint 上直接带 zone）
- 老式写法: endpoint.deprecatedTopology["topology.kubernetes.io/zone"]
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

from .solver import MAX_ENDPOINTS, MAX_ZONES, ValidationError

DEFAULT_CAPACITY = 100.0
DEFAULT_RATE = 50.0


def _pick_zone(ep: dict) -> str:
    zone = ep.get("zone")
    if isinstance(zone, str) and zone.strip():
        return zone.strip()
    topo = ep.get("deprecatedTopology")
    if isinstance(topo, dict):
        for key in (
            "topology.kubernetes.io/zone",
            "failure-domain.beta.kubernetes.io/zone",
        ):
            val = topo.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    raise ValidationError(
        f"端点 {ep.get('addresses') or ep.get('nodeName') or '<unknown>'} 缺少可用区字段"
        "（endpoint.zone 或 deprecatedTopology 拓扑键）"
    )


def _pick_ready(ep: dict) -> bool:
    conds = ep.get("conditions")
    if isinstance(conds, dict) and isinstance(conds.get("ready"), bool):
        return bool(conds["ready"])
    return True  # 未声明 conditions 时按就绪处理


def parse_endpoint_slice(raw_text: str) -> Tuple[List[dict], List[str]]:
    """解析 EndpointSlice JSON，返回 (endpoints, zones)。

    endpoints: [{id, address, zone, capacity, ready}]
    zones:     去重后的可用区名（按出现顺序）
    """
    try:
        data: Any = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"JSON 解析失败: {exc.msg} (第 {exc.lineno} 行)") from exc

    if not isinstance(data, dict):
        raise ValidationError("根节点必须是 EndpointSlice 对象")
    if data.get("kind") not in (None, "EndpointSlice"):
        raise ValidationError(f"kind 必须是 EndpointSlice，实际为 {data.get('kind')!r}")

    eps = data.get("endpoints")
    if not isinstance(eps, list):
        raise ValidationError("缺少 endpoints 数组")
    if not eps:
        raise ValidationError("endpoints 为空，至少需要 1 个端点")
    if len(eps) > MAX_ENDPOINTS:
        raise ValidationError(f"端点数量 {len(eps)} 超过上限 {MAX_ENDPOINTS}")

    parsed: List[dict] = []
    zones: List[str] = []
    seen_ids: set = set()

    for idx, ep in enumerate(eps):
        if not isinstance(ep, dict):
            raise ValidationError(f"endpoints[{idx}] 必须是对象")
        addresses = ep.get("addresses")
        if not isinstance(addresses, list) or not addresses:
            raise ValidationError(f"endpoints[{idx}] 缺少非空 addresses 数组")
        address = str(addresses[0])
        ep_id = address
        if ep_id in seen_ids:
            raise ValidationError(f"端点地址重复: {ep_id}")
        seen_ids.add(ep_id)

        zone = _pick_zone(ep)
        if zone not in zones:
            zones.append(zone)

        parsed.append(
            {
                "id": ep_id,
                "address": address,
                "node": ep.get("nodeName"),
                "zone": zone,
                "capacity": DEFAULT_CAPACITY,
                "ready": _pick_ready(ep),
            }
        )

    if len(zones) > MAX_ZONES:
        raise ValidationError(f"可用区数量 {len(zones)} 超过上限 {MAX_ZONES}")

    return parsed, zones


def initial_state(parsed: List[dict], zones: List[str]) -> dict:
    return {
        "endpoints": [
            {
                "id": e["id"],
                "address": e["address"],
                "node": e["node"],
                "zone": e["zone"],
                "capacity": float(e["capacity"]),
                "ready": bool(e["ready"]),
            }
            for e in parsed
        ],
        "zones": list(zones),
        "zone_rates": {z: DEFAULT_RATE for z in zones},
    }

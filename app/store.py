"""演练状态存储：线程安全 + 代际守卫的异步重算。

代际守卫规则（需求重点）：
- 任何会改变计算输入的操作（导入、改速率/容量、切换就绪态）都会令 generation+1，
  并立即作废当前 hints；
- 重算运行在独立 worker 线程的专属事件循环上，完成时只有携带的 generation
  与当前 generation 相同才落库，迟到的旧结果直接丢弃，不会重新启用旧 hints；
- 重算期间 / 无解时，GET 与试发接口一律返回全体就绪端点均摊的兜底路由。
"""

from __future__ import annotations

import asyncio
import os
import threading
from typing import Dict, List, Optional

from .importer import initial_state, parse_endpoint_slice
from .solver import (
    Endpoint,
    AssignmentPlan,
    ValidationError,
    fallback_balance,
    plan_to_payload,
    solve_assignment,
)

# 人为拉长重算，便于在页面上观察“重算中”的兜底状态与代际作废
RECOMPUTE_DELAY = float(os.environ.get("RECOMPUTE_DELAY", "0.6"))


class Store:
    def __init__(self) -> None:
        # threading.Lock 可被两个事件循环上的协程安全获取（内部都是线程）
        self._lock = threading.Lock()
        self._state: Optional[dict] = None
        self._generation: int = 0
        # 最近一次成功计算的快照（generation, plan）
        self._last_plan: Optional[tuple[int, AssignmentPlan]] = None
        self._computing: bool = False
        self._stale_discarded: int = 0
        self._last_solved_generation: Optional[int] = None
        self._last_completed_generation: Optional[int] = None

        # 独立 worker 线程：重算不占用/不依赖 Web 事件循环
        self._worker_loop = asyncio.new_event_loop()
        self._worker_ready = threading.Event()
        self._worker = threading.Thread(
            target=self._run_worker_loop, name="recompute-worker", daemon=True
        )
        self._worker.start()
        self._worker_ready.wait(timeout=5)

    def _run_worker_loop(self) -> None:
        asyncio.set_event_loop(self._worker_loop)
        self._worker_ready.set()
        self._worker_loop.run_forever()

    # ---------- 基础工具 ----------

    @property
    def generation(self) -> int:
        return self._generation

    def _build_endpoints(self) -> List[Endpoint]:
        return [
            Endpoint(
                id=e["id"],
                zone=e["zone"],
                capacity=float(e["capacity"]),
                ready=bool(e["ready"]),
            )
            for e in self._state["endpoints"]
        ]

    def _effective_route(self) -> dict:
        """当前应生效的路由：有效 hints 或兜底均摊。"""
        if self._last_plan is not None and self._last_plan[0] == self._generation:
            return plan_to_payload(self._last_plan[1], self._build_endpoints())

        if self._computing:
            reason = "computing"
        elif sum(self._state["zone_rates"].values()) <= 0:
            reason = "no_traffic"  # 没有任何来源区产生流量，并非容量无解
        else:
            reason = "infeasible"
        return fallback_balance(
            dict(self._state["zone_rates"]),
            self._build_endpoints(),
            reason,
        )

    def snapshot(self) -> dict:
        if self._state is None:
            return {"loaded": False}
        route = self._effective_route()
        return {
            "loaded": True,
            "generation": self._generation,
            "computing": self._computing,
            "stale_discarded": self._stale_discarded,
            "last_solved_generation": self._last_solved_generation,
            "last_completed_generation": self._last_completed_generation,
            "hints_active": self._last_plan is not None
            and self._last_plan[0] == self._generation,
            "zones": list(self._state["zones"]),
            "zone_rates": dict(self._state["zone_rates"]),
            "endpoints": [dict(e) for e in self._state["endpoints"]],
            "route": route,
        }

    # ---------- 异步求解（worker 线程执行） ----------

    async def _recompute(self, generation: int, rates: dict, endpoints: List[Endpoint]) -> None:
        try:
            await asyncio.sleep(RECOMPUTE_DELAY)  # 模拟真实重算耗时
            plan = await asyncio.to_thread(solve_assignment, rates, endpoints)
        except Exception:  # pragma: no cover - 求解器本身不应抛异常
            plan = None

        with self._lock:
            if generation != self._generation:
                # 旧代际的迟到结果：直接丢弃，绝不启用旧 hints
                self._stale_discarded += 1
                return
            self._computing = False
            self._last_completed_generation = generation
            if plan is not None:
                self._last_plan = (generation, plan)
                self._last_solved_generation = generation
            else:
                self._last_plan = None  # 无解：hints 停用，走兜底

    async def _invalidate_and_schedule(self) -> None:
        """作废当前 hints 并把新一代际的重算投递到 worker 线程。"""
        self._generation += 1
        self._last_plan = None
        self._computing = True
        gen = self._generation
        rates = dict(self._state["zone_rates"])
        endpoints = self._build_endpoints()
        asyncio.run_coroutine_threadsafe(
            self._recompute(gen, rates, endpoints), self._worker_loop
        )

    # ---------- 业务操作 ----------

    async def load_slice(self, raw_text: str) -> dict:
        parsed, zones = parse_endpoint_slice(raw_text)  # 校验失败直接抛错
        with self._lock:
            self._state = initial_state(parsed, zones)
            self._last_plan = None
            self._stale_discarded = 0
            self._last_solved_generation = None
            self._last_completed_generation = None
            await self._invalidate_and_schedule()
        return self.snapshot()

    async def update_config(
        self,
        zone_rates: Optional[Dict[str, float]],
        capacities: Optional[Dict[str, float]],
    ) -> dict:
        with self._lock:
            if self._state is None:
                raise ValidationError("尚未导入 EndpointSlice")
            if zone_rates is not None:
                for z, rate in zone_rates.items():
                    if z not in self._state["zone_rates"]:
                        raise ValidationError(f"未知来源区: {z}")
                    if not isinstance(rate, (int, float)) or rate < 0:
                        raise ValidationError(f"区 {z} 的速率必须是非负数")
                    self._state["zone_rates"][z] = float(rate)
            if capacities is not None:
                ids = {e["id"] for e in self._state["endpoints"]}
                for eid, cap in capacities.items():
                    if eid not in ids:
                        raise ValidationError(f"未知端点: {eid}")
                    if not isinstance(cap, (int, float)) or cap < 0:
                        raise ValidationError(f"端点 {eid} 的承载上限必须是非负数")
                    for e in self._state["endpoints"]:
                        if e["id"] == eid:
                            e["capacity"] = float(cap)
            await self._invalidate_and_schedule()
        return self.snapshot()

    async def set_ready(self, endpoint_id: str, ready: bool) -> dict:
        with self._lock:
            if self._state is None:
                raise ValidationError("尚未导入 EndpointSlice")
            target = next(
                (e for e in self._state["endpoints"] if e["id"] == endpoint_id), None
            )
            if target is None:
                raise ValidationError(f"未知端点: {endpoint_id}")
            if bool(target["ready"]) == bool(ready):
                return self.snapshot()  # 状态未变，不触发重算
            target["ready"] = bool(ready)
            # 就绪状态一变：立即停用旧 hints 并重新计算
            await self._invalidate_and_schedule()
        return self.snapshot()

    async def reset(self) -> None:
        with self._lock:
            self._state = None
            self._generation = 0
            self._last_plan = None
            self._computing = False
            self._stale_discarded = 0
            self._last_solved_generation = None
            self._last_completed_generation = None

    # ---------- 试发请求 ----------

    async def simulate(self, source_zone: str, count: int) -> dict:
        with self._lock:
            if self._state is None:
                raise ValidationError("尚未导入 EndpointSlice")
            if source_zone not in self._state["zone_rates"]:
                raise ValidationError(f"未知来源区: {source_zone}")
            if not isinstance(count, int) or count <= 0 or count > 10000:
                raise ValidationError("请求数量必须是 1~10000 的整数")
            route = self._effective_route()
            endpoints = [dict(e) for e in self._state["endpoints"]]
            gen = self._generation

        ready_eps = [e for e in endpoints if e["ready"]]
        if not ready_eps:
            return {
                "generation": gen,
                "source_zone": source_zone,
                "count": count,
                "mode": route["mode"],
                "reachable": False,
                "message": "无就绪端点，请求不可达",
                "landings": [],
            }

        if route["mode"] == "hints":
            targets = route["zone_endpoints"].get(source_zone, [])
            if not targets:
                # hints 下该区无流量（速率 0），没有任何端点归它
                return {
                    "generation": gen,
                    "source_zone": source_zone,
                    "count": count,
                    "mode": "hints",
                    "reachable": False,
                    "message": f"来源区 {source_zone} 速率为 0，hints 未为其分配端点",
                    "landings": [],
                }
            target_meta = {e["id"]: e for e in ready_eps}
            ordered = [t for t in targets if t in target_meta]
        else:
            # 兜底：全体就绪端点均摊
            ordered = [e["id"] for e in ready_eps]

        # 确定性轮转（round-robin），保证同输入可复现
        landings: List[dict] = []
        for i in range(count):
            eid = ordered[i % len(ordered)]
            ep = next(e for e in endpoints if e["id"] == eid)
            landings.append(
                {
                    "seq": i + 1,
                    "endpoint_id": eid,
                    "endpoint_zone": ep["zone"],
                    "cross_zone": ep["zone"] != source_zone,
                }
            )

        summary: Dict[str, dict] = {}
        for item in landings:
            s = summary.setdefault(
                item["endpoint_id"],
                {
                    "endpoint_id": item["endpoint_id"],
                    "endpoint_zone": item["endpoint_zone"],
                    "cross_zone": item["cross_zone"],
                    "hits": 0,
                },
            )
            s["hits"] += 1

        return {
            "generation": gen,
            "source_zone": source_zone,
            "count": count,
            "mode": route["mode"],
            "reason": route.get("reason"),
            "reachable": True,
            "targets": ordered,
            "landings": landings,
            "summary": sorted(summary.values(), key=lambda x: -x["hits"]),
        }


store = Store()

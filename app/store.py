"""演练状态存储：线程安全 + 代际守卫的异步重算。

代际守卫规则（需求重点）：
- 任何会改变计算输入的操作（导入、改速率/容量、切换就绪态）都会令 generation+1，
  并立即作废当前 hints；
- 重算运行在独立 worker 线程的专属事件循环上，完成时只有携带的 generation
  与当前 generation 相同才落库，迟到的旧结果直接丢弃，不会重新启用旧 hints；
- 重算期间 / 无解时，GET 与试发接口一律返回全体就绪端点均摊的兜底路由。

逐区换表演练（drill）
--------------------
- 演练只额外保存“每个来源区手头的转发表”，端点就绪态 / 容量 / 来源区速率仍以
  全局状态为准（因此多页并发改这些参数时，所有页面看到的都是同一份最新状态）；
- 开始演练时（或演练开始后首次重算完成时）把已算完的当前路由装入各来源区的
  转发表（初始快照）；之后每次换表都在锁内按“请求生效时”的全局状态重新校验，
  任一就绪端点若新增或加重超载则拒绝并保留原表；
- 换表与试发使用同一套均摊模型：发往不就绪端点或无处可发的流量算丢失，不补分；
- 重新导入 EndpointSlice、重新开始演练或重置都会结束当前演练。
"""

from __future__ import annotations

import asyncio
import os
import threading
from typing import Dict, List, Optional

from .drill import DrillError, compute_drill_view, evaluate_switch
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

SWITCH_LOG_LIMIT = 30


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

        # 逐区换表演练（None = 未开始）
        self._drill: Optional[dict] = None
        self._drill_seq: int = 0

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

    def _latest_route_locked(self) -> Optional[dict]:
        """当前状态下的“最新已算完路由”；重算中或没有就绪端点时返回 None。"""
        if self._state is None or self._computing:
            return None
        if self._last_plan is not None and self._last_plan[0] == self._generation:
            return plan_to_payload(self._last_plan[1], self._build_endpoints())
        ready = [e for e in self._state["endpoints"] if e["ready"]]
        if not ready:
            return None
        total = sum(self._state["zone_rates"].values())
        reason = "no_traffic" if total <= 0 else "infeasible"
        return fallback_balance(
            dict(self._state["zone_rates"]), self._build_endpoints(), reason
        )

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

    def _snapshot_locked(self) -> dict:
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
            "drill": self._drill_payload_locked(),
        }

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot_locked()

    # ---------- 逐区换表演练 ----------

    def _log_switch_locked(self, entry: dict) -> None:
        assert self._drill is not None
        log = self._drill["switch_log"]
        log.append(entry)
        del log[:-SWITCH_LOG_LIMIT]

    def _drill_payload_locked(self) -> Optional[dict]:
        d = self._drill
        if d is None or self._state is None:
            return None
        zones = list(self._state["zones"])
        tables = {z: list(d["tables"].get(z, [])) for z in zones}
        view = compute_drill_view(tables, self._state["zone_rates"], self._state["endpoints"])

        latest = self._latest_route_locked()
        latest_out: dict
        if latest is None:
            reason = "computing" if self._computing else "no_ready_endpoint"
            latest_out = {
                "available": False,
                "mode": None,
                "reason": reason,
                "computed_generation": None,
                "switched": {z: self._zone_switched_locked(z) for z in zones},
                "tables": None,
            }
        elif latest["mode"] == "hints":
            latest_out = {
                "available": True,
                "mode": "hints",
                "reason": None,
                "computed_generation": self._generation,
                "switched": {z: self._zone_switched_locked(z) for z in zones},
                "cross_zone_rate": latest.get("cross_zone_rate"),
                "tables": {
                    z: list(latest["zone_endpoints"].get(z, [])) for z in zones
                },
            }
        else:
            ready_ids = [e["id"] for e in self._state["endpoints"] if e["ready"]]
            latest_out = {
                "available": True,
                "mode": "fallback",
                "reason": latest.get("reason"),
                "computed_generation": self._generation,
                "switched": {z: self._zone_switched_locked(z) for z in zones},
                "cross_zone_rate": latest.get("cross_zone_rate"),
                "tables": {z: list(ready_ids) for z in zones},
            }

        return {
            "drill_generation": d["generation"],
            "adopted_generation": d["adopted_generation"],
            "zones": zones,
            "zone_rates": dict(self._state["zone_rates"]),
            "tables": tables,
            "per_zone": view["per_zone"],
            "endpoint_load": view["endpoint_load"],
            "overloaded": view["overloaded"],
            "total_rate": view["total_rate"],
            "total_delivered_rate": view["total_delivered_rate"],
            "total_lost_rate": view["total_lost_rate"],
            "latest": latest_out,
            "can_switch": not self._computing,
            "switch_log": [dict(e) for e in d["switch_log"]],
        }

    def _zone_switched_locked(self, zone: str) -> bool:
        """该区手头的表是否已经换过（与初始装入不同，或发生过被接受的换表）。"""
        d = self._drill
        if d is None:
            return False
        return any(
            e["outcome"] == "accepted" and e["zone"] == zone for e in d["switch_log"]
        )

    def _adopt_initial_locked(self, plan: Optional[AssignmentPlan]) -> None:
        """首次重算完成时，把已算完的当前路由装入各来源区的转发表。"""
        d = self._drill
        if d is None or d["adopted_generation"] is not None or self._state is None:
            return
        zones = list(self._state["zones"])
        ready_ids = [e["id"] for e in self._state["endpoints"] if e["ready"]]
        if plan is not None:
            tables = {z: list(plan.zone_endpoints.get(z, [])) for z in zones}
            mode = "hints"
        elif ready_ids:
            tables = {z: list(ready_ids) for z in zones}
            mode = "fallback"
        else:
            return  # 无就绪端点：没有可装入的路由
        d["tables"] = tables
        d["adopted_generation"] = self._generation
        self._log_switch_locked(
            {
                "seq": len(d["switch_log"]) + 1,
                "zone": "*",
                "outcome": "initial",
                "mode": mode,
                "old_table": None,
                "new_table": None,
                "endpoints": [],
                "at_generation": self._generation,
            }
        )

    async def start_drill(self) -> dict:
        """开始逐区换表演练：沿用当前已导入的状态。

        若当前路由已算完，立即装入各区转发表；若仍在重算，则等本次重算完成时
        再装入（期间各区转发表为空，试发即全部丢失）。
        """
        with self._lock:
            if self._state is None:
                raise DrillError("not_loaded", "尚未导入 EndpointSlice", status_code=400)
            self._drill_seq += 1
            self._drill = {
                "generation": self._drill_seq,
                "tables": {z: [] for z in self._state["zones"]},
                "adopted_generation": None,
                "switch_log": [],
            }
            if not self._computing:
                plan = (
                    self._last_plan[1]
                    if self._last_plan is not None
                    and self._last_plan[0] == self._generation
                    else None
                )
                self._adopt_initial_locked(plan)
                if self._drill is not None and self._drill["adopted_generation"] is None:
                    # 无解兜底但无就绪端点：仍按“时刻快照”记录一次初始装入
                    self._drill["adopted_generation"] = self._generation
            return self._snapshot_locked()

    def _drill_new_table_locked(self, zone: str) -> tuple[List[str], dict]:
        """最新路由在该来源区视角下的转发表。"""
        latest = self._latest_route_locked()
        if latest is None:
            if self._computing:
                raise DrillError(
                    "computing",
                    "重算进行中，换表请求已退回；此刻仍可按手头的表试发",
                    status_code=409,
                )
            raise DrillError(
                "no_latest_route",
                "当前没有可用的最新路由（没有就绪端点），无法换表",
                status_code=409,
            )
        if latest["mode"] == "hints":
            return list(latest["zone_endpoints"].get(zone, [])), latest
        ready_ids = [e["id"] for e in self._state["endpoints"] if e["ready"]]
        return ready_ids, latest

    async def switch_table(
        self, source_zone: Optional[str], use_latest: bool = True
    ) -> dict:
        with self._lock:
            if self._state is None:
                raise DrillError("not_loaded", "尚未导入 EndpointSlice", status_code=400)
            if self._drill is None:
                raise DrillError("no_drill", "尚未开始换表演练", status_code=400)
            zones = self._state["zones"]
            if not source_zone:
                raise DrillError("bad_zone", "缺少来源区", status_code=400)
            if source_zone not in zones:
                raise DrillError(
                    "bad_zone", f"未知来源区: {source_zone}", status_code=400
                )
            if not use_latest:
                raise DrillError(
                    "unsupported",
                    "演练只支持换用最新算完的路由（无解时为其兜底表）",
                    status_code=400,
                )
            if self._computing:
                raise DrillError(
                    "computing",
                    "重算进行中，换表请求已退回；此刻仍可按手头的表试发，"
                    "待重算完成后可再换表",
                    status_code=409,
                )

            new_table, latest = self._drill_new_table_locked(source_zone)
            ids = {e["id"] for e in self._state["endpoints"]}
            if len(set(new_table)) != len(new_table):
                raise DrillError(
                    "bad_table", "最新路由的转发表包含重复端点", status_code=400
                )
            for eid in new_table:
                if eid not in ids:
                    raise DrillError(
                        "bad_table", f"最新路由引用了未知端点: {eid}", status_code=400
                    )

            drill = self._drill
            old_table = list(drill["tables"].get(source_zone, []))
            tables = {z: list(drill["tables"].get(z, [])) for z in zones}
            offending, before, after = evaluate_switch(
                tables,
                source_zone,
                new_table,
                self._state["zone_rates"],
                self._state["endpoints"],
            )
            entry = {
                "seq": len(drill["switch_log"]) + 1,
                "zone": source_zone,
                "outcome": "rejected" if offending else "accepted",
                "mode": latest["mode"],
                "old_table": old_table,
                "new_table": new_table,
                "endpoints": offending,
                "at_generation": self._generation,
            }
            if offending:
                self._log_switch_locked(entry)
                raise DrillError(
                    "switch_rejected",
                    self._switch_reject_message(source_zone, offending),
                    status_code=409,
                    endpoints=offending,
                    extra={"switch": entry, "state": self._snapshot_locked()},
                )

            drill["tables"][source_zone] = new_table
            self._log_switch_locked(entry)
            return {
                "ok": True,
                "switch": entry,
                "state": self._snapshot_locked(),
            }

    @staticmethod
    def _switch_reject_message(source_zone: str, offending: List[dict]) -> str:
        parts = []
        for item in offending:
            word = (
                "新增超载"
                if item["reason"] == "new_overload"
                else "超载加重"
            )
            parts.append(
                f"端点 {item['endpoint_id']}（{item['endpoint_zone']}）{word}："
                f"合计负载 {item['before_load']} → {item['after_load']}，"
                f"容量 {item['capacity']}"
            )
        return (
            f"来源区 {source_zone} 换表被拒，已保留原表。"
            + "；".join(parts)
        )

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
            self._adopt_initial_locked(plan)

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
            # 重新导入结束当前换表演练
            self._drill = None
            await self._invalidate_and_schedule()
            return self._snapshot_locked()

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
            return self._snapshot_locked()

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
                return self._snapshot_locked()  # 状态未变，不触发重算
            target["ready"] = bool(ready)
            # 就绪状态一变：立即停用旧 hints 并重新计算
            await self._invalidate_and_schedule()
            return self._snapshot_locked()

    async def reset(self) -> None:
        with self._lock:
            self._state = None
            self._generation = 0
            self._last_plan = None
            self._computing = False
            self._stale_discarded = 0
            self._last_solved_generation = None
            self._last_completed_generation = None
            self._drill = None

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
            zone_rate = float(self._state["zone_rates"].get(source_zone, 0.0))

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
                "lost_count": count,
                "zone_lost_rate": zone_rate,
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
                    "lost_count": 0,
                    "zone_lost_rate": 0.0,
                }
            target_meta = {e["id"]: e for e in ready_eps}
            ordered = [t for t in targets if t in target_meta]
            zone_lost_rate = 0.0
        else:
            # 兜底：全体就绪端点均摊
            ordered = [e["id"] for e in ready_eps]
            zone_lost_rate = 0.0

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

        total_lost_rate = 0.0
        if route["mode"] == "fallback" and not route.get("reachable", True):
            total_lost_rate = route["total_rate"]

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
            "lost_count": 0,
            "zone_lost_rate": zone_lost_rate,
            "total_lost_rate": total_lost_rate,
        }

    async def simulate_drill(self, source_zone: str, count: int) -> dict:
        """演练试发：严格按该来源区手头的转发表发送。"""
        with self._lock:
            if self._state is None:
                raise DrillError("not_loaded", "尚未导入 EndpointSlice", status_code=400)
            if self._drill is None:
                raise DrillError("no_drill", "尚未开始换表演练", status_code=400)
            if source_zone not in self._state["zone_rates"]:
                raise DrillError(
                    "bad_zone", f"未知来源区: {source_zone}", status_code=400
                )
            if not isinstance(count, int) or count <= 0 or count > 10000:
                raise DrillError(
                    "bad_count", "请求数量必须是 1~10000 的整数", status_code=400
                )
            gen = self._generation
            computing = self._computing
            zone_rate = float(self._state["zone_rates"].get(source_zone, 0.0))
            targets = list(self._drill["tables"].get(source_zone, []))
            endpoints = [dict(e) for e in self._state["endpoints"]]

        ep_map = {e["id"]: e for e in endpoints}
        ready_set = {e["id"] for e in endpoints if e["ready"]}
        if not targets:
            # 无处可发：整批丢失
            return {
                "generation": gen,
                "computing": computing,
                "mode": "drill",
                "source_zone": source_zone,
                "count": count,
                "reachable": False,
                "zone_rate": zone_rate,
                "zone_lost_rate": zone_rate,
                "targets": [],
                "delivered_count": 0,
                "lost_count": count,
                "message": "该来源区手头的转发表为空，无处可发，全部请求丢失",
                "landings": [],
                "summary": [],
            }

        landings: List[dict] = []
        lost: List[dict] = []
        summary: Dict[str, dict] = {}
        for i in range(count):
            eid = targets[i % len(targets)]
            ep = ep_map.get(eid)
            if ep is not None and bool(ep["ready"]):
                landings.append(
                    {
                        "seq": i + 1,
                        "endpoint_id": eid,
                        "endpoint_zone": ep["zone"],
                        "cross_zone": ep["zone"] != source_zone,
                    }
                )
                s = summary.setdefault(
                    eid,
                    {
                        "endpoint_id": eid,
                        "endpoint_zone": ep["zone"],
                        "cross_zone": ep["zone"] != source_zone,
                        "hits": 0,
                    },
                )
                s["hits"] += 1
            else:
                lost.append(
                    {
                        "seq": i + 1,
                        "endpoint_id": eid,
                        "reason": "unready" if ep is not None else "unknown_endpoint",
                    }
                )

        # 按速率模型的丢失：表里每个未就绪目标分走 1/len(targets) 的速率
        delivered_targets = sum(1 for eid in targets if eid in ready_set)
        zone_lost_rate = zone_rate * (len(targets) - delivered_targets) / len(targets)

        return {
            "generation": gen,
            "computing": computing,
            "mode": "drill",
            "source_zone": source_zone,
            "count": count,
            "reachable": True,
            "zone_rate": zone_rate,
            "zone_lost_rate": round(zone_lost_rate, 9),
            "targets": targets,
            "delivered_count": len(landings),
            "lost_count": len(lost),
            "landings": landings,
            "lost": lost,
            "summary": sorted(summary.values(), key=lambda x: -x["hits"]),
        }


store = Store()

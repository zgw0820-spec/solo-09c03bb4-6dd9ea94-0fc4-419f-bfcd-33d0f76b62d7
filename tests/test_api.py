"""API 端到端测试：导入、求解、代际守卫、兜底、试发。

直接运行: python tests/test_api.py
依赖: fastapi + httpx（TestClient 基于 httpx）
"""

import os
import sys

os.environ["RECOMPUTE_DELAY"] = "0.35"  # 让“重算中”窗口可被观测
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

client = TestClient(app)

SLICE = {
    "apiVersion": "discovery.k8s.io/v1",
    "kind": "EndpointSlice",
    "metadata": {"name": "demo"},
    "addressType": "IPv4",
    "endpoints": [
        {"addresses": ["10.0.1.11"], "zone": "zone-a", "conditions": {"ready": True}},
        {"addresses": ["10.0.1.12"], "zone": "zone-a", "conditions": {"ready": True}},
        {"addresses": ["10.0.2.21"], "zone": "zone-b", "conditions": {"ready": True}},
        {"addresses": ["10.0.3.31"], "zone": "zone-c", "conditions": {"ready": True}},
    ],
    "ports": [{"port": 8080}],
}


def wait_idle():
    import time

    for _ in range(100):
        s = client.get("/api/state").json()
        if s.get("loaded") and not s["computing"]:
            return s
        time.sleep(0.05)
    raise AssertionError("求解一直未结束")


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print(f"PASS {msg}")


# 0. 初始为空
s = client.get("/api/state").json()
check(s == {"loaded": False}, "初始状态为空")

# 1. 非法 JSON / 超限被拒
r = client.post("/api/import", json={"kind": "Service", "endpoints": []})
check(r.status_code == 400, "非 EndpointSlice kind 被拒绝")

big = dict(SLICE)
big["endpoints"] = [
    {"addresses": [f"10.0.0.{i}"], "zone": "zone-a", "conditions": {"ready": True}}
    for i in range(11)
]
r = client.post("/api/import", json=big)
check(r.status_code == 400 and "10" in r.json()["detail"], "11 个端点超过上限被拒绝")

four_zones = dict(SLICE)
four_zones["endpoints"] = [
    {"addresses": [f"10.0.{z}.1"], "zone": f"zone-{z}", "conditions": {"ready": True}}
    for z in "abcd"
]
r = client.post("/api/import", json=four_zones)
check(r.status_code == 400 and "3" in r.json()["detail"], "4 个可用区超过上限被拒绝")

# 2. 正常导入：立即处于 computing（旧 hints 停用，走兜底）
r = client.post("/api/import", json=SLICE)
s0 = r.json()
check(s0["computing"] is True, "导入后立即进入重算中")
check(s0["hints_active"] is False, "重算中 hints 不生效")
check(s0["route"]["mode"] == "fallback" and s0["route"]["reason"] == "computing",
      "重算中返回 computing 兜底路由")

# 3. 求解完成：本地方案跨区为 0
s = wait_idle()
check(s["route"]["mode"] == "hints", "求解完成后 hints 生效")
check(s["route"]["cross_zone_rate"] == 0, "每区有本地端点时跨区速率为 0")
check(len(s["route"]["endpoint_zone"]) == 4, "全部 4 个就绪端点都参与分配")

# 4. 试发：hints 模式只落在本区端点
r = client.post("/api/simulate", json={"source_zone": "zone-a", "count": 10})
sim = r.json()
check(sim["mode"] == "hints" and sim["reachable"], "hints 模式试发可达")
check(all(x["endpoint_zone"] == "zone-a" for x in sim["landings"]),
      "zone-a 的请求只落在 zone-a 端点")
check({x["hits"] for x in sim["summary"]} == {5}, "10 个请求在 2 个端点间均摊（5/5）")

# 5. 切换就绪态：hints 立即停用，迟到旧结果不得启用
r = client.post("/api/endpoints/10.0.1.11/ready", json={"ready": False})
s_toggle = r.json()
gen1 = s_toggle["generation"]
check(s_toggle["computing"] is True and s_toggle["hints_active"] is False,
      "就绪态变更后旧 hints 立即停用")
# 立刻再切一次（模拟快速连点），代际继续推进
r = client.post("/api/endpoints/10.0.1.12/ready", json={"ready": False})
s_toggle2 = r.json()
gen2 = s_toggle2["generation"]
check(gen2 == gen1 + 1, "连续变更使代际递增")
s = wait_idle()
check(s["generation"] == gen2, "稳定后停留在最新代际")
check(s["stale_discarded"] >= 1, "至少一个旧代际的迟到结果被丢弃")
check(s["last_completed_generation"] == gen2, "完成计算的代际是最新代际（旧状态迟到结果未启用）")
check(s["route"]["mode"] in ("hints", "fallback"), "稳定后路由状态合法")
ready_ids = {e["id"] for e in s["endpoints"] if e["ready"]}
if s["route"]["mode"] == "hints":
    check(set(s["route"]["endpoint_zone"]).issubset(ready_ids),
          "hints 绝不会分配已下线端点")

# 6. 无解场景：容量调小 => fallback + 超载标记
r = client.post("/api/config", json={
    "capacities": {eid: 1.0 for eid in ready_ids},
})
check(r.json()["route"]["reason"] == "computing", "改容量后同样先进入重算兜底")
s = wait_idle()
check(s["route"]["mode"] == "fallback" and s["route"]["reason"] == "infeasible",
      "容量不足时判定无解并切换兜底")
check(set(s["route"]["overloaded"]) == ready_ids, "兜底均摊下所有端点标为超载")

# 7. 兜底试发：全体就绪端点轮转，含跨区落点
r = client.post("/api/simulate", json={"source_zone": "zone-a", "count": 8})
sim = r.json()
check(sim["mode"] == "fallback", "无解时试发走兜底路由")
check(len(sim["targets"]) == len(ready_ids), "兜底试发面向全体就绪端点")
zones_hit = {x["endpoint_zone"] for x in sim["landings"]}
check("zone-b" in zones_hit or "zone-c" in zones_hit, "兜底均摊出现跨区落点")

# 8. 全部端点下线 => 不可达
for eid in list(ready_ids):
    client.post(f"/api/endpoints/{eid}/ready", json={"ready": False})
s = wait_idle()
check(s["route"]["reachable"] is False, "无就绪端点时路由不可达")
r = client.post("/api/simulate", json={"source_zone": "zone-a", "count": 5})
check(r.json()["reachable"] is False and "不可达" in r.json()["message"],
      "无端点试发返回不可达")

# 9. 重新启用每区一个端点后恢复 hints（3 个有流量区至少需要 3 个就绪端点）
for eid in ("10.0.1.11", "10.0.2.21", "10.0.3.31"):
    client.post(f"/api/endpoints/{eid}/ready", json={"ready": True})
client.post("/api/config", json={
    "capacities": {"10.0.1.11": 1000.0, "10.0.2.21": 1000.0, "10.0.3.31": 1000.0},
})
s = wait_idle()
check(s["route"]["mode"] == "hints", "恢复端点+容量后重新求出 hints")
check(s["route"]["cross_zone_rate"] == 0, "每区一个本地端点时跨区速率恢复为 0")

# 10. 无流量场景：所有区速率为 0，原因应为 no_traffic 而非 infeasible
client.post("/api/config", json={"zone_rates": {"zone-a": 0, "zone-b": 0, "zone-c": 0}})
s = wait_idle()
check(s["route"]["mode"] == "fallback" and s["route"]["reason"] == "no_traffic",
      "全部速率为 0 时返回 no_traffic 而非误报无解")
check(s["route"]["overloaded"] == [], "无流量时没有超载")
check(all(v == 0 for v in s["route"]["endpoint_load"].values()), "无流量时各端点负载为 0")

# 11. reset
client.post("/api/reset")
check(client.get("/api/state").json() == {"loaded": False}, "重置后回到空状态")

print("\n全部 API 测试通过")

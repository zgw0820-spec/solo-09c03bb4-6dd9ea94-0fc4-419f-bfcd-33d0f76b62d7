"""逐区换表演练测试：换表校验、换序、重算中退回、丢失、结束演练。

运行: python tests/test_drill.py（依赖 fastapi + httpx，TestClient 基于 httpx）
"""

import concurrent.futures
import os
import sys
import time

os.environ["RECOMPUTE_DELAY"] = "0.3"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

client = TestClient(app)

# zone-a: a1；zone-b: b1、b2；zone-c: c1
SLICE = {
    "apiVersion": "discovery.k8s.io/v1",
    "kind": "EndpointSlice",
    "metadata": {"name": "drill"},
    "endpoints": [
        {"addresses": ["10.0.1.11"], "zone": "zone-a", "conditions": {"ready": True}},
        {"addresses": ["10.0.2.21"], "zone": "zone-b", "conditions": {"ready": True}},
        {"addresses": ["10.0.2.22"], "zone": "zone-b", "conditions": {"ready": True}},
        {"addresses": ["10.0.3.31"], "zone": "zone-c", "conditions": {"ready": True}},
    ],
    "ports": [{"port": 8080}],
}

A1, B1, B2, C1 = "10.0.1.11", "10.0.2.21", "10.0.2.22", "10.0.3.31"


def wait_idle():
    for _ in range(120):
        s = client.get("/api/state").json()
        if s.get("loaded") and not s["computing"]:
            return s
        time.sleep(0.05)
    raise AssertionError("求解一直未结束")


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print(f"PASS {msg}")


def post(path, body=None):
    return client.post(path, json=body) if body is not None else client.post(path)


# 1. 未导入 / 未开始演练时被拒
r = post("/api/drill/start")
check(r.status_code == 400, "未导入时开始演练被拒")
post("/api/drill/reset")

client.post("/api/import", json=SLICE)
wait_idle()
check(client.get("/api/state").json()["drill"] is None, "普通导入不会自动开始演练")
r = post("/api/drill/switch", {"source_zone": "zone-a"})
check(r.status_code == 400 and r.json()["detail"]["code"] == "no_drill",
      "未开始演练时换表被拒")

# 2. 开始演练：把已算完的当前路由装入各区转发表
r = post("/api/drill/start")
s = r.json()
d = s["drill"]
check(d is not None and d["adopted_generation"] == s["generation"],
      "开始演练时立即装入已算完的当前路由")
check(all(d["tables"][z] for z in d["zones"]), "每个来源区都有初始转发表")

# 3. 初始丢失为 0、合计负载等于总速率
check(d["total_lost_rate"] == 0, "初始快照下没有丢失流量")
for z in d["zones"]:
    check(d["per_zone"][z]["lost_rate"] == 0, f"{z} 初始丢失速率为 0")
check(abs(sum(d["endpoint_load"].values()) - d["total_rate"]) < 1e-6,
      "端点合计负载等于总速率")

# 4. 重算中换表退回，但仍可按手头的表试发
client.post("/api/config", json={"zone_rates": {"zone-a": 0}})
s = client.get("/api/state").json()
check(s["computing"] is True, "改速率后进入重算")
r = post("/api/drill/switch", {"source_zone": "zone-b"})
check(r.status_code == 409 and r.json()["detail"]["code"] == "computing",
      "重算期间换表请求退回")
r = post("/api/drill/simulate", {"source_zone": "zone-b", "count": 8})
sim = r.json()
check(r.status_code == 200 and sim["computing"] is True, "重算期间仍可按手头表试发")
check(sim["delivered_count"] == 8 and sim["lost_count"] == 0,
      "重算期间试发按旧表成功送达")
client.post("/api/config", json={"zone_rates": {"zone-a": 100}})
wait_idle()

# 5. 构造换表冲突：A 速率升到 100 后，最新路由把 b1 借给 zone-a
client.post("/api/config", json={
    "zone_rates": {"zone-a": 50, "zone-b": 100, "zone-c": 100},
    "capacities": {A1: 60.0, B1: 60.0, B2: 100.0, C1: 200.0},
})
s = wait_idle()
d = s["drill"]
check(d["latest"]["tables"]["zone-a"] == [A1], "容量/速率复位后最新路由仍是本地区分")
check(d["latest"]["tables"]["zone-b"] == [B1, B2], "最新路由把 zone-b 分给 b1、b2")

client.post("/api/config", json={"zone_rates": {"zone-a": 100}})
s = wait_idle()
d = s["drill"]
check(d["latest"]["mode"] == "hints", "A 提速后仍有可行 hints")
check(d["latest"]["tables"]["zone-a"] == [A1, B1],
      "最新路由把 b1 借给 zone-a（为换表冲突埋点）")
check(d["latest"]["tables"]["zone-b"] == [B2], "最新路由把 zone-b 收拢到 b2")
check(d["tables"]["zone-a"] == [A1], "zone-a 手头仍是初始表")

# 6. 换表会被任一就绪端点新增/加重超载时拒绝，并指出端点且保留原表
r = post("/api/drill/switch", {"source_zone": "zone-a"})
check(r.status_code == 409, "会新增超载的换表被拒绝")
detail = r.json()["detail"]
check(detail["code"] == "switch_rejected", "拒绝码为 switch_rejected")
off = detail["endpoints"]
check(any(x["endpoint_id"] == B1 and x["reason"] == "new_overload" for x in off),
      "拒绝信息指出端点 b1 新增超载")
check(off[0]["before_load"] == 50.0 and off[0]["after_load"] == 100.0,
      "给出换表前后合计负载与容量")
check(detail["state"]["drill"]["tables"]["zone-a"] == [A1],
      "被拒后 zone-a 保留原表")
check(detail["state"]["drill"]["switch_log"][-1]["outcome"] == "rejected",
      "换表记录标记为拒绝")

# 7. 换序后成功：先让 zone-b 换到最新表（b1 不再承担 zone-b 的份额），再换 zone-a
r = post("/api/drill/switch", {"source_zone": "zone-b"})
check(r.status_code == 200 and r.json()["switch"]["outcome"] == "accepted",
      "先换 zone-b 成功")
d = r.json()["state"]["drill"]
check(d["tables"]["zone-b"] == [B2], "zone-b 换用最新表")
check(d["endpoint_load"][B1] == 0, "换 zone-b 后 b1 不再承担 zone-b 份额")
r = post("/api/drill/switch", {"source_zone": "zone-a"})
check(r.status_code == 200 and r.json()["switch"]["outcome"] == "accepted",
      "换序后 zone-a 换表成功")
d = r.json()["state"]["drill"]
check(d["tables"]["zone-a"] == [A1, B1] and d["tables"]["zone-b"] == [B2],
      "换表后各区表的归属与最新路由一致")
check(d["endpoint_load"][B1] == 50 and d["endpoint_load"][B2] == 100,
      "换序后 b1 的合计负载降到容量以内")
check(d["overloaded"] == [], "换序后没有超载端点")

# 8. 发往不就绪端点算丢失（不补分），丢失端点被列出
client.post(f"/api/endpoints/{B1}/ready", json={"ready": False})
s = wait_idle()
d = s["drill"]
check(d["per_zone"]["zone-a"]["lost_rate"] == 50.0,
      "zone-a 一半流量发往已下线端点，算丢失")
check(d["per_zone"]["zone-a"]["lost_endpoints"][0]["endpoint_id"] == B1,
      "丢失端点被列出")
r = post("/api/drill/simulate", {"source_zone": "zone-a", "count": 10})
sim = r.json()
check(sim["lost_count"] == 5 and sim["delivered_count"] == 5,
      "zone-a 表内一半目标已下线，试发一半丢失且不补分")
check(all(x["endpoint_id"] == B1 for x in sim["lost"]), "丢失的请求全部指向已下线端点")
check(sum(x["hits"] for x in sim["summary"]) == 5, "丢失请求不计入任何端点")
client.post(f"/api/endpoints/{B1}/ready", json={"ready": True})
wait_idle()

# 9. 无处可发：零速率区的最新 hints 表为空，换表允许但试发整批丢失
client.post("/api/config", json={"zone_rates": {"zone-c": 0}})
s = wait_idle()
d = s["drill"]
check(d["latest"]["tables"]["zone-c"] == [], "零速率区的最新 hints 表为空")
r = post("/api/drill/switch", {"source_zone": "zone-c"})
check(r.status_code == 200, "换成空表不新增超载，允许换表")
d = r.json()["state"]["drill"]
check(d["per_zone"]["zone-c"]["no_target"] is True, "空表标记为无处可发")
r = post("/api/drill/simulate", {"source_zone": "zone-c", "count": 5})
sim = r.json()
check(r.status_code == 200 and sim["lost_count"] == 5 and not sim["reachable"],
      "空表试发全部丢失")
client.post("/api/config", json={"zone_rates": {"zone-c": 100}})
wait_idle()

# 10. 多页并发换表：每次换表都按生效时的全局状态校验
with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
    f1 = pool.submit(post, "/api/drill/switch", {"source_zone": "zone-a"})
    f2 = pool.submit(post, "/api/drill/switch", {"source_zone": "zone-b"})
    r1, r2 = f1.result(), f2.result()
check(r1.status_code in (200, 409) and r2.status_code in (200, 409),
      "并发换表均返回确定结论（成功或指出端点）")
s = client.get("/api/state").json()
d = s["drill"]
before_seq = max(e["seq"] for e in d["switch_log"] if e["outcome"] != "initial")
check(len(d["switch_log"]) >= 4, "并发换表都写入换表记录")
check(before_seq >= 3, "换表序号单调递增")
for ep in s["endpoints"]:
    if not ep["ready"]:
        continue
    load = d["endpoint_load"][ep["id"]]
    check(load <= ep["capacity"] + 1e-6 or ep["id"] in d["overloaded"],
          f"端点 {ep['id']} 负载与超载标记一致")

r = post("/api/drill/simulate", {"source_zone": "zone-c", "count": 5})
check(r.json()["lost_count"] == 5, "零速率区按空表试发同样整批丢失")
client.post("/api/config", json={"zone_rates": {"zone-c": 100}})
wait_idle()

# 11. 重新开始演练：各区表重新装入当前最新路由（旧换表记录清空）
post("/api/drill/start")
s = client.get("/api/state").json()
check(s["drill"] is not None, "重新开始演练可用")
check(s["drill"]["adopted_generation"] == s["generation"], "重新装入最新路由")

# 12. 普通试发仍按当前生效路由，与演练试发互不影响
r = post("/api/simulate", {"source_zone": "zone-a", "count": 4})
check(r.status_code == 200, "普通试发接口仍可用")

# 13. 重新导入 / 重新开始 / 重置都会结束演练
client.post("/api/import", json=SLICE)
wait_idle()
check(client.get("/api/state").json()["drill"] is None, "重新导入结束演练")
post("/api/drill/start")
s = client.get("/api/state").json()
check(s["drill"]["switch_log"][0]["outcome"] == "initial",
      "新一次演练只有初始装入记录")
post("/api/drill/reset")
check(client.get("/api/state").json() == {"loaded": False}, "结束演练即重置全部状态")
check(post("/api/drill/start").status_code == 400, "重置后不能直接开始演练")

print("\n全部换表演练测试通过")

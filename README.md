# Kubernetes Service 拓扑路由演练（Topology Routing Lab）

一个用 **FastAPI + 原生前端** 实现的演练页，模拟 Kubernetes Service
基于 EndpointSlice 的拓扑感知路由（Topology Aware Hints）。运维在网页上导入
EndpointSlice JSON，填写来源区请求速率与端点承载上限，系统求解跨区流量最小的
端点分配并生成 hints，还可以切换端点就绪态、按来源区试发请求观察落点。

## 业务规则

1. 导入的 EndpointSlice 最多 **3 个可用区、10 个端点**；
2. 每个**就绪**端点必须分配给一个**有流量**（速率 > 0）的来源区；
3. 每个来源区的请求速率在分给它的端点之间**均摊**；
4. 端点均摊到的负载不得超过其**承载上限**；
5. 在所有可行分配中，取**跨区请求速率总和最低**的一种生成 Topology Hints；
6. **就绪状态（或任何输入）一变，立即停用旧 hints**；后台重算完成时若代际已
   落后，迟到结果直接丢弃，绝不启用旧状态的计算结果；
7. 重算中或无解时，按**全体就绪端点均摊**兜底并标出超载点；没有就绪端点时报
   **不可达**。

## 目录结构

```
app/
  main.py          FastAPI 路由（/api/* 与静态页）
  solver.py        纯函数求解器：DFS 枚举 + 跨区代价剪枝 + 兜底均摊
  importer.py      EndpointSlice JSON 解析与校验（zone / deprecatedTopology）
  store.py         线程安全状态存储、代际守卫、worker 线程异步重算
  static/index.html  单页前端（无构建步骤）
samples/sample-endpointslice.json  示例 EndpointSlice
tests/
  test_solver.py   求解器单元测试（可直接 python 运行）
  test_api.py      API 端到端测试（含代际守卫、兜底、试发）
Dockerfile / docker-compose.yml    容器化启动
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

环境变量 `RECOMPUTE_DELAY`（默认 0.6 秒）人为拉长重算耗时，便于在页面上观察
“重算中”的兜底状态与代际作废；生产演示可调小。

## 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 测试

```bash
python tests/test_solver.py   # 求解器单元测试
python tests/test_api.py      # API 端到端测试（RECOMPUTE_DELAY 可调）
```

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/state` | 完整演练快照（端点/速率/当前路由/代际/计算状态） |
| POST | `/api/import` | 导入 EndpointSlice JSON（对象） |
| POST | `/api/config` | 更新 `zone_rates` 和/或端点 `capacities` |
| POST | `/api/endpoints/{id}/ready` | 切换端点就绪态 `{"ready": true|false}` |
| POST | `/api/simulate` | 按来源区试发 `{"source_zone": "...", "count": n}` |
| POST | `/api/reset` | 清空状态 |

路由响应 `route.mode`：

- `hints`：存在可行分配，`endpoint_zone`/`zone_endpoints` 给出归属，`hints`
  给出可回填 EndpointSlice 的提示结构，`cross_zone_rate` 为最低跨区速率；
- `fallback`（`reason=computing|infeasible`）：全体就绪端点均摊，
  `overloaded` 标出超载端点；`reachable=false` 表示无就绪端点、不可达。

## 求解器说明

规模上界为 3^10 = 59049 种“端点→来源区”分配，DFS 枚举即可：

- 叶节点校验“每个有流量区至少 1 个端点”和容量约束；
- 跨区速率随深度单调不减，累计代价已严格高于已知最优的分支直接剪枝；
- 同代价分支不剪枝（可行性只有叶节点才能判定），最坏无解场景实测约 45ms；
- 多个最优解代价相同时保留最先找到的确定结果。

## 代际守卫（generation guard）

- 导入、改速率/容量、切就绪态都会令 `generation += 1` 并清空当前 hints；
- 重算运行在**独立 worker 线程的专属事件循环**，不阻塞 Web 请求；
- 重算结果落库前比对代际：不匹配则计入 `stale_discarded` 并丢弃，
  保证“旧状态的计算结果迟到也不能启用”。

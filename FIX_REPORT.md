# 修复报告：自动搜索误报「无解 / 需扩容」（题述 C=9 场景）

## 1. 问题复现

题述输入（页面填入值）：

| 参数 | 值 |
| --- | --- |
| 队列容量 C | 9 |
| 每拍发送上限 S | 7 |
| 每拍出队上限 R | 1 |
| 单程延迟 D | 2 |
| 上游到达序列 | `3,1,0,3,11` |

修复前 `POST /api/search` 返回 `feasible=false`，理由是「最小无损队列峰值为
10 帧 > 容量 9」，提示扩容；但手动试配 `(L=1, H=2)` 实测无损（峰值恰好 9、
PAUSE 3 次、最后出队第 20 拍、回放 21 拍）。

## 2. 根因

旧 `find_waterlines`（`app/simulator.py`）的搜索假设错误：

1. 它先跑最保守的 `(L=0, H=1)`，**一旦该组合丢帧就直接判定「任何水线都
   无解」**，根本不扫其它 `(L,H)`；
2. 后续 H 扫描也**固定 `L=0`**，并假设「L=0 是最容易无损的低水线」。

但本仿真的水线是带 D 拍延迟的滞回闭环，L 决定 RESUME 时机，与 H 共同决定
PAUSE/RESUME 的相位，可行性对 L 非单调。题述场景的逐拍轨迹证明：

- `(L=0,H=1)`：第 3 拍 q 降到 2 触发 PAUSE（t5 到上游）；因 `L=0` 要等队列
  **完全排空**才在 t9 发 RESUME（t11 到上游），上游在 t11/t12 一次性放出
  7+4 帧；t13 交换机才再次发 PAUSE（t15 到上游），而 t12 发出的 4 帧 t14
  就到达，比 PAUSE 早一拍 → t14 仅剩 3 空位，丢 1 帧（首次丢帧 t14）。
- `(L=1,H=2)`：同样在 t3 发首次 PAUSE，但 t5 PAUSE 到达上游时交换机侧队列
  出队后已降到 1，立刻满足 `q <= L=1` 发 RESUME（t7 到上游）；快速滞回循环
  让 t6 的再次 PAUSE 在 t8 到达上游，及时压住剩余帧；t10 恢复后放出的 4 帧
  在 t12 到达时队列占用 5、恰好 4 个空位，入队后峰值 9，全程无损。

对 C=9 的全量暴力枚举（H=1..9，L=0..H-1，共 45 组）确认：**唯一可行组合
就是 `(L=1,H=2)`**；所有 `L=0` 组合均失败。旧的容量提示 10 来自只探测
`(L=0,H=1)` 的不限容量峰值，并非「允许重选水线」的真实最小容量——后者为 9。

仿真核心 `simulate()` 的逐拍规则（信号到达→上游发送→数据入队→出队→水线
判定，数据/信号同延迟 D）**未做任何语义改动**，只新增了轨迹指纹字段与搜索
/缓存层。

## 3. 修复内容

### `app/simulator.py`

- 重写 `find_waterlines` 为**全水线对搜索**，选优规则严格按题目：
  - H 从小到大枚举；对每个 H **降序扫描全部 L**，第一个可行 L 即该 H 下
    最大可行 L（因此不依赖「可行 L 连续」这一不成立的假设）；
  - `feasible_H` 改为「当前 C 下存在某个可行 L 的全部 H」；新增
    `feasible_pairs=[{"H":h,"L":该H下最大可行L}, ...]`；
  - 推荐 = 最小可行 H + 该 H 下最大可行 L（题述场景即 `(1,2)`）。
- 新增**容量提示** `min_capacity_needed`：在全部 `(L,H)` 上求
  `req(L,H)=max(H, 不限容量仿真峰值)` 的最小值，即「允许重选水线时整批帧
  无损出队的最小容量」。枚举用 `H < 当前最优值` 剪枝（`req>=H`），带评估
  次数与墙钟预算兜底，返回 `min_cap_exact` 标志。题述场景结果为 **9**；
  原 C=5/`10,0,0` 场景结果仍为 **7**（既有测试断言保持不变）。
- **轨迹相同共用结论**：引擎每拍对收发轨迹关键字段做确定性 128 位滚动指纹
  （`SimResult.trace_key`，不使用随机化的内置 hash）；搜索内
  `trace_index` 把相同 `trace_key` 的水线组合映射到同一份 `Verdict`
  （`trace_classes`/`trace_shared` 可观测，题述搜索 6 类轨迹、共用 39 次）。
  另有 `@lru_cache` 的 `verdict_cached` 按完整输入（含 arrivals 元组、
  容量覆盖）缓存轻量结论，跨请求/跨诊断复用；`cache_info()/cache_clear()`
  可供测试与观测。
- **C=5000 性能路径**：
  - 开环参考轨迹峰值 `p0`：`H > p0` 时 PAUSE 永不触发，任意 L 轨迹等价且
    可行，整段 H 一次计入 `feasible_H`（轻量序列下 H=8..5000 全部坍缩计入，
    实际仿真仅个位数组）；
  - 降序 L 使多数 H 只需试 `L=H-1` 一次，常规 C=5000 搜索为 O(C) 次仿真；
  - 新增**严格早期不可控闸门**：数据最早 D+1 拍到交换机、PAUSE 最早 D+1 拍
    发出、最早能抑制的发送对应数据最早第 `3D+1` 拍到达；若开环轨迹在
    `t<=3D` 首次丢帧，则任何水线都无法改变该批在途帧，直接判无解（极端
    大突发 C=5000/单拍 100000 帧不再做 1250 万组枚举）；
  - 主搜索 60 万次评估预算、容量枚举 12 万次/20 秒（闸门路径 2 万次/8 秒）
    兜底；极端规模下以 `feasible_truncated` / `min_cap_exact=false` 如实
    标注，推荐组合在已扫描范围内仍保证正确。
- R=0 分支保持「任何水线都无法排空」的结论与提前终止失败回放，reason 追加
  丢帧诊断（若有）。
- 兜底 `max_ticks` 上界按 `T*(2D+2)+n+100` 放宽，避免超大流量下误触上限。

### `app/web.py`

- `/api/search` 响应新增 `feasible_pairs`、`min_capacity_exact`、
  `feasible_truncated`、`trace_classes`、`trace_shared`、`r_zero`；
  原有字段与 `/api/trial`、校验逻辑不变。

### `app/templates/index.html`

- 新增按钮「填入：题述误报场景（C=9, S=7, R=1, D=2, 3,1,0,3,11）」，
  便于在原页面一键复测；
- 成功横幅改为明确展示推荐 `(L,H)` 的选取理由、**容量提示（最小容量 vs
  当前容量余量/缺口）**、轨迹去重统计与预算截断提示；
- 结果区渲染全部可行 H 为可点击芯片（`H=…` + 该 H 最大可行 L），点击经
  事件委托回填手动试配表单并自动运行该组合回放；
- 无解面板补充失败诊断文案；R=0 时显示专门的「无法排空」信息条；失败回放
  对 `overflow_tick=null`（R=0 提前终止）改用「仿真止于第 N 拍」措辞。

### `tests/test_simulator.py` / `tests/dom_harness.js`

- pytest 由 15 个增至 **23 个**：新增题述场景手算基准、L=0 全失败根因
  复现、搜索推荐/清单/容量 9 回归、指纹等价性、轨迹共用缓存、C=5000 全
  H 清单性能（<10s）、题述场景 HTTP 接口、搜索与手动试配一致性 8 个测试；
- DOM 桩测试新增题述响应渲染（推荐 `(1,2)`、容量 9、芯片属性、回放标签）、
  新示例按钮填充、委托处理器不抛错等断言（8 组检查全过）。

### `README.md`

更新搜索语义、缓存/去重、性能与兜底说明、测试数量与题述预期结果表。

## 4. 实测结果

### 4.1 自动化测试（在 `/workspace` 用 Python 3.11 虚拟环境，依赖按
`requirements.txt` 锁定版本安装：Flask 3.1.3 / gunicorn 23.0.0 / pytest 9）

- `python -m pytest tests/ -v`：**23 passed in 0.21s**（原 15 个测试全部保持
  通过，含 `test_higher_waterline_monotonic_feasibility` 与
  `test_no_solution_single_burst_exceeds_capacity` 的 `min_capacity_needed==7`
  断言）。
- `node tests/dom_harness.js`：**8 组检查全部通过**（含新增题述场景渲染）。
- `python -m py_compile app/*.py run.py`：OK。
- **差分Oracle**：400 组随机小参数（C=1..10、S/R/D 随机、随机到达序列，
  其中 257 组有解），把新搜索与全量暴力枚举（所有 (L,H) 的可行性、
  推荐选择、可行 H 清单、全局最小容量）逐一对比：**mismatches=0**。

### 4.2 启动与原网页 HTTP 复测

本沙箱**没有 Docker 引擎**（无 `docker`/`docker compose` 二进制、无
`/var/run/docker.sock`、无 root/sudo、非特权用户命名空间被禁
`unshare -U` → Operation not permitted、CapEff=0），无法在此环境实际执行
`docker compose up`。作为等价验证，用 **Dockerfile 中完全相同的启动命令**
在 `/workspace` 启动：

```bash
/tmp/pfc-venv/bin/gunicorn --bind 0.0.0.0:8000 --workers 2 --timeout 60 app.web:app
# 日志：Listening at http://0.0.0.0:8000，两个 worker 正常 Booting，无 traceback
```

随后对 `http://127.0.0.1:8000` 实测：

| 复测项 | 结果 |
| --- | --- |
| `GET /` | HTTP 200，页面含新按钮与新脚本（16.5 KB） |
| `POST /api/search` 题述 C=9 场景 | HTTP 200，**16 ms**：`feasible=true, L=1,H=2, feasible_H=[2], feasible_pairs=[{H:2,L:1}], min_capacity_needed=9(exact)`；指标 peak=9 / PAUSE=3 / last_dequeue=20 / horizon=21 / dropped=0 / replay 21 行；trace_classes=6, trace_shared=39 |
| `POST /api/trial (1,2)` | 与搜索推荐完全一致（peak 9、3 次 PAUSE、第 20 拍最后出队、21 行回放） |
| 原无解示例 C=5 `10,0,0,0,0,0` | HTTP 200：`feasible=false, min_cap=7(exact)`；失败回放 5 行、首次丢帧 t5、丢 2；原因给出扩容到 7 的提示 |
| R=0 示例 C=5 `2,2,2,0,0` | `r_zero=true`，原因明确「永远无法排空」；失败回放第 5 拍提前终止（队列 4 + 上游滞留 2） |
| 重复题述搜索 | 1.6 ms / 12.7 ms（模块缓存跨请求复用） |
| 非法水线 `L=H=2` | HTTP 400 + 中文校验错误 |

另外用 Node 22 + 真实 `fetch` 加载**仓库里真实的 `index.html` 内联脚本**
打上述真实 gunicorn（DOM 桩），端到端断言全部通过：新按钮填充 → 自动搜索
渲染「推荐 (L,H)=(1,2)」「最小容量为 9 帧」「H=2/L=1 芯片」、指标卡与
21 拍回放（含 PAUSE/RESUME 样式）→ 回填后手动试配 → 无解示例失败横幅 +
容量 7 + 红行 → R=0 专项提示与回放。脚本：`/tmp/pfc-work/live_dom.js`
（沙箱临时目录，不在仓库内）。

### 4.3 C=5000 性能抽测（`find_waterlines` 单次墙钟）

| 场景 | 耗时 | 结论 |
| --- | --- | --- |
| 题述序列，C=5000 | 15 ms | 推荐 (0,1)（大容量下 H=1/L=0 即无损），`feasible_H=1..5000`，容量提示仍为全局最小 9（由 (1,2) 取得） |
| 轻量默认序列 `4,6,0,0,0,0`，C=5000 | 测试内 <10 s（实测约几十 ms 级） | 全部 5000 个 H 可行，min_cap=7 |
| 中等序列 `[40,60,0,30,11,0,0,0]` S=100/R=10/D=2，C=5000 | 0.87 s | 5000 个 H 全可行，min_cap=100 exact；识别 15 类轨迹、共用结论 87 次 |
| 重相位序列 `[120,80,0,60,200,…]` S=7/R=1/D=3，C=5000 | 4.7 s | 有解 (0,1)，516 拍回放，min_cap=37 exact |
| 极端单突发 `[100000]` S=100000/R=1/D=2，C=5000 | ~10.5 s（含容量枚举 8 s 预算） | 早期闸门 t3≤6 严格判无解；失败回放 3 行（丢 95000，t3）；提示容量 100000（`exact=false`，预算内估计，数值与不可控下界一致） |

## 5. Docker Compose 启动方式（交付环境执行）

仓库 `Dockerfile` / `docker-compose.yml` 未改动且与新代码兼容；在装有
Docker Engine + Compose 的环境（即评测/部署机）执行：

```bash
cd /workspace
docker compose up --build
# 浏览器打开 http://localhost:8000
# 点「填入：题述误报场景…」→「自动搜索无损水线」
# 预期绿色横幅：推荐 (L,H)=(1,2)；可行高水线 H∈{2}；容量提示最小容量 9；
# 指标峰值 9 / PAUSE 3 / 最后出队第 20 拍；下方 21 拍回放。
```

## 6. 未完成项 / 已知限制

1. **本沙箱无法实际运行 Docker Compose**（无 Docker 引擎/套接字/root，且
   禁止用户命名空间），故未产出 `docker compose up` 的真机日志；已用
   Dockerfile 内同一条 gunicorn 命令、同一锁定依赖与 8000 端口完成等价的
   进程级与 HTTP/页面脚本验证。Docker 构建本身只安装
   `requirements.txt`（已在同版本 Python 3.11 虚拟环境验证可安装）。
2. **超大规模流量的单回放开销**：仿真复杂度为 O(仿真拍数)，且推荐组合的
   完整回放保留每拍一行；若输入达到约束上限（200 拍、每拍 100000 帧）且
   R=1、总帧数上千万，单次无损回放可能达数百万拍（旧实现同样如此）。搜索
   本身有评估预算/墙钟兜底与 `*_truncated`/`min_cap_exact` 标注，但超大
   回放的前端表格渲染未做虚拟化；题述场景与常规输入均为数十至数百拍。
3. 前端验证使用 Node DOM 桩 + 真实 fetch 打真实服务，未在真实浏览器
   （Chromium 等二进制在本环境不存在）中做截图级验证；DOM 桩执行了真实
   内联脚本的全部事件与渲染路径。
4. 按约定未创建 git commit（用户未要求）；所有改动都在工作区文件中
   （`app/simulator.py`、`app/web.py`、`app/templates/index.html`、
   `tests/test_simulator.py`、`tests/dom_harness.js`、`README.md`，新增本
   报告 `FIX_REPORT.md`）。

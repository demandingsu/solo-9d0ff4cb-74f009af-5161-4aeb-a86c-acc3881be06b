# 排练反复与批注服务

FastAPI + SQLite 服务：接收小节清单与带编号的反复段，展开演奏顺序，并把批注绑定到**某一次经过**（第几遍）而不是某个位置。

## 规则实现

| 要求 | 实现 |
| --- | --- |
| 每段 1～4 遍 | `app/domain.py::normalize_score`，Pydantic 层 `strict=True` 拒绝字符串 `"2"` |
| 最多两层嵌套 | 计算每个段的嵌套深度，> 2 报错 |
| 区间不得交叉或相同 | 两两比较：只允许**不相交**或**包含**；相同区间单独报错 |
| 外段重来时内段从第一遍走起 | `iter_occurrences` 的递归展开对每个外段遍次重新从 `pass=1` 渲染内段 |
| 演奏顺序 / 每次所处各段遍次 | `GET /scores/{id}/performance`，每步返回 `occurrence_id` 与 `passes: [{number, pass}]`（外层在前） |
| 改遍数后保留的经过带着原批注 | 批注按 `occurrence_id = [小节id, [[段号, 遍次], ...]]` 存储，与序号无关；保留的 id 不变，批注随行走 |
| 删去的经过批注单列 | 改谱时把找不到对应 occurrence 的批注移入 `removed_annotations` 表，`GET .../annotations/removed` 查询 |
| 改回遍数也不自动挂回 | 从未把 `removed_annotations` 的批注写回 `annotations`；测试 `test_removed_ledger_records_each_removal_once` / `test_retained_occurrence_keeps_annotation_after_passes_change` 覆盖 |
| 凭旧顺序交批注，以写入时的谱为准 | 提交时总是用**当前 revision** 的 occurrence 集合判定；`base_revision` 仅用于把旧顺序的 `step_index` 翻译成 occurrence id，以及审计。旧位置上已不存在的经过 → 退回 |
| 同一次经过还在就收下 | `occurrence_id`、`measure_id+passes`、`base_revision+step_index` 三种定位方式，解析出的 occurrence 在当前谱中存在即接受 |
| SQLite 保存谱与批注 | 谱每次修改写入不可变 `revisions` 快照；批注表 + 移除台账 + 提交审计表 |
| Docker Compose + `/docs` | `Dockerfile`、`docker-compose.yml`，首次启动自动 seed 演示谱，Swagger 在 `http://localhost:8000/docs` |

## 连奏补练（legato）

乐句分开练过、合奏接不上时，指挥圈定要连奏的段，再用每次实练记录判定是否真正跑通。

### 数据与规则

| 概念 | 实现 |
| --- | --- |
| 圈定连奏段 | `POST /scores/{id}/legato-segments`，按**当前谱版本**与首尾展开步号（1 起）登记；同时固化两端的 `occurrence_id`，改谱后凭身份而非序号找回 |
| 登记实练 | `POST /scores/{id}/practice-runs`，记录实际用的谱版本 `revision` 与实际走过的 `first_step/last_step`；自动编号（实练号） |
| 事后补记喊停 | `PATCH /scores/{id}/practice-runs/{run_id}`，补 `stop_after_step`（可传 `null` 清除）。喊停后该步之后视为没真正走过 |
| 待重选 | 清单按**当前谱**找回原来圈定的首尾经过：任一端找不到（`start/end_occurrence_not_in_current_score`）或两端当前位置前后倒置（`endpoints_inverted_in_current_score`）即标 `needs_reselect` |
| 跑通 | 其余各段须有**同一次**实练把整段作为连续片段走过：段内无喊停，且逐步对得上小节 ID 与各层反复段编号、遍次（用 `occurrence_id` 精确匹配，不是只看小节号）。通过后附上实练号 |
| 不能拼算 | 匹配只在单次实练的步序列内做连续子串查找（`domain.find_contiguous_sublist`），两次实练各走一半不会拼出跑通 |
| 同一时点判定 | `GET /scores/{id}/legato-checklist` 在单个只读快照事务内读取当前谱、全部圈段与全部实练；改谱、补记喊停与查询交错时，整份清单按同一时点判断 |

清单每项状态：`passed`（含 `matched_run.run_number`）/ `needs_practice` / `needs_reselect`（含原因）。
实练可以登记在旧版本上：只要那次走过的 `occurrence_id` 在当前谱里仍存在且连续覆盖该段，旧实练依然算数（位置后移不影响身份匹配）。

### 经过的身份（关键设计）

```text
occurrence_id = JSON([measure_id, [[section_number, pass], ...]])
例：m5 在外段第 2 遍、内段第 1 遍 → ["m5", [[1, 2], [2, 1]]]
```

identity 不含演奏序号，所以：

- 把外段遍数 2 → 3 时，原来"外段第 2 遍"的经过整体后移，但 id 不变，批注跟着走；
- 内段遍数 3 → 2 时，"内段第 3 遍"的经过消失，其批注进入移除台账；之后改回 3，该 id 重新出现，但批注**不会**自动挂回（需要重新提交）。

## 运行

```bash
docker compose up --build
# Swagger:  http://localhost:8000/docs
# 演示谱首启自动创建；也可 POST /demo/reset 重建
```

本地（不用容器）：

```bash
pip install -r requirements.txt
REHEARSAL_DB=./rehearsal.db uvicorn app.main:app --reload
```

## 主要接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/scores` | 建谱（校验结构），返回 revision 1 |
| GET | `/scores` | 谱列表 |
| GET | `/scores/{id}` | 谱详情 + 版本历史 |
| PUT | `/scores/{id}` | 改谱：新 revision，返回 `kept_annotations` / `removed_annotations` |
| GET | `/scores/{id}/performance?revision=&include_annotations=` | 演奏顺序；可看旧版本 |
| POST | `/scores/{id}/annotations` | 提交批注（`base_revision` 可选） |
| GET | `/scores/{id}/annotations` | 当前批注（含所在经过） |
| GET | `/scores/{id}/annotations/removed` | 已删经过的批注台账 |
| GET | `/scores/{id}/submissions` | 提交审计 |
| POST | `/scores/{id}/legato-segments` | 按当前谱圈定连奏段（首尾步号） |
| GET | `/scores/{id}/legato-segments` | 已圈定的连奏段 |
| POST | `/scores/{id}/practice-runs` | 登记一次实练（版本、首尾步号、可选喊停步） |
| GET | `/scores/{id}/practice-runs` | 实练记录 |
| PATCH | `/scores/{id}/practice-runs/{run_id}` | 事后补记/清除喊停步 |
| GET | `/scores/{id}/legato-checklist` | 连奏清单：跑通/待补练/待重选（同一时点判定） |
| POST | `/demo/reset` | 重建演示数据 |

### 提交示例（指挥拿着旧顺序）

```json
{
  "base_revision": 1,
  "annotations": [
    {"step_index": 25, "text": "这里收住"},
    {"occurrence_id": "[\"m2\",[[1,1]]]", "text": "进入轻一点"},
    {"measure_id": "m5", "passes": [{"number":1,"pass":2},{"number":2,"pass":1}], "text": "按段号定位"}
  ]
}
```

响应分开列 `accepted` 与 `rejected`（含 `reason`：`occurrence_not_in_current_score`、`step_index_out_of_range` 等），整批不会因个别失效项失败。

## 测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

实测：**60 passed**（`tests/test_api.py` 39 个 + `tests/test_legato.py` 21 个），覆盖嵌套展开、外段重来内段归 1、遍历/相同/三层嵌套拒绝、批注随行、删除台账、旧顺序提交、版本快照、审计，以及连奏圈段、实练登记与喊停补记、连续匹配不拼算、逐步 occurrence 校验、改谱后待重选、改谱与喊停交错时的同时点清单等。

## 未完成 / 说明

- 当前环境无 Docker daemon，`docker compose up` 未实际跑过；`docker-compose.yml` YAML 与 `Dockerfile` 已就绪，依赖安装、`pytest` 全绿，并已用 `uvicorn` 实机启动验证 `/health`、`/docs`（HTTP 200）与全部新接口。镜像构建和容器内 `/docs` 演示在具备 Docker 的机器上执行。
- 并发控制依赖 SQLite `BEGIN IMMEDIATE`（写）+ 只读快照事务（清单）与 `busy_timeout`，单进程演示足够；未做多副本写扩展。
- 批注只有纯文本，没有富文本、作者/权限模型。
- 未提供前端页面（仅 Swagger UI）。
- 待重选的连奏段目前只标记原因，不提供"重圈"专用接口；可新建一条连奏段替代旧段（旧段保留在清单中继续显示为待重选）。

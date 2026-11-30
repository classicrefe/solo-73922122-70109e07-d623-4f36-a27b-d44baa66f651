# 现场录音补片服务（FastAPI）

主录现场掉了几段，录音师从**同场备录**把缺样补回来。本服务用 FastAPI 提供补片接口，
严格按拍点对齐做线性换算与插值，并对"补不齐"的情况整单退回。

## 业务规则（实现口径）

1. 每单上传两条 WAV：**16 kHz、单声道、PCM16、时长 ≤ 60 秒**（即 ≤ 960000 采样），
   缺样处已在主录里留占位（占位值不参与计算，交片时被备录值覆盖）。
2. 登记主录上的**缺样区间**（半开 `[start, end)`，从 0 开始的采样号，互不重叠、不越界），
   以及**至少两对同拍采样号**，主录侧与备录侧采样号都必须**严格递增**。
3. **只补主录缺样**：对每个缺样样点，取其相邻两个拍点做线性换算
   `b = b_left + (p - p_left) × (b_right - b_left) / (p_right - p_left)`；
   备录小数位置用相邻两个采样**线性插值**，结果按 **ROUND_HALF_UP（四舍五入，半数远离零）**
   取整。命中拍点时直接取对应备录采样，不做插值。
4. 缺样落在**首尾拍点之外**，或换算所需的**备录样点缺失（越界）**，
   会列出主录上所有补不齐的连续区间，**整次退回**，不产生任何补丁、不能交片。
5. 补片期间可随时**更正拍点与缺样记录**：每次更正版本号 +1，按旧记录签发的在途交片令牌
   **立即全部作废**，必须重新预览才能交片。
6. 交片成功返回**修复号**（`RPR-` 前缀）。归档只保存被修改的补丁段，
   主录中未动的样点始终只在主录原件里存一份；下载时由"原件 + 补丁"重建 WAV。
7. 记录更正或服务重启后，仍可凭修复号下载**交片当时**的 WAV（归档与原件落盘持久化）。
   在途令牌是进程内的一次性安全票据，重启即失效——旧版本在途结果不允许跨重启交片。
8. 凭修复号还可下载**剪辑版**（`/repairs/{repair_id}/edit.wav`）：声音与普通下载
   **逐样点一致**，并为每段归档补片写入一个 cue 标记和 LIST/adtl **具名区域**
   （起点=采样号，长度=样点数），剪辑师在剪辑软件里可直接跳到补过的地方。
   仅支持**单 data 块**的 PCM 主录；原标记的编号、位置、文字逐字节照留
   （哪怕与补片同起点），新编号彼此不同且避开原编号；无关 RIFF 块的内容和顺序照留。
   原标记**重号**或**文字指向不存在的编号**时，剪辑版返回 `422` 并写明原因，
   普通下载不受影响。剪辑版由"原件 + 归档"即时生成，原件与归档保持原样，
   重启后旧修复号仍可导出。

## 接口一览（Swagger 文档：`/docs`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/jobs` | 上传主/备录 WAV 建单（multipart 两个文件字段） |
| PUT | `/jobs/{job_id}/records` | 登记/更正拍点 `cues` 与缺样 `gaps`（表单 JSON 字符串） |
| POST | `/jobs/{job_id}/preview` | 按当前版本试算；可补则签发一次性在途 `token`，否则列出补不齐区间 |
| POST | `/jobs/{job_id}/deliver` | 凭 `token` 交片，成功返回修复号 |
| GET | `/jobs` / `/jobs/{job_id}` | 作业列表 / 详情（含版本、状态、归档信息） |
| GET | `/repairs/{repair_id}` | 修复归档元数据 |
| GET | `/repairs/{repair_id}/wav` | 凭修复号下载交片当时的 WAV |
| GET | `/repairs/{repair_id}/edit.wav` | 凭修复号下载剪辑版 WAV（声音相同，含补片具名区域） |
| GET | `/health` | 健康检查 |

状态码约定：入参/WAV 不合法 `422`；作业或修复号不存在 `404`；
状态冲突（未登记就预览、令牌失效、已交片仍更正等）`409`。
剪辑版因原标记问题（重号、文字指向不存在的编号、多 data 块等）无法生成时 `422` 并写明原因。

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 即可试跑
```

数据（上传原件、`state.json`、修复归档）保存在命名卷 `patch-data`（容器内 `/data`），
容器重启不丢。单 uvicorn worker 运行（作业锁与令牌注册表为进程内结构）。

## 本地不使用 Docker 的运行方式

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
PATCH_DATA_DIR=./data .venv/bin/uvicorn app.main:app --reload
```

## 在 /docs 试跑的最小流程

1. `POST /jobs`：`primary_wav`、`backup_wav` 各选一个符合规格的 WAV，记下 `job_id`。
2. `PUT /jobs/{job_id}/records`：
   - `cues` 示例：`[{"primary":0,"backup":0},{"primary":999,"backup":999}]`
   - `gaps` 示例：`[{"start":100,"end":110}]`
3. `POST /jobs/{job_id}/preview`：查看 `can_deliver`、`segments` 或 `unfillable`，复制 `token`。
4. `POST /jobs/{job_id}/deliver`：表单填 `token`，拿到 `repair_id`。
5. `GET /repairs/{repair_id}/wav`：下载修复后的 WAV。
6. `GET /repairs/{repair_id}/edit.wav`：下载剪辑版——声音相同，补片段已写入
   具名区域（cue + LIST/adtl），剪辑软件里可直接跳转。

## 目录结构

```
app/
  main.py      FastAPI 路由、错误处理、在途令牌与版本控制
  models.py    记录校验、线性换算/插值/四舍五入、补片计划与整单退回判定
  wavio.py     WAV 严格校验（RIFF/fmt，拒绝压缩格式）与渲染
  editwav.py   剪辑版生成：cue/LIST(adtl) 具名区域、原标记与无关块保留
  storage.py   磁盘持久化、作业锁、令牌注册表、归档重建
  schemas.py   Pydantic 模型
tests/         pytest 端到端自测（32 项）
scripts/       真实 HTTP 演练与重启恢复验证脚本
```

## 自测

```bash
.venv/bin/python -m pytest tests/ -q
```

覆盖：WAV 规格校验（非 16k/非 WAV/超 60 秒/恰好 60 秒）、记录校验（拍点不足、
两边递增、区间重叠/越界）、线性插值与四舍五入、首尾拍点外与备录样点缺失的整单退回、
更正后令牌失效与一次性令牌、交片后锁定、空缺样、归档只存补丁段、重启恢复下载、
未知号 404；剪辑版的音频逐样点一致、具名区域（起点/长度/名称）、原标记与无关块
逐字节保留、新编号避让、原标记重号/文字悬空/多 data 块报 422、
重启后剪辑版可导出且原件与归档不改动等。

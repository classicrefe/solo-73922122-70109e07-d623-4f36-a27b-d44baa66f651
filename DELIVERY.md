# 交付说明：按修复号下载剪辑版（含补片区域标记）

## 实现内容

**新接口**：`GET /repairs/{repair_id}/edit.wav`（归档组，Swagger `/docs` 可试下载）。
交片响应与归档元数据新增 `edit_download_url` 字段。

**剪辑版生成**（新模块 `app/editwav.py`，`Storage.rebuild_edit_wav` 即时生成、不落盘）：

- 以**主录原件字节**为底：全部顶层 RIFF 块按原顺序保留，无关块（bext/INFO/未知块等）
  内容逐字节照留；`data` 块内容替换为补后样点（样点数不变，块长不变），
  因此**声音与普通下载逐样点一致**（同一套 `rebuild_samples` 重建逻辑）。
- 每段归档补片写入一个**具名区域**：
  - `cue ` 标记：`dwPosition = dwSampleOffset = 段起点采样号`，`fccChunk='data'`；
  - `LIST/adtl`：`labl` 名称 `"{修复号} PATCH {序号} [start,end)"`，
    `ltxt` 区域记录 `dwSampleLength = 段长样点数`、`dwPurpose='rgn '`。
- 原标记（cue 编号、位置、LIST/adtl 文字）逐字节保留，哪怕与补片同起点；
  已有 `cue `/`LIST(adtl)` 块**原位扩展**，没有则在文件末尾追加；其余块位置不动。
- 新编号从 1 起取最小未用正整数：彼此不同且避开原编号。
- 仅支持**单 data 块**的 PCM 主录；多 data 块报 422。
- 原标记**重号**、adtl 文字**指向不存在的编号**、标记结构损坏 → 抛 `EditVersionError`，
  剪辑版返回 **422 并写明原因**；普通下载不经过该逻辑，照常 200。
- 原件与归档只读不改；重启后凭旧修复号仍可导出（纯函数式生成，无新增持久化状态）。

**其它改动**：`storage.rebuild_wav` 拆出 `rebuild_samples` 供两个下载路径共用；
`tests/test_edit_wav.py` 新增 9 项测试；`scripts/e2e_http.py` 改为上传自带标记与
无关块的主录并核对剪辑版；`scripts/verify_restart.py` 增加重启后剪辑版核对；
README 补充接口、规则与自测说明。

## 实测结果

- `pytest tests/`：**32 项全过**（原 23 + 新 9）。
- 真实 HTTP 演练（uvicorn 独立进程，命令与容器 CMD 一致）：建单 → 首版拍点整单退回 →
  更正 → 交片 → 普通/剪辑版下载。剪辑版核对：音频 500 样点与普通下载逐样点一致；
  块序列 `fmt/cue/abcd/data/LIST` 与原件一致；原标记 `#10@480`（与补片同起点）、`#20@100`
  及文字 `verse`/`hook` 照留；新区域 `#1` 起点 480、`ltxt` 长度 10 样点、
  名称 `RPR-… PATCH 1 [480,490)`；无关块 `abcd` 内容不变。
- **重启后**（同数据目录重起进程）：旧修复号剪辑版 200，区域标记与音频复核一致；
  原件 `primary.wav` 与归档 JSON 字节不变。
- 负例现场核对：原标记重号 / 文字悬空 / 多 data 块 → 剪辑版 422（原因写明），
  普通下载均 200。
- `/docs` 与 `openapi.json` 均含 `/repairs/{repair_id}/edit.wav`。

## 未完成项 / 限制

- 本环境无 Docker（无 daemon 与 CLI），`docker compose up` 未实际执行；
  Dockerfile/compose 未改动，已用与容器完全相同的 uvicorn 启动命令完成等效验证。
- 多 data 块主录不出剪辑版（需求口径为单 data 块），报 422；普通下载不受影响。
- 区域名固定 ASCII（避免各剪辑软件对 labl 编码的歧义）；`ltxt` 的
  country/language/dialect/codepage 字段置 0。
- 原文件 RIFF 总长字段若本身不规范，剪辑版会按实际块重算（视为修正而非保留）。

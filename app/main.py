"""FastAPI 补片接口主程序。

流程：
  POST /jobs              上传主录/备录 WAV 建单
  PUT  /jobs/{id}/records 更正拍点与缺样记录（版本号 +1，旧在途令牌全部作废）
  POST /jobs/{id}/preview 按当前版本试算补片，可补时签发一次性在途令牌
  POST /jobs/{id}/deliver 凭在途令牌交片，成功后给修复号并归档（只存补丁）
  GET  /repairs/{repair_id}        查归档元数据
  GET  /repairs/{repair_id}/wav    凭修复号下载当时的 WAV（更正/重启后仍可下载）
  GET  /repairs/{repair_id}/edit.wav  下载剪辑版：声音与普通下载逐样点一致，
                                   并为每段归档补片写入 cue/LIST(adtl) 具名区域
"""
from __future__ import annotations

import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Path as PathParam, UploadFile
from fastapi.responses import JSONResponse, Response

from .editwav import EditVersionError
from .models import (
    ValidationError,
    plan_patch,
    validate_cues,
    validate_gaps,
)
from .schemas import (
    DeliverOut,
    HealthOut,
    JobOut,
    PreviewOut,
    RepairMetaOut,
)
from .storage import JobNotFound, RepairNotFound, Storage
from .wavio import WavFormatError

DATA_DIR = os.environ.get("PATCH_DATA_DIR", os.path.join(os.getcwd(), "data"))


class JsonFormError(ValueError):
    """表单里的 JSON 字段无法解析。"""


def _error(status_code: int, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"detail": detail})


def _parse_json_field(raw: str, field_name: str) -> Any:
    if not isinstance(raw, str) or not raw.strip():
        raise JsonFormError(f"表单字段 {field_name} 必须是非空 JSON 字符串")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise JsonFormError(f"表单字段 {field_name} 不是合法 JSON：{exc.msg}") from exc


storage = Storage(DATA_DIR)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Storage 在导入时已完成磁盘加载；此处仅暴露数据目录便于排查
    app.state.data_dir = DATA_DIR
    yield


app = FastAPI(
    title="现场录音补片接口",
    description=(
        "主录缺样处从同场备录补回。上传两条 16 kHz/单声道/PCM16、≤60 秒的 WAV，"
        "登记两边缺样区间与至少两对同拍采样号（两边采样号均须严格递增）。"
        "仅补主录缺样，按相邻拍点线性换算备录位置，小数位置线性插值后四舍五入。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


# --------------------------------------------------------------------------- #
# 统一错误处理
# --------------------------------------------------------------------------- #
@app.exception_handler(WavFormatError)
async def _wav_error_handler(_request, exc: WavFormatError):
    return _error(422, f"WAV 校验失败：{exc}")


@app.exception_handler(ValidationError)
async def _validation_error_handler(_request, exc: ValidationError):
    return _error(422, str(exc))


@app.exception_handler(JsonFormError)
async def _json_form_error_handler(_request, exc: JsonFormError):
    return _error(422, str(exc))


@app.exception_handler(JobNotFound)
async def _job_not_found_handler(_request, exc: JobNotFound):
    return _error(404, f"作业不存在：{exc.args[0]}")


@app.exception_handler(RepairNotFound)
async def _repair_not_found_handler(_request, exc: RepairNotFound):
    return _error(404, f"修复号不存在：{exc.args[0]}")


@app.exception_handler(EditVersionError)
async def _edit_version_error_handler(_request, exc: EditVersionError):
    # 原件标记结构问题只影响剪辑版；普通下载照常
    return _error(422, f"无法生成剪辑版：{exc}")


def _require_patching(rec) -> None:
    if rec.status == "delivered":
        raise HTTPException(status_code=409, detail="作业已交片归档，记录锁定，不能再更正或交片")


def _compute_plan(rec):
    primary = storage.read_primary_samples(rec.job_id)
    backup = storage.read_backup_samples(rec.job_id)
    gaps = validate_gaps(rec.gaps, len(primary))
    cues = validate_cues(rec.cues, len(primary), len(backup))
    return plan_patch(cues, gaps, primary, backup, rec.version), primary, backup


# --------------------------------------------------------------------------- #
# 路由
# --------------------------------------------------------------------------- #
@app.get("/health", response_model=HealthOut, tags=["运维"])
def health() -> HealthOut:
    return HealthOut(status="ok", jobs=len(storage.list_jobs()))


@app.post("/jobs", response_model=JobOut, status_code=201, tags=["作业"])
async def create_job(
    primary_wav: UploadFile = File(..., description="现场主录 WAV（16 kHz/单声道/PCM16/≤60s）"),
    backup_wav: UploadFile = File(..., description="同场备录 WAV（同规格）"),
) -> JobOut:
    primary_raw = await primary_wav.read()
    backup_raw = await backup_wav.read()
    if not primary_raw or not backup_raw:
        raise HTTPException(status_code=422, detail="主录与备录 WAV 都不能为空")
    # 作业号由 uuid 生成，创建无共享可变状态，无需加锁
    rec = storage.create_job(primary_raw, backup_raw)
    return JobOut(**_job_payload(rec))


@app.put("/jobs/{job_id}/records", response_model=JobOut, tags=["作业"])
def update_records(
    job_id: str,
    cues: str = Form(..., description='同拍采样号 JSON 数组，如 [{"primary":0,"backup":10}, ...]，至少两对，两边均严格递增'),
    gaps: str = Form(..., description='主录缺样区间 JSON 数组，半开区间，如 [{"start":100,"end":120}]'),
) -> JobOut:
    with storage.get_lock(job_id):
        rec = storage.get_job(job_id)
        _require_patching(rec)
        raw_cues = _parse_json_field(cues, "cues")
        raw_gaps = _parse_json_field(gaps, "gaps")
        if not isinstance(raw_cues, list) or not isinstance(raw_gaps, list):
            raise JsonFormError("cues 与 gaps 必须都是 JSON 数组")
        # 先校验再落盘（读取原件以取得长度边界）
        primary = storage.read_primary_samples(job_id)
        backup = storage.read_backup_samples(job_id)
        cue_objs = validate_cues(raw_cues, len(primary), len(backup))
        gap_objs = validate_gaps(raw_gaps, len(primary))
        rec = storage.update_records(
            job_id,
            cues=[{"primary": c.primary, "backup": c.backup} for c in cue_objs],
            gaps=[{"start": g.start, "end": g.end} for g in gap_objs],
        )
        # 记录一经更正，按旧记录计算的在途结果一律不能交片
        storage.drop_job_tokens(job_id)
        return JobOut(**_job_payload(rec))


@app.post("/jobs/{job_id}/preview", response_model=PreviewOut, tags=["补片"])
def preview(job_id: str) -> PreviewOut:
    with storage.get_lock(job_id):
        rec = storage.get_job(job_id)
        _require_patching(rec)
        if not rec.cues:
            raise HTTPException(status_code=409, detail="请先登记拍点与缺样记录（PUT /jobs/{job_id}/records）")
        plan, _primary, _backup = _compute_plan(rec)
        token = storage.issue_token(job_id, rec.version, plan)
        if plan.can_deliver:
            message = "全部缺样可补；请携带 token 在记录未被更正前调用 /deliver 交片"
        else:
            message = "存在补不齐的区间，整单退回；请更正拍点或缺样记录后重新预览"
        return PreviewOut(
            job_id=job_id,
            version=plan.version,
            can_deliver=plan.can_deliver,
            fill_count=len(plan.fills),
            token=token,
            segments=plan.fill_segments,
            unfillable=plan.unfillable,
            message=message,
        )


@app.post("/jobs/{job_id}/deliver", response_model=DeliverOut, tags=["补片"])
def deliver(
    job_id: str,
    token: str = Form(..., description="preview 签发的在途交片令牌，一次性且与版本绑定"),
) -> DeliverOut:
    with storage.get_lock(job_id):
        rec = storage.get_job(job_id)
        _require_patching(rec)
        try:
            entry = storage.consume_token(token, job_id)
        except KeyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if entry.version != rec.version:
            # 令牌已在更正时统一作废，这里再做一次防御性校验
            raise HTTPException(status_code=409, detail="令牌属于旧版本记录，已不能交片，请重新预览")
        if not entry.can_deliver:
            raise HTTPException(status_code=409, detail="该试算结果含补不齐区间，整单退回，不能交片")

        plan, _primary, _backup = _compute_plan(rec)
        if not plan.can_deliver or plan.version != entry.version:
            raise HTTPException(status_code=409, detail="记录在试算后发生变化，请重新预览后再交片")

        repair_id = "RPR-" + uuid.uuid4().hex[:16]
        manifest = {
            "repair_id": repair_id,
            "job_id": job_id,
            "source_version": rec.version,
            "delivered_at": time.time(),
            "primary_total": rec.primary_total,
            "backup_total": rec.backup_total,
            "cues": rec.cues,
            "gaps": rec.gaps,
            "fill_count": len(plan.fills),
            # 归档只存被修改的样点；未动样点不复制，主录原件里只存一份
            "segments": plan.fill_segments,
        }
        storage.deliver(job_id, manifest)
        return DeliverOut(
            job_id=job_id,
            repair_id=repair_id,
            version=rec.version,
            fill_count=len(plan.fills),
            delivered_at=manifest["delivered_at"],
            download_url=f"/repairs/{repair_id}/wav",
            edit_download_url=f"/repairs/{repair_id}/edit.wav",
        )


@app.get("/jobs", response_model=list[JobOut], tags=["作业"])
def list_jobs() -> list[JobOut]:
    return [JobOut(**_job_payload(r)) for r in storage.list_jobs()]


@app.get("/jobs/{job_id}", response_model=JobOut, tags=["作业"])
def get_job(job_id: str) -> JobOut:
    return JobOut(**_job_payload(storage.get_job(job_id)))


@app.get("/repairs/{repair_id}", response_model=RepairMetaOut, tags=["归档"])
def get_repair(repair_id: str = PathParam(..., pattern=r"^RPR-[0-9a-f]{16}$")) -> RepairMetaOut:
    manifest = _find_manifest(repair_id)
    return _repair_payload(manifest)


@app.get("/repairs/{repair_id}/wav", tags=["归档"])
def download_repair_wav(repair_id: str = PathParam(..., pattern=r"^RPR-[0-9a-f]{16}$")) -> Response:
    """凭修复号下载交片当时的 WAV；更正记录或服务重启后仍然有效。"""
    manifest = _find_manifest(repair_id)
    wav_bytes = storage.rebuild_wav(manifest["job_id"], manifest)
    return Response(
        content=wav_bytes,
        media_type="audio/wav",
        headers={"Content-Disposition": f'attachment; filename="{repair_id}.wav"'},
    )


@app.get("/repairs/{repair_id}/edit.wav", tags=["归档"])
def download_repair_edit_wav(repair_id: str = PathParam(..., pattern=r"^RPR-[0-9a-f]{16}$")) -> Response:
    """凭修复号下载**剪辑版** WAV：声音与普通下载逐样点一致，并为每段归档补片
    写入 cue 标记与 LIST/adtl 具名区域（起点=采样号，长度=样点数），剪辑软件
    可直接跳到补过的地方。

    仅支持单 data 块的 PCM 主录；原标记（编号、位置、文字）与无关 RIFF 块
    逐字节照留，新编号彼此不同且避开原编号。原标记重号或文字指向不存在的
    编号时返回 422 并写明原因（普通下载不受影响）。原件与归档保持原样，
    重启后旧修复号仍可导出。
    """
    manifest = _find_manifest(repair_id)
    wav_bytes = storage.rebuild_edit_wav(manifest["job_id"], manifest)
    return Response(
        content=wav_bytes,
        media_type="audio/wav",
        headers={"Content-Disposition": f'attachment; filename="{repair_id}-edit.wav"'},
    )


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #
def _job_payload(rec) -> dict:
    return {
        "job_id": rec.job_id,
        "created_at": rec.created_at,
        "updated_at": rec.updated_at,
        "version": rec.version,
        "status": rec.status,
        "primary_total": rec.primary_total,
        "backup_total": rec.backup_total,
        "cues": rec.cues,
        "gaps": rec.gaps,
        "delivered": rec.delivered,
    }


def _repair_payload(manifest: dict) -> RepairMetaOut:
    repair_id = manifest["repair_id"]
    return RepairMetaOut(
        repair_id=repair_id,
        job_id=manifest["job_id"],
        source_version=manifest["source_version"],
        delivered_at=manifest["delivered_at"],
        primary_total=manifest["primary_total"],
        backup_total=manifest["backup_total"],
        fill_count=manifest["fill_count"],
        cues=manifest["cues"],
        gaps=manifest["gaps"],
        segments=manifest["segments"],
        download_url=f"/repairs/{repair_id}/wav",
        edit_download_url=f"/repairs/{repair_id}/edit.wav",
    )


def _find_manifest(repair_id: str) -> dict:
    for rec in storage.list_jobs():
        archive = storage.job_dir(rec.job_id) / "archive" / f"{repair_id}.json"
        if archive.exists():
            return storage.load_manifest(rec.job_id, repair_id)
    raise RepairNotFound(repair_id)

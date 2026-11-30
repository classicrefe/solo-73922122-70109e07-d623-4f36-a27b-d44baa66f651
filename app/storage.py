"""持久化与进程内状态。

磁盘布局（PATCH_DATA_DIR，默认 ./data）：
  jobs/{job_id}/primary.wav        主录原件（不可变）
  jobs/{job_id}/backup.wav         备录原件（不可变）
  jobs/{job_id}/state.json         作业元数据、当前版记录、交付状态
  jobs/{job_id}/archive/{repair_id}.json   交片归档（只存补丁段，不复制未动样点）

重启后 state.json 与归档全部恢复，凭修复号可重建并下载当时的 WAV。
在途交片令牌（token）是进程内安全机制，重启即失效——这是有意设计：
重启后旧版本的在途结果不应再被交片。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .editwav import build_edit_wav
from .wavio import parse_wav, render_wav


class JobNotFound(KeyError):
    """作业号不存在。"""


class RepairNotFound(KeyError):
    """修复号不存在。"""


@dataclass
class JobRecord:
    job_id: str
    created_at: float
    updated_at: float
    primary_total: int
    backup_total: int
    version: int = 0  # 0=尚未登记记录；每次登记/更正 +1，首次登记后为 1
    cues: list[dict] = field(default_factory=list)
    gaps: list[dict] = field(default_factory=list)
    status: str = "patching"  # patching | delivered
    delivered: dict | None = None  # 交片后写入修复号等归档信息


@dataclass
class TokenEntry:
    token: str
    job_id: str
    version: int
    created_at: float
    can_deliver: bool
    fill_count: int
    unfillable: list[dict]


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _atomic_write_json(path: Path, obj: dict) -> None:
    _atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8"))


class Storage:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.jobs_dir = self.root / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self._jobs: dict[str, JobRecord] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._tokens: dict[str, TokenEntry] = {}
        self._registry_lock = threading.Lock()
        self._load()

    # ------------------------------------------------------------------ #
    # 启动加载
    # ------------------------------------------------------------------ #
    def _load(self) -> None:
        for state_path in self.jobs_dir.glob("*/state.json"):
            with open(state_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            rec = JobRecord(**raw)
            self._jobs[rec.job_id] = rec
            self._locks[rec.job_id] = threading.Lock()

    # ------------------------------------------------------------------ #
    # 作业目录与锁
    # ------------------------------------------------------------------ #
    def job_dir(self, job_id: str) -> Path:
        return self.jobs_dir / job_id

    def get_lock(self, job_id: str) -> threading.Lock:
        with self._registry_lock:
            if job_id not in self._locks:
                self._locks[job_id] = threading.Lock()
            return self._locks[job_id]

    def get_job(self, job_id: str) -> JobRecord:
        rec = self._jobs.get(job_id)
        if rec is None:
            raise JobNotFound(job_id)
        return rec

    def list_jobs(self) -> list[JobRecord]:
        return sorted(self._jobs.values(), key=lambda r: r.created_at)

    # ------------------------------------------------------------------ #
    # 创建 / 更正 / 交片
    # ------------------------------------------------------------------ #
    def create_job(self, primary_raw: bytes, backup_raw: bytes) -> JobRecord:
        primary = parse_wav(primary_raw)
        backup = parse_wav(backup_raw)
        job_id = uuid.uuid4().hex[:12]
        jdir = self.job_dir(job_id)
        jdir.mkdir(parents=True, exist_ok=False)
        _atomic_write(jdir / "primary.wav", primary_raw)
        _atomic_write(jdir / "backup.wav", backup_raw)
        now = time.time()
        rec = JobRecord(
            job_id=job_id,
            created_at=now,
            updated_at=now,
            primary_total=len(primary),
            backup_total=len(backup),
        )
        with self._registry_lock:
            self._jobs[job_id] = rec
            self._locks[job_id] = threading.Lock()
        self._persist(rec)
        return rec

    def update_records(self, job_id: str, cues: list[dict], gaps: list[dict]) -> JobRecord:
        rec = self.get_job(job_id)
        rec.cues = cues
        rec.gaps = gaps
        rec.version += 1
        rec.updated_at = time.time()
        self._persist(rec)
        return rec

    def deliver(self, job_id: str, manifest: dict) -> JobRecord:
        rec = self.get_job(job_id)
        archive_dir = self.job_dir(job_id) / "archive"
        _atomic_write_json(archive_dir / f"{manifest['repair_id']}.json", manifest)
        rec.status = "delivered"
        rec.delivered = {
            "repair_id": manifest["repair_id"],
            "version": manifest["source_version"],
            "delivered_at": manifest["delivered_at"],
            "fill_count": manifest["fill_count"],
            "unfillable": [],
        }
        rec.updated_at = time.time()
        self._persist(rec)
        return rec

    def _persist(self, rec: JobRecord) -> None:
        _atomic_write_json(self.job_dir(rec.job_id) / "state.json", asdict(rec))

    # ------------------------------------------------------------------ #
    # 原件读取与修复归档
    # ------------------------------------------------------------------ #
    def read_primary_samples(self, job_id: str) -> list[int]:
        return parse_wav((self.job_dir(job_id) / "primary.wav").read_bytes())

    def read_backup_samples(self, job_id: str) -> list[int]:
        return parse_wav((self.job_dir(job_id) / "backup.wav").read_bytes())

    def load_manifest(self, job_id: str, repair_id: str) -> dict:
        path = self.job_dir(job_id) / "archive" / f"{repair_id}.json"
        if not path.exists():
            raise RepairNotFound(repair_id)
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def rebuild_samples(self, job_id: str, manifest: dict) -> list[int]:
        """主录原件 + 归档补丁段重建交付时的样点；未动样点始终来自同一份原件。"""
        samples = self.read_primary_samples(job_id)
        if len(samples) != manifest["primary_total"]:
            raise RuntimeError("主录原件长度与归档不一致，拒绝重建")
        for seg in manifest["segments"]:
            start, end = seg["start"], seg["end"]
            values = seg["values"]
            if end - start != len(values):
                raise RuntimeError("归档补丁段长度不合法")
            samples[start:end] = values
        return samples

    def rebuild_wav(self, job_id: str, manifest: dict) -> bytes:
        return render_wav(self.rebuild_samples(job_id, manifest))

    def rebuild_edit_wav(self, job_id: str, manifest: dict) -> bytes:
        """生成剪辑版：原件 RIFF 结构照留，data 换补后样点，补片段写入具名区域。

        只读原件与归档，即时生成，不落盘、不改动任何已存文件。
        """
        raw = (self.job_dir(job_id) / "primary.wav").read_bytes()
        samples = self.rebuild_samples(job_id, manifest)
        return build_edit_wav(raw, samples, manifest["segments"], manifest["repair_id"])

    # ------------------------------------------------------------------ #
    # 在途令牌（进程内，重启清空）
    # ------------------------------------------------------------------ #
    def issue_token(self, job_id: str, version: int, plan) -> str:
        token = uuid.uuid4().hex
        entry = TokenEntry(
            token=token,
            job_id=job_id,
            version=version,
            created_at=time.time(),
            can_deliver=plan.can_deliver,
            fill_count=len(plan.fills),
            unfillable=plan.unfillable,
        )
        with self._registry_lock:
            self._tokens[token] = entry
        return token

    def consume_token(self, token: str, job_id: str) -> TokenEntry:
        """取出并立即作废令牌（一次性），同时校验归属。"""
        with self._registry_lock:
            entry = self._tokens.pop(token, None)
        if entry is None or entry.job_id != job_id:
            raise KeyError("交片令牌无效或已失效（更正记录或重启后须重新预览）")
        return entry

    def drop_job_tokens(self, job_id: str) -> int:
        """更正记录后作废该作业全部在途令牌。"""
        with self._registry_lock:
            stale = [t for t, e in self._tokens.items() if e.job_id == job_id]
            for t in stale:
                self._tokens.pop(t, None)
        return len(stale)

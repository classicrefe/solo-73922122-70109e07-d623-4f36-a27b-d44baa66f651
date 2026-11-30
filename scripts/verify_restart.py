"""独立进程验证：模拟服务重启后从磁盘恢复，并凭修复号重建 WAV 与剪辑版。

与正在运行的服务进程完全独立，只用同一数据目录，验证持久化自包含。
"""
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.storage import Storage
from app.wavio import parse_wav

DATA_DIR = "/workspace/.run-data"


def read_chunks(raw):
    pos, out = 12, []
    while pos + 8 <= len(raw):
        cid = raw[pos:pos + 4]
        (size,) = struct.unpack_from("<I", raw, pos + 4)
        out.append((cid, raw[pos + 8:pos + 8 + size]))
        pos += 8 + size + (size & 1)
    return out


def main() -> None:
    storage = Storage(DATA_DIR)  # 重新扫描磁盘，等价于重启后的加载
    jobs = storage.list_jobs()
    assert jobs, "磁盘上没有恢复出任何作业"
    rec = jobs[0]
    print(f"重启恢复：作业 {rec.job_id}，状态 {rec.status}，版本 {rec.version}，"
          f"拍点 {len(rec.cues)} 对，缺样 {len(rec.gaps)} 段")
    assert rec.status == "delivered"

    repair_id = rec.delivered["repair_id"]
    manifest = storage.load_manifest(rec.job_id, repair_id)
    wav_bytes = storage.rebuild_wav(rec.job_id, manifest)
    samples = parse_wav(wav_bytes)

    # 与 e2e_http 场景一致：480..489 为备录值，其余为主录占位 0
    backup = [(s * 3 - 1000) for s in range(500)]
    assert samples[480:490] == backup[480:490]
    assert samples[:480] == [0] * 480 and samples[490:] == [0] * 10
    assert manifest["fill_count"] == 10
    print(f"凭修复号 {repair_id} 重建 WAV：{len(samples)} 采样，补丁 10 点逐点核对通过")

    # 剪辑版：重启后旧修复号仍可导出；音频一致，补片段带具名区域
    edit_bytes = storage.rebuild_edit_wav(rec.job_id, manifest)
    assert parse_wav(edit_bytes) == samples, "剪辑版音频须与普通重建逐样点一致"
    chunks = dict()
    for cid, body in read_chunks(edit_bytes):
        chunks.setdefault(cid, body)
    cue = chunks[b"cue "]
    (n_cues,) = struct.unpack_from("<I", cue, 0)
    entries = [struct.unpack_from("<II4sIII", cue, 4 + 24 * i) for i in range(n_cues)]
    region = [e for e in entries if e[1] == 480 and e[0] not in (10, 20)]
    assert len(region) == 1, f"重启后剪辑版缺少补片区域标记：{entries}"
    print(f"重启后剪辑版可导出：区域标记 #{region[0][0]} 起点 480，音频与普通下载一致")
    print("重启恢复验证通过。")


if __name__ == "__main__":
    sys.exit(main())

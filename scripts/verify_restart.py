"""独立进程验证：模拟服务重启后从磁盘恢复，并凭修复号重建 WAV。

与正在运行的服务进程完全独立，只用同一数据目录，验证持久化自包含。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.storage import Storage
from app.wavio import parse_wav

DATA_DIR = "/workspace/.run-data"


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
    print("重启恢复验证通过。")


if __name__ == "__main__":
    sys.exit(main())

"""端到端自测：建单、更正、试算、整单退回、交片、归档、重启恢复。"""
from __future__ import annotations

import json
import wave

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import round_half_up
from app.storage import Storage
from app.wavio import MAX_SAMPLES, parse_wav, render_wav


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #
def wav(samples: list[int], rate: int = 16000) -> bytes:
    if rate != 16000:  # 直接用 wave 造非 16k 文件用于负例
        import io
        import struct

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
        return buf.getvalue()
    return render_wav(samples)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr("app.main.storage", Storage(tmp_path))
    return TestClient(app)


def create(client, primary: list[int], backup: list[int]):
    resp = client.post(
        "/jobs",
        files={
            "primary_wav": ("primary.wav", wav(primary), "audio/wav"),
            "backup_wav": ("backup.wav", wav(backup), "audio/wav"),
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["job_id"]


def put_records(client, job_id, cues, gaps, expected: int = 200):
    resp = client.put(
        f"/jobs/{job_id}/records",
        data={"cues": json.dumps(cues), "gaps": json.dumps(gaps)},
    )
    assert resp.status_code == expected, resp.text
    return resp


def preview(client, job_id, expected: int = 200):
    resp = client.post(f"/jobs/{job_id}/preview")
    assert resp.status_code == expected, resp.text
    return resp.json()


def deliver(client, job_id, token, expected: int = 200):
    resp = client.post(f"/jobs/{job_id}/deliver", data={"token": token})
    assert resp.status_code == expected, resp.text
    return resp.json()


# --------------------------------------------------------------------------- #
# 数值规则
# --------------------------------------------------------------------------- #
def test_round_half_up():
    assert round_half_up(0.5) == 1
    assert round_half_up(1.5) == 2
    assert round_half_up(2.4) == 2
    assert round_half_up(-0.5) == -1  # ROUND_HALF_UP：半数远离零
    assert round_half_up(-1.5) == -2
    assert round_half_up(-2.6) == -3


# --------------------------------------------------------------------------- #
# WAV 校验
# --------------------------------------------------------------------------- #
def test_reject_bad_wav(client):
    good = wav([1, 2, 3])
    # 非 16k
    r = client.post(
        "/jobs",
        files={
            "primary_wav": ("a.wav", wav([1, 2, 3], rate=8000), "audio/wav"),
            "backup_wav": ("b.wav", wav([1, 2, 3]), "audio/wav"),
        },
    )
    assert r.status_code == 422 and "16000" in r.json()["detail"]
    # 不是 WAV
    r = client.post(
        "/jobs",
        files={
            "primary_wav": ("a.wav", b"not-a-wav", "audio/wav"),
            "backup_wav": ("b.wav", good, "audio/wav"),
        },
    )
    assert r.status_code == 422
    # 超 60 秒
    r = client.post(
        "/jobs",
        files={
            "primary_wav": ("a.wav", wav([0] * (MAX_SAMPLES + 1)), "audio/wav"),
            "backup_wav": ("b.wav", good, "audio/wav"),
        },
    )
    assert r.status_code == 422 and "60" in r.json()["detail"]


def test_accept_exactly_60_seconds():
    assert len(parse_wav(wav([0] * MAX_SAMPLES))) == MAX_SAMPLES


# --------------------------------------------------------------------------- #
# 主流程：补片 + 交片 + 下载校验
# --------------------------------------------------------------------------- #
def test_happy_flow_and_wav_content(client):
    n = 1000
    primary = [i % 200 - 100 for i in range(n)]
    backup = [(v * 7 + 13) for v in range(n)]  # 备录内容独立可辨识
    gap = {"start": 100, "end": 110}
    primary_original = primary.copy()
    for s in range(gap["start"], gap["end"]):  # 缺样处留占位（零）
        primary[s] = 0

    job_id = create(client, primary, backup)
    cues = [{"primary": 0, "backup": 0}, {"primary": 999, "backup": 999}]
    put_records(client, job_id, cues, [gap])

    p = preview(client, job_id)
    assert p["can_deliver"] is True
    assert p["fill_count"] == 10
    assert p["version"] == 1
    assert p["segments"] == [{"start": 100, "end": 110, "count": 10,
                              "values": [backup[s] for s in range(100, 110)]}]

    d = deliver(client, job_id, p["token"])
    repair_id = d["repair_id"]
    assert repair_id.startswith("RPR-")

    # 下载并逐样点核对：缺样处=备录值，其余=主录原值
    r = client.get(f"/repairs/{repair_id}/wav")
    assert r.status_code == 200
    assert r.headers["content-type"] == "audio/wav"
    fixed = parse_wav(r.content)
    assert len(fixed) == n
    for s in range(n):
        if gap["start"] <= s < gap["end"]:
            assert fixed[s] == backup[s]
        else:
            assert fixed[s] == primary_original[s]

    # 元数据接口
    meta = client.get(f"/repairs/{repair_id}").json()
    assert meta["fill_count"] == 10 and meta["source_version"] == 1


def test_linear_interpolation_with_half_up(client):
    # 映射：拍点 (0,0) 与 (4,6)，主录 p=3 -> 备录位置 4.5，取 backup[4]/backup[5] 均值
    primary = [0] * 10
    backup = [0, 0, 0, 0, 0, 1, 0, 0, 0, 0]  # backup[4]=0, backup[5]=1 -> 0.5 四舍五入=1
    job_id = create(client, primary, backup)
    cues = [{"primary": 0, "backup": 0}, {"primary": 4, "backup": 6}]
    put_records(client, job_id, cues, [{"start": 2, "end": 4}])  # p=2->3.0, p=3->4.5
    p = preview(client, job_id)
    assert p["can_deliver"] is True
    assert p["segments"][0]["values"] == [backup[3], 1]


def test_unfillable_outside_first_last_cues(client):
    primary, backup = [0] * 100, [0] * 100
    job_id = create(client, primary, backup)
    cues = [{"primary": 10, "backup": 10}, {"primary": 20, "backup": 20}]
    put_records(client, job_id, cues, [{"start": 0, "end": 5}, {"start": 50, "end": 52}])
    p = preview(client, job_id)
    assert p["can_deliver"] is False
    assert p["fill_count"] == 0
    assert p["unfillable"] == [
        {"start": 0, "end": 5, "count": 5},
        {"start": 50, "end": 52, "count": 2},
    ]
    # 整单退回：带 token 也不能交片
    deliver(client, job_id, p["token"], expected=409)


def test_unfillable_backup_sample_missing(client):
    # 备录更短：拍点 (0,0),(90,49)，主录 91 号以后换算出的备录位置越界
    primary, backup = [0] * 100, [0] * 50
    job_id = create(client, primary, backup)
    cues = [{"primary": 0, "backup": 0}, {"primary": 90, "backup": 49}]
    put_records(client, job_id, cues, [{"start": 85, "end": 95}])
    p = preview(client, job_id)
    assert p["can_deliver"] is False
    # 85..90 可补（备录位置 <=49），91..94 补不齐
    assert p["unfillable"] == [{"start": 91, "end": 95, "count": 4}]
    deliver(client, job_id, p["token"], expected=409)


# --------------------------------------------------------------------------- #
# 记录更正与在途令牌
# --------------------------------------------------------------------------- #
def test_correction_invalidates_inflight_token(client):
    primary, backup = [0] * 100, [0] * 100
    job_id = create(client, primary, backup)
    put_records(client, job_id,
                [{"primary": 0, "backup": 0}, {"primary": 99, "backup": 99}],
                [{"start": 10, "end": 12}])
    token = preview(client, job_id)["token"]

    # 更正拍点（版本号递增），旧在途结果立即失效
    r = put_records(client, job_id,
                    [{"primary": 0, "backup": 0}, {"primary": 99, "backup": 98}],
                    [{"start": 10, "end": 12}])
    assert r.json()["version"] == 2
    deliver(client, job_id, token, expected=409)

    # 令牌一次性：重新预览交片成功后，同一 token 不能再用
    p2 = preview(client, job_id)
    d = deliver(client, job_id, p2["token"])
    deliver(client, job_id, p2["token"], expected=409)
    assert d["version"] == 2
    assert client.get(f"/jobs/{job_id}").json()["status"] == "delivered"


def test_delivered_job_is_locked(client):
    primary, backup = [0] * 100, [0] * 100
    job_id = create(client, primary, backup)
    put_records(client, job_id,
                [{"primary": 0, "backup": 0}, {"primary": 99, "backup": 99}],
                [{"start": 10, "end": 12}])
    token = preview(client, job_id)["token"]
    deliver(client, job_id, token)
    # 交片后记录锁定
    put_records(client, job_id,
                [{"primary": 0, "backup": 0}, {"primary": 99, "backup": 99}],
                [{"start": 10, "end": 12}], expected=409)
    assert client.post(f"/jobs/{job_id}/preview").status_code == 409


# --------------------------------------------------------------------------- #
# 入参校验
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "cues,gaps,needle",
    [
        ([{"primary": 0, "backup": 0}], [], "至少需要两对"),
        ([{"primary": 0, "backup": 0}, {"primary": 0, "backup": 1}], [], "严格递增"),
        ([{"primary": 1, "backup": 0}, {"primary": 0, "backup": 1}], [], "严格递增"),
        ([{"primary": 0, "backup": 2}, {"primary": 1, "backup": 2}], [], "严格递增"),
        ([{"primary": 0, "backup": 0}, {"primary": 99, "backup": 99}],
         [{"start": 10, "end": 5}], "start < end"),
        ([{"primary": 0, "backup": 0}, {"primary": 99, "backup": 99}],
         [{"start": 10, "end": 50}, {"start": 40, "end": 60}], "重叠"),
        ([{"primary": 0, "backup": 0}, {"primary": 99, "backup": 99}],
         [{"start": 0, "end": 101}], "越界"),
        ([{"primary": -1, "backup": 0}, {"primary": 99, "backup": 99}], [], "越界"),
    ],
)
def test_record_validation(client, cues, gaps, needle):
    job_id = create(client, [0] * 100, [0] * 100)
    r = put_records(client, job_id, cues, gaps, expected=422)
    assert needle in r.json()["detail"]


def test_bad_json_form(client):
    job_id = create(client, [0] * 100, [0] * 100)
    r = client.put(f"/jobs/{job_id}/records", data={"cues": "not-json", "gaps": "[]"})
    assert r.status_code == 422 and "JSON" in r.json()["detail"]


def test_missing_records_blocks_preview(client):
    job_id = create(client, [0] * 100, [0] * 100)
    assert client.post(f"/jobs/{job_id}/preview").status_code == 409


def test_empty_gaps_deliver_unchanged(client):
    job_id = create(client, [7] * 100, [3] * 100)
    put_records(client, job_id,
                [{"primary": 0, "backup": 0}, {"primary": 99, "backup": 99}], [])
    p = preview(client, job_id)
    assert p["can_deliver"] and p["fill_count"] == 0
    d = deliver(client, job_id, p["token"])
    r = client.get(f"/repairs/{d['repair_id']}/wav")
    assert parse_wav(r.content) == [7] * 100


# --------------------------------------------------------------------------- #
# 归档去重与重启恢复
# --------------------------------------------------------------------------- #
def test_archive_stores_only_changed_samples(client, tmp_path):
    primary, backup = [0] * 100, [9] * 100
    job_id = create(client, primary, backup)
    put_records(client, job_id,
                [{"primary": 0, "backup": 0}, {"primary": 99, "backup": 99}],
                [{"start": 10, "end": 12}])
    token = preview(client, job_id)["token"]
    d = deliver(client, job_id, token)

    jdir = tmp_path / "jobs" / job_id
    archive = list((jdir / "archive").iterdir())
    assert len(archive) == 1 and archive[0].suffix == ".json"  # 没有复制整份 WAV
    manifest = json.loads(archive[0].read_text(encoding="utf-8"))
    assert manifest["fill_count"] == 2
    assert manifest["segments"] == [{"start": 10, "end": 12, "count": 2, "values": [9, 9]}]
    # 主录原件保持上传时的字节
    assert (jdir / "primary.wav").read_bytes() == wav(primary)


def test_restart_reload_and_repair_download(tmp_path, monkeypatch):
    # 第一次进程：建单并交片
    storage1 = Storage(tmp_path)
    monkeypatch.setattr("app.main.storage", storage1)
    client1 = TestClient(app)
    primary, backup = [0] * 100, [5] * 100
    job_id = create(client1, primary, backup)
    put_records(client1, job_id,
                [{"primary": 0, "backup": 0}, {"primary": 99, "backup": 99}],
                [{"start": 20, "end": 25}])
    token = preview(client1, job_id)["token"]
    d = deliver(client1, job_id, token)
    repair_id = d["repair_id"]

    # 模拟重启：同目录新建 Storage（在途令牌注册表清空，磁盘记录恢复）
    storage2 = Storage(tmp_path)
    assert storage2.get_job(job_id).status == "delivered"
    monkeypatch.setattr("app.main.storage", storage2)
    client2 = TestClient(app)

    r = client2.get(f"/repairs/{repair_id}/wav")
    assert r.status_code == 200
    fixed = parse_wav(r.content)
    assert fixed[20:25] == [5, 5, 5, 5, 5]
    assert fixed[:20] == [0] * 20 and fixed[25:] == [0] * 75

    # 重启后旧令牌不可能再交片（注册表已空，且作业已锁定）
    assert client2.post(f"/jobs/{job_id}/deliver", data={"token": token}).status_code == 409
    # 未知修复号 404
    assert client2.get("/repairs/RPR-0000000000000000/wav").status_code == 404


def test_unknown_job_and_bad_repair_id(client):
    assert client.get("/jobs/deadbeefdead").status_code == 404
    # 不符合修复号格式由路由校验直接 422；格式正确但查无此号才是 404
    assert client.get("/repairs/bad-id").status_code == 422
    assert client.get("/health").json()["status"] == "ok"

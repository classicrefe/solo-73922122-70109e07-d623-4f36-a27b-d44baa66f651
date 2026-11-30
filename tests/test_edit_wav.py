"""剪辑版（/repairs/{id}/edit.wav）端到端自测。

覆盖：音频与普通下载逐样点一致、补片具名区域（cue + LIST/adtl）、
原标记与无关 RIFF 块逐字节保留、新编号避让、原标记重号/文字悬空时报错、
多 data 块报错、重启后可导出且原件与归档不改动。
"""
from __future__ import annotations

import json
import struct

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.storage import Storage
from app.wavio import parse_wav, render_wav


# --------------------------------------------------------------------------- #
# 构造带额外 RIFF 块的 WAV（独立于被测实现）
# --------------------------------------------------------------------------- #
def chunk(cid: bytes, body: bytes) -> bytes:
    out = cid + struct.pack("<I", len(body)) + body
    if len(body) & 1:
        out += b"\x00"
    return out


def build_wav(samples: list[int], before_data=(), after_data=()) -> bytes:
    fmt_body = struct.pack("<HHIIHH", 1, 1, 16000, 32000, 2, 16)
    payload = b"WAVE" + chunk(b"fmt ", fmt_body)
    for cid, body in before_data:
        payload += chunk(cid, body)
    payload += chunk(b"data", struct.pack(f"<{len(samples)}h", *samples))
    for cid, body in after_data:
        payload += chunk(cid, body)
    return b"RIFF" + struct.pack("<I", len(payload)) + payload


def cue_body(entries: list[tuple[int, int]]) -> bytes:
    """entries: [(编号, 采样位置)]，按常规写法 position == sample_offset。"""
    out = struct.pack("<I", len(entries))
    for ident, pos in entries:
        out += struct.pack("<II4sIII", ident, pos, b"data", 0, 0, pos)
    return out


def adtl_body(subs: list[tuple[bytes, bytes]]) -> bytes:
    return b"adtl" + b"".join(chunk(sid, body) for sid, body in subs)


def labl(ident: int, text: str) -> bytes:
    return struct.pack("<I", ident) + text.encode("ascii") + b"\x00"


# --------------------------------------------------------------------------- #
# 解析剪辑版输出（独立于被测实现）
# --------------------------------------------------------------------------- #
def read_chunks(raw: bytes) -> list[tuple[bytes, bytes]]:
    assert raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"
    assert struct.unpack_from("<I", raw, 4)[0] == len(raw) - 8, "RIFF 总长字段不对"
    pos = 12
    out = []
    while pos + 8 <= len(raw):
        cid = raw[pos:pos + 4]
        (size,) = struct.unpack_from("<I", raw, pos + 4)
        out.append((cid, raw[pos + 8:pos + 8 + size]))
        pos += 8 + size + (size & 1)
    assert pos == len(raw)
    return out


def read_cue_entries(body: bytes) -> list[tuple]:
    (n,) = struct.unpack_from("<I", body, 0)
    assert len(body) == 4 + 24 * n
    return [struct.unpack_from("<II4sIII", body, 4 + 24 * i) for i in range(n)]


def read_adtl_subs(body: bytes) -> list[tuple[bytes, bytes]]:
    assert body[:4] == b"adtl"
    pos = 4
    subs = []
    while pos + 8 <= len(body):
        sid = body[pos:pos + 4]
        (size,) = struct.unpack_from("<I", body, pos + 4)
        subs.append((sid, body[pos + 8:pos + 8 + size]))
        pos += 8 + size + (size & 1)
    assert pos == len(body)
    return subs


def first_chunk(raw: bytes, cid: bytes, list_type: bytes | None = None) -> bytes:
    for c, body in read_chunks(raw):
        if c == cid and (list_type is None or body[:4] == list_type):
            return body
    raise AssertionError(f"找不到块 {cid!r}（list_type={list_type!r}）")


# --------------------------------------------------------------------------- #
# 流程辅助
# --------------------------------------------------------------------------- #
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr("app.main.storage", Storage(tmp_path))
    return TestClient(app)


def create(client, primary_raw: bytes, backup: list[int]) -> str:
    resp = client.post(
        "/jobs",
        files={
            "primary_wav": ("primary.wav", primary_raw, "audio/wav"),
            "backup_wav": ("backup.wav", render_wav(backup), "audio/wav"),
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["job_id"]


def deliver_job(client, primary_raw: bytes, backup: list[int], gaps: list[dict]) -> str:
    n = len(backup)
    job_id = create(client, primary_raw, backup)
    resp = client.put(
        f"/jobs/{job_id}/records",
        data={
            "cues": json.dumps([{"primary": 0, "backup": 0},
                                {"primary": n - 1, "backup": n - 1}]),
            "gaps": json.dumps(gaps),
        },
    )
    assert resp.status_code == 200, resp.text
    token = client.post(f"/jobs/{job_id}/preview").json()["token"]
    resp = client.post(f"/jobs/{job_id}/deliver", data={"token": token})
    assert resp.status_code == 200, resp.text
    return resp.json()["repair_id"]


# --------------------------------------------------------------------------- #
# 剪辑版主流程
# --------------------------------------------------------------------------- #
def test_edit_wav_audio_identical_and_regions(client):
    n = 1000
    primary = [i % 200 - 100 for i in range(n)]
    backup = [(v * 7 + 13) for v in range(n)]
    gaps = [{"start": 100, "end": 110}, {"start": 500, "end": 503}]
    repair_id = deliver_job(client, render_wav(primary), backup, gaps)

    # 交片响应与归档元数据都带剪辑版地址
    meta = client.get(f"/repairs/{repair_id}").json()
    assert meta["edit_download_url"] == f"/repairs/{repair_id}/edit.wav"

    normal = client.get(f"/repairs/{repair_id}/wav")
    edit = client.get(f"/repairs/{repair_id}/edit.wav")
    assert edit.status_code == 200, edit.text
    assert edit.headers["content-type"] == "audio/wav"
    assert f'filename="{repair_id}-edit.wav"' in edit.headers["content-disposition"]

    # 声音与普通下载逐样点一致
    assert parse_wav(edit.content) == parse_wav(normal.content)

    # 原件没有标记：剪辑版末尾追加 cue + LIST/adtl，每段补片一个具名区域
    cue_entries = read_cue_entries(first_chunk(edit.content, b"cue "))
    assert len(cue_entries) == 2
    new_ids = [e[0] for e in cue_entries]
    assert len(set(new_ids)) == 2  # 新编号彼此不同
    for entry, seg in zip(cue_entries, gaps):
        ident, position, fcc, chunk_start, block_start, sample_offset = entry
        assert position == seg["start"]        # 起点=采样号
        assert fcc == b"data"
        assert (chunk_start, block_start) == (0, 0)
        assert sample_offset == seg["start"]

    subs = read_adtl_subs(first_chunk(edit.content, b"LIST", b"adtl"))
    labls = [b for sid, b in subs if sid == b"labl"]
    ltxts = [b for sid, b in subs if sid == b"ltxt"]
    assert len(labls) == len(ltxts) == 2
    for seq, (seg, ident) in enumerate(zip(gaps, new_ids), start=1):
        name = f"{repair_id} PATCH {seq} [{seg['start']},{seg['end']})".encode("ascii") + b"\x00"
        assert struct.unpack_from("<I", labls[seq - 1], 0)[0] == ident
        assert labls[seq - 1][4:] == name      # 具名
        ident2, length, purpose = struct.unpack_from("<II4s", ltxts[seq - 1], 0)
        assert ident2 == ident
        assert length == seg["end"] - seg["start"]  # 长度=样点数
        assert purpose == b"rgn "
        assert ltxts[seq - 1][20:] == name


def test_edit_wav_preserves_markers_and_unrelated_chunks(client):
    n = 500
    primary = [0] * n
    backup = [s * 2 - 500 for s in range(n)]
    # 原标记：id=7 在 100（与补片同起点）、id=3 在 250；外加 INFO LIST 与奇数长未知块
    orig_cue = cue_body([(7, 100), (3, 250)])
    orig_adtl = adtl_body([(b"labl", labl(7, "verse")), (b"note", labl(3, "take2"))])
    info_list = b"INFO" + chunk(b"INAM", b"session\x00")
    odd_body = b"\x01\x02\x03"  # 奇数长度，检验对齐填充
    raw = build_wav(
        primary,
        before_data=[(b"cue ", orig_cue), (b"xyz!", odd_body)],
        after_data=[(b"LIST", orig_adtl), (b"LIST", info_list)],
    )
    repair_id = deliver_job(client, raw, backup, [{"start": 100, "end": 110}])

    edit = client.get(f"/repairs/{repair_id}/edit.wav")
    assert edit.status_code == 200, edit.text
    chunks = read_chunks(edit.content)
    # 块序列与原件一致：fmt, cue, xyz!, data, LIST(adtl), LIST(INFO)，无新增块移位
    assert [c for c, _ in chunks] == [b"fmt ", b"cue ", b"xyz!", b"data", b"LIST", b"LIST"]
    # 无关块内容逐字节照留
    assert chunks[2][1] == odd_body
    assert chunks[5][1] == info_list
    # 原标记编号、位置照留（哪怕 7 号与补片同起点 100）
    entries = read_cue_entries(chunks[1][1])
    assert [(e[0], e[1], e[5]) for e in entries[:2]] == [(7, 100, 100), (3, 250, 250)]
    # 原文字逐字节照留
    subs = read_adtl_subs(chunks[4][1])
    assert subs[0] == (b"labl", labl(7, "verse"))
    assert subs[1] == (b"note", labl(3, "take2"))
    # 新区域：编号避开 3、7，起点 100 与原标记同点共存
    new_entry = entries[2]
    assert new_entry[0] not in (3, 7)
    assert (new_entry[1], new_entry[5]) == (100, 100)
    new_subs = [s for s in subs[2:]]
    assert [sid for sid, _ in new_subs] == [b"labl", b"ltxt"]
    assert struct.unpack_from("<I", new_subs[0][1], 0)[0] == new_entry[0]
    assert struct.unpack_from("<II", new_subs[1][1], 0) == (new_entry[0], 10)
    # 音频：缺样处为备录值，其余为主录原值，且与普通下载一致
    expect = [backup[s] if 100 <= s < 110 else 0 for s in range(n)]
    assert parse_wav(edit.content) == expect
    normal = client.get(f"/repairs/{repair_id}/wav")
    assert parse_wav(edit.content) == parse_wav(normal.content)


def test_edit_wav_new_ids_avoid_originals(client):
    n = 200
    backup = [9] * n
    # 原编号占掉 1 和 3，两段补片 -> 新编号应取 2 和 4
    raw = build_wav([0] * n, after_data=[(b"cue ", cue_body([(1, 5), (3, 6)]))])
    repair_id = deliver_job(client, raw, backup,
                            [{"start": 50, "end": 52}, {"start": 90, "end": 93}])
    edit = client.get(f"/repairs/{repair_id}/edit.wav")
    entries = read_cue_entries(first_chunk(edit.content, b"cue "))
    assert [e[0] for e in entries] == [1, 3, 2, 4]


def test_edit_wav_empty_gaps_has_no_marker_chunks(client):
    n = 100
    repair_id = deliver_job(client, render_wav([7] * n), [3] * n, [])
    edit = client.get(f"/repairs/{repair_id}/edit.wav")
    assert edit.status_code == 200, edit.text
    ids = [c for c, _ in read_chunks(edit.content)]
    assert b"cue " not in ids
    assert parse_wav(edit.content) == [7] * n


# --------------------------------------------------------------------------- #
# 原标记问题：剪辑版报明原因，普通下载照常
# --------------------------------------------------------------------------- #
def test_edit_wav_duplicate_cue_ids_rejected(client):
    n = 100
    raw = build_wav([0] * n, after_data=[(b"cue ", cue_body([(5, 10), (5, 20)]))])
    repair_id = deliver_job(client, raw, [1] * n, [{"start": 40, "end": 42}])
    assert client.get(f"/repairs/{repair_id}/wav").status_code == 200  # 普通下载照常
    r = client.get(f"/repairs/{repair_id}/edit.wav")
    assert r.status_code == 422
    assert "重复" in r.json()["detail"] and "5" in r.json()["detail"]


def test_edit_wav_dangling_label_rejected(client):
    n = 100
    adtl = adtl_body([(b"labl", labl(99, "ghost"))])
    raw = build_wav([0] * n,
                    after_data=[(b"cue ", cue_body([(1, 10)])), (b"LIST", adtl)])
    repair_id = deliver_job(client, raw, [1] * n, [{"start": 40, "end": 42}])
    assert client.get(f"/repairs/{repair_id}/wav").status_code == 200
    r = client.get(f"/repairs/{repair_id}/edit.wav")
    assert r.status_code == 422
    assert "不存在的编号" in r.json()["detail"] and "99" in r.json()["detail"]


def test_edit_wav_label_without_any_cue_chunk_rejected(client):
    n = 100
    raw = build_wav([0] * n, after_data=[(b"LIST", adtl_body([(b"labl", labl(2, "x"))]))])
    repair_id = deliver_job(client, raw, [1] * n, [{"start": 40, "end": 42}])
    assert client.get(f"/repairs/{repair_id}/wav").status_code == 200
    r = client.get(f"/repairs/{repair_id}/edit.wav")
    assert r.status_code == 422 and "不存在的编号" in r.json()["detail"]


def test_edit_wav_multiple_data_chunks_rejected(client):
    n = 100
    fmt_body = struct.pack("<HHIIHH", 1, 1, 16000, 32000, 2, 16)
    payload = (b"WAVE" + chunk(b"fmt ", fmt_body)
               + chunk(b"data", struct.pack(f"<{n}h", *([0] * n)))
               + chunk(b"data", struct.pack("<4h", 1, 2, 3, 4)))
    raw = b"RIFF" + struct.pack("<I", len(payload)) + payload
    repair_id = deliver_job(client, raw, [1] * n, [{"start": 40, "end": 42}])
    assert client.get(f"/repairs/{repair_id}/wav").status_code == 200
    r = client.get(f"/repairs/{repair_id}/edit.wav")
    assert r.status_code == 422 and "data 块" in r.json()["detail"]


# --------------------------------------------------------------------------- #
# 重启恢复与原件/归档不可变
# --------------------------------------------------------------------------- #
def test_edit_wav_after_restart_and_files_untouched(tmp_path, monkeypatch):
    n = 500
    primary = [0] * n
    backup = [s - 250 for s in range(n)]
    raw = build_wav(primary, after_data=[(b"cue ", cue_body([(8, 30)]))])

    storage1 = Storage(tmp_path)
    monkeypatch.setattr("app.main.storage", storage1)
    client1 = TestClient(app)
    repair_id = deliver_job(client1, raw, backup, [{"start": 480, "end": 490}])

    jdir = tmp_path / "jobs" / client1.get("/jobs").json()[0]["job_id"]
    primary_before = (jdir / "primary.wav").read_bytes()
    archive_before = (jdir / "archive" / f"{repair_id}.json").read_bytes()

    # 模拟重启：同目录重建 Storage
    monkeypatch.setattr("app.main.storage", Storage(tmp_path))
    client2 = TestClient(app)
    edit = client2.get(f"/repairs/{repair_id}/edit.wav")
    assert edit.status_code == 200, edit.text
    # 区域标记仍在：原 8 号保留，新区域 [480,490)
    entries = read_cue_entries(first_chunk(edit.content, b"cue "))
    assert [(e[0], e[1]) for e in entries] == [(8, 30), (1, 480)]
    subs = read_adtl_subs(first_chunk(edit.content, b"LIST", b"adtl"))
    ltxt = [b for sid, b in subs if sid == b"ltxt"][0]
    assert struct.unpack_from("<II", ltxt, 0) == (1, 10)
    # 音频与普通下载一致
    normal = client2.get(f"/repairs/{repair_id}/wav")
    assert parse_wav(edit.content) == parse_wav(normal.content)
    # 原件与归档保持原样
    assert (jdir / "primary.wav").read_bytes() == primary_before
    assert (jdir / "archive" / f"{repair_id}.json").read_bytes() == archive_before

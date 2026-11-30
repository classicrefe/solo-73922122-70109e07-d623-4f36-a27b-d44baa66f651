"""真实 HTTP 端到端演练（服务由 uvicorn 独立进程启动，不共享内存）。

场景：
  1. 上传主/备录建单（主录自带 cue 标记、LIST/adtl 文字与无关 RIFF 块）
  2. 首版拍点导致备录样点缺失 -> 整单退回，列出补不齐区间，交片被拒
  3. 更正拍点 -> 旧在途令牌失效；重新预览 -> 交片成功拿到修复号
  4. 凭修复号下载 WAV 并逐样点核对
  5. 下载剪辑版：音频与普通下载逐样点一致，补片段带具名区域，
     原标记与无关块逐字节保留
  6. 调 /docs 与 openapi.json 确认文档可用（含剪辑版端点）
"""
import io
import json
import struct
import sys
import wave

import httpx

BASE = "http://127.0.0.1:8000"


def make_wav(samples):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


def chunk(cid, body):
    out = cid + struct.pack("<I", len(body)) + body
    return out + (b"\x00" if len(body) & 1 else b"")


def make_primary_with_markers(samples):
    """主录：自带两个 cue 标记（10@480 与补片同起点、20@100）+ adtl 文字 + 无关块。"""
    fmt_body = struct.pack("<HHIIHH", 1, 1, 16000, 32000, 2, 16)
    cue = struct.pack("<I", 2)
    for ident, pos in [(10, 480), (20, 100)]:
        cue += struct.pack("<II4sIII", ident, pos, b"data", 0, 0, pos)
    adtl = b"adtl" + chunk(b"labl", struct.pack("<I", 10) + b"verse\x00") \
                  + chunk(b"labl", struct.pack("<I", 20) + b"hook\x00")
    payload = b"WAVE" + chunk(b"fmt ", fmt_body) + chunk(b"cue ", cue) \
        + chunk(b"abcd", b"\x07\x08\x09") \
        + chunk(b"data", struct.pack(f"<{len(samples)}h", *samples)) \
        + chunk(b"LIST", adtl)
    return b"RIFF" + struct.pack("<I", len(payload)) + payload


def read_chunks(raw):
    assert raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"
    pos, out = 12, []
    while pos + 8 <= len(raw):
        cid = raw[pos:pos + 4]
        (size,) = struct.unpack_from("<I", raw, pos + 4)
        out.append((cid, raw[pos + 8:pos + 8 + size]))
        pos += 8 + size + (size & 1)
    return out


def read_cues(body):
    (n,) = struct.unpack_from("<I", body, 0)
    return [struct.unpack_from("<II4sIII", body, 4 + 24 * i) for i in range(n)]


def read_adtl(body):
    assert body[:4] == b"adtl"
    pos, subs = 4, []
    while pos + 8 <= len(body):
        sid = body[pos:pos + 4]
        (size,) = struct.unpack_from("<I", body, pos + 4)
        subs.append((sid, body[pos + 8:pos + 8 + size]))
        pos += 8 + size + (size & 1)
    return subs


def main() -> None:
    n = 500
    primary = [0] * n          # 缺样处保留占位 0
    backup = [(s * 3 - 1000) for s in range(n)]
    gap = {"start": 480, "end": 490}

    with httpx.Client(base_url=BASE, timeout=10) as c:
        # 文档页
        assert c.get("/docs").status_code == 200
        spec = c.get("/openapi.json").json()
        assert "/repairs/{repair_id}/edit.wav" in spec["paths"], "文档缺少剪辑版端点"

        # 1. 建单（主录自带标记与无关块）
        r = c.post(
            "/jobs",
            files={
                "primary_wav": ("primary.wav", make_primary_with_markers(primary), "audio/wav"),
                "backup_wav": ("backup.wav", make_wav(backup), "audio/wav"),
            },
        )
        r.raise_for_status()
        job_id = r.json()["job_id"]
        print("1) 建单成功:", job_id, "主/备录长度:", r.json()["primary_total"], r.json()["backup_total"])

        # 2. 首版记录：尾拍只到主录 470，缺样 480..489 落在首尾拍点之外 -> 退回
        bad_cues = [{"primary": 0, "backup": 0}, {"primary": 470, "backup": 470}]
        r = c.put(f"/jobs/{job_id}/records",
                  data={"cues": json.dumps(bad_cues), "gaps": json.dumps([gap])})
        r.raise_for_status()
        assert r.json()["version"] == 1
        p = c.post(f"/jobs/{job_id}/preview").json()
        assert p["can_deliver"] is False
        assert p["unfillable"] == [{"start": 480, "end": 490, "count": 10}], p["unfillable"]
        stale_token = p["token"]
        r = c.post(f"/jobs/{job_id}/deliver", data={"token": stale_token})
        assert r.status_code == 409
        print("2) 整单退回符合预期，补不齐区间:", p["unfillable"], "；强行交片被拒 409")

        # 3. 更正拍点覆盖整个缺样区，旧令牌随之失效
        good_cues = [{"primary": 0, "backup": 0}, {"primary": 499, "backup": 499}]
        r = c.put(f"/jobs/{job_id}/records",
                  data={"cues": json.dumps(good_cues), "gaps": json.dumps([gap])})
        assert r.json()["version"] == 2
        r = c.post(f"/jobs/{job_id}/deliver", data={"token": stale_token})
        assert r.status_code == 409, "更正后旧令牌必须不能交片"
        p = c.post(f"/jobs/{job_id}/preview").json()
        assert p["can_deliver"] and p["fill_count"] == 10
        d = c.post(f"/jobs/{job_id}/deliver", data={"token": p["token"]}).json()
        repair_id = d["repair_id"]
        assert d["edit_download_url"] == f"/repairs/{repair_id}/edit.wav"
        print("3) 更正后重新预览交片成功，修复号:", repair_id)

        # 4. 下载并逐样点核对
        r = c.get(f"/repairs/{repair_id}/wav")
        assert r.status_code == 200 and r.headers["content-type"] == "audio/wav"
        with wave.open(io.BytesIO(r.content), "rb") as wf:
            assert (wf.getframerate(), wf.getnchannels(), wf.getsampwidth()) == (16000, 1, 2)
            fixed = list(struct.unpack(f"<{wf.getnframes()}h", wf.readframes(wf.getnframes())))
        assert len(fixed) == n
        for s in range(n):
            expect = backup[s] if gap["start"] <= s < gap["end"] else primary[s]
            assert fixed[s] == expect, (s, fixed[s], expect)
        print("4) 下载 WAV 逐样点核对通过；未动样点保持主录原值，缺样 10 点取自备录")

        # 5. 剪辑版：音频逐样点一致 + 区域标记 + 原标记/无关块保留
        r = c.get(f"/repairs/{repair_id}/edit.wav")
        assert r.status_code == 200 and r.headers["content-type"] == "audio/wav"
        edit = r.content
        with wave.open(io.BytesIO(edit), "rb") as wf:
            edit_samples = list(struct.unpack(f"<{wf.getnframes()}h", wf.readframes(wf.getnframes())))
        assert edit_samples == fixed, "剪辑版音频必须与普通下载逐样点一致"

        chunks = read_chunks(edit)
        assert [cid for cid, _ in chunks] == [b"fmt ", b"cue ", b"abcd", b"data", b"LIST"], \
            "块顺序应与原件一致"
        assert chunks[2][1] == b"\x07\x08\x09", "无关块内容须逐字节保留"
        cues = read_cues(chunks[1][1])
        assert [(e[0], e[1], e[5]) for e in cues[:2]] == [(10, 480, 480), (20, 100, 100)], \
            "原标记编号与位置须照留"
        new = cues[2]
        assert new[0] not in (10, 20) and (new[1], new[5]) == (480, 480), \
            "新区域起点须为补片起点采样号"
        subs = read_adtl(chunks[4][1])
        assert subs[0][1][4:] == b"verse\x00" and subs[1][1][4:] == b"hook\x00", \
            "原标记文字须照留"
        labl_new = subs[2]
        ltxt_new = subs[3]
        assert labl_new[0] == b"labl" and ltxt_new[0] == b"ltxt"
        assert struct.unpack_from("<I", labl_new[1], 0)[0] == new[0]
        ident, length, purpose = struct.unpack_from("<II4s", ltxt_new[1], 0)
        assert ident == new[0] and length == 10 and purpose == b"rgn ", \
            "新区域长度须为补片样点数"
        name = labl_new[1][4:-1].decode("ascii")
        assert name == f"{repair_id} PATCH 1 [480,490)", name
        print(f"5) 剪辑版核对通过：音频一致；新区域 #{new[0]} '{name}' 长 10 样点；"
              "原标记 10/20 与无关块保留")

        # 交片后锁定
        assert c.put(f"/jobs/{job_id}/records",
                     data={"cues": json.dumps(good_cues), "gaps": json.dumps([gap])}).status_code == 409
        meta = c.get(f"/repairs/{repair_id}").json()
        assert meta["edit_download_url"] == f"/repairs/{repair_id}/edit.wav"
        print("6) 交片后记录已锁定；归档元数据 fill_count =", meta["fill_count"],
              "版本 =", meta["source_version"], "；/docs 含剪辑版端点")

    print("\nHTTP 端到端演练全部通过。")


if __name__ == "__main__":
    sys.exit(main())

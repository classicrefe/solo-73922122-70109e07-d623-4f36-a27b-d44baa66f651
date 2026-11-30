"""真实 HTTP 端到端演练（服务由 uvicorn 独立进程启动，不共享内存）。

场景：
  1. 上传主/备录建单
  2. 首版拍点导致备录样点缺失 -> 整单退回，列出补不齐区间，交片被拒
  3. 更正拍点 -> 旧在途令牌失效；重新预览 -> 交片成功拿到修复号
  4. 凭修复号下载 WAV 并逐样点核对
  5. 调 /docs 与 openapi.json 确认文档可用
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


def main() -> None:
    n = 500
    primary = [0] * n          # 缺样处保留占位 0
    backup = [(s * 3 - 1000) for s in range(n)]
    gap = {"start": 480, "end": 490}

    with httpx.Client(base_url=BASE, timeout=10) as c:
        # 文档页
        assert c.get("/docs").status_code == 200
        assert c.get("/openapi.json").status_code == 200

        # 1. 建单
        r = c.post(
            "/jobs",
            files={
                "primary_wav": ("primary.wav", make_wav(primary), "audio/wav"),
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
        # 未动样点仍是主录的占位 0，缺样处是备录换算值
        assert fixed[gap["start"]:gap["end"]] == backup[gap["start"]:gap["end"]]
        print("4) 下载 WAV 逐样点核对通过；未动样点保持主录原值，缺样 10 点取自备录")

        # 交片后锁定
        assert c.put(f"/jobs/{job_id}/records",
                     data={"cues": json.dumps(good_cues), "gaps": json.dumps([gap])}).status_code == 409
        meta = c.get(f"/repairs/{repair_id}").json()
        print("5) 交片后记录已锁定；归档元数据 fill_count =", meta["fill_count"],
              "版本 =", meta["source_version"])

    print("\nHTTP 端到端演练全部通过。")


if __name__ == "__main__":
    sys.exit(main())

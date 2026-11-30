"""剪辑版 WAV 生成：在主录原件的 RIFF 结构上写入补片区域标记。

剪辑版 = 主录原件的全部 RIFF 块（无关块内容与顺序逐字节照留）
        + data 块内容替换为补后样点（样点数不变，块长不变）
        + 为每段归档补片追加一个 cue 标记和 LIST/adtl 具名区域
          （cue 起点=采样号，ltxt 区域长度=样点数）。

仅支持**单 data 块**的 PCM 主录。原标记（cue 编号、位置、LIST/adtl 文字）
逐字节保留，哪怕与补片同起点；新编号彼此不同且避开原编号。
原标记重号、文字指向不存在的编号、或标记结构损坏时抛 EditVersionError
（剪辑版接口据此报明原因；普通下载不经过本模块，不受影响）。
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

# LIST/adtl 中携带 cue 编号引用的文字子块
_ADTL_REF_SUBCHUNKS = {b"labl", b"note", b"ltxt"}
# ltxt 的 dwPurpose：区域（region）
_PURPOSE_REGION = b"rgn "


class EditVersionError(ValueError):
    """原件的标记结构无法生成剪辑版（普通下载不受影响）。"""


@dataclass(frozen=True)
class Chunk:
    """一个顶层 RIFF 块（id + 内容体，不含 8 字节头与对齐填充）。"""

    chunk_id: bytes
    body: bytes


def _split_riff(raw: bytes) -> tuple[list[Chunk], bytes]:
    """拆开 RIFF/WAVE 顶层块，保持原有顺序；返回 (块列表, 尾部残留字节)。"""
    if len(raw) < 12 or raw[0:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise EditVersionError("主录原件不是 RIFF/WAVE 文件")
    chunks: list[Chunk] = []
    pos = 12
    while pos + 8 <= len(raw):
        chunk_id = raw[pos:pos + 4]
        (size,) = struct.unpack_from("<I", raw, pos + 4)
        body_start = pos + 8
        body_end = body_start + size
        if body_end > len(raw):
            raise EditVersionError(f"{chunk_id!r} 块长度超出文件范围")
        chunks.append(Chunk(chunk_id, raw[body_start:body_end]))
        # RIFF 块按字对齐，奇数块长补一个字节
        pos = body_end + (size & 1)
    return chunks, raw[pos:]


def _parse_cue_body(body: bytes) -> tuple[list[int], list[bytes]]:
    """解析 cue 块，返回 (编号列表, 24 字节原始条目列表)。结构不合法抛 EditVersionError。"""
    if len(body) < 4:
        raise EditVersionError("cue 块过短，缺少标记计数")
    (count,) = struct.unpack_from("<I", body, 0)
    if len(body) != 4 + 24 * count:
        raise EditVersionError(
            f"cue 块长度（{len(body)} 字节）与标记数（{count}）不符，原标记结构损坏"
        )
    ids: list[int] = []
    entries: list[bytes] = []
    for i in range(count):
        entry = body[4 + 24 * i: 4 + 24 * (i + 1)]
        (ident,) = struct.unpack_from("<I", entry, 0)
        ids.append(ident)
        entries.append(entry)
    return ids, entries


def _parse_adtl_body(body: bytes) -> list[tuple[bytes, int]]:
    """解析 LIST/adtl 块，返回 [(子块类型, 引用的 cue 编号)]。结构不合法抛 EditVersionError。"""
    refs: list[tuple[bytes, int]] = []
    pos = 4  # 跳过列表类型 'adtl'
    while pos + 8 <= len(body):
        sub_id = body[pos:pos + 4]
        (size,) = struct.unpack_from("<I", body, pos + 4)
        sub_body_start = pos + 8
        sub_body_end = sub_body_start + size
        if sub_body_end > len(body):
            raise EditVersionError(f"LIST/adtl 的 {sub_id!r} 子块长度越界，原标记结构损坏")
        if sub_id in _ADTL_REF_SUBCHUNKS:
            need = 20 if sub_id == b"ltxt" else 4
            if size < need:
                raise EditVersionError(
                    f"LIST/adtl 的 {sub_id!r} 子块过短（{size} 字节），缺少编号，原标记结构损坏"
                )
            (ref,) = struct.unpack_from("<I", body, sub_body_start)
            refs.append((sub_id, ref))
        pos = sub_body_end + (size & 1)
    if pos != len(body):
        raise EditVersionError("LIST/adtl 块尾部有无法解析的字节，原标记结构损坏")
    return refs


def _serialize_subchunk(sub_id: bytes, body: bytes) -> bytes:
    out = sub_id + struct.pack("<I", len(body)) + body
    if len(body) & 1:
        out += b"\x00"
    return out


def _serialize_chunk(chunk: Chunk) -> bytes:
    return _serialize_subchunk(chunk.chunk_id, chunk.body)


def build_edit_wav(
    original: bytes,
    samples: list[int],
    segments: list[dict],
    repair_id: str,
) -> bytes:
    """在主录原件字节上生成剪辑版。

    参数：
      original  主录原件 WAV 字节（单 data 块 PCM16）
      samples   补后样点（与普通下载逐样点一致；长度必须等于原件样点数）
      segments  归档补丁段 [{"start","end",...}]，每段生成一个具名区域
      repair_id 修复号，编入区域名
    """
    chunks, trailing = _split_riff(original)

    # 仅支持单 data 块；data 块字节数必须与补后样点数一致
    data_idxs = [i for i, c in enumerate(chunks) if c.chunk_id == b"data"]
    if len(data_idxs) != 1:
        raise EditVersionError(
            f"剪辑版仅支持单 data 块的主录，原件实际有 {len(data_idxs)} 个 data 块"
        )
    data_idx = data_idxs[0]
    if len(chunks[data_idx].body) != len(samples) * 2:
        raise EditVersionError(
            f"data 块字节数（{len(chunks[data_idx].body)}）与样点数（{len(samples)}）不一致，"
            "原件 data 块不是完整的 PCM16 采样流"
        )

    # 收集全部 cue 块的原标记（编号 + 24 字节原始条目），按块记录以便原位保留
    cue_ids: list[int] = []
    cue_entries_by_idx: dict[int, list[bytes]] = {}
    first_cue_idx: int | None = None
    for i, c in enumerate(chunks):
        if c.chunk_id == b"cue ":
            ids, entries = _parse_cue_body(c.body)
            if first_cue_idx is None:
                first_cue_idx = i
            cue_ids.extend(ids)
            cue_entries_by_idx[i] = entries

    # 原标记重号 -> 报明原因
    seen: set[int] = set()
    dup_ids: set[int] = set()
    for ident in cue_ids:
        if ident in seen:
            dup_ids.add(ident)
        seen.add(ident)
    if dup_ids:
        raise EditVersionError(
            "原标记编号重复：" + "、".join(str(i) for i in sorted(dup_ids))
        )

    # 收集全部 LIST/adtl 的文字引用，指向不存在的编号 -> 报明原因
    adtl_refs: list[tuple[bytes, int]] = []
    first_adtl_idx: int | None = None
    for i, c in enumerate(chunks):
        if c.chunk_id == b"LIST" and c.body[:4] == b"adtl":
            if first_adtl_idx is None:
                first_adtl_idx = i
            adtl_refs.extend(_parse_adtl_body(c.body))
    id_set = set(cue_ids)
    dangling = sorted({ref for _t, ref in adtl_refs if ref not in id_set})
    if dangling:
        raise EditVersionError(
            "原标记文字指向不存在的编号：" + "、".join(str(i) for i in dangling)
        )

    # 新编号：彼此不同且避开原编号（从 1 起取最小未用值，确定性分配）
    used = set(cue_ids)
    new_ids: list[int] = []
    candidate = 1
    for _ in segments:
        while candidate in used:
            candidate += 1
        new_ids.append(candidate)
        used.add(candidate)

    # 每段补片：一个 cue 标记（起点=采样号）+ labl 名称 + ltxt 区域（长度=样点数）
    new_cue_entries: list[bytes] = []
    new_adtl_bytes = b""
    for seq, (seg, ident) in enumerate(zip(segments, new_ids), start=1):
        start, end = seg["start"], seg["end"]
        name = f"{repair_id} PATCH {seq} [{start},{end})".encode("ascii")
        new_cue_entries.append(
            struct.pack("<II4sIII", ident, start, b"data", 0, 0, start)
        )
        labl_body = struct.pack("<I", ident) + name + b"\x00"
        new_adtl_bytes += _serialize_subchunk(b"labl", labl_body)
        ltxt_body = (
            struct.pack("<II4sHHHH", ident, end - start, _PURPOSE_REGION, 0, 0, 0, 0)
            + name + b"\x00"
        )
        new_adtl_bytes += _serialize_subchunk(b"ltxt", ltxt_body)

    # 重组块序列：data 换补后样点；首个 cue/adtl 原位扩展；缺失则末尾追加
    out_chunks: list[Chunk] = []
    for i, c in enumerate(chunks):
        if i == data_idx:
            out_chunks.append(Chunk(b"data", struct.pack(f"<{len(samples)}h", *samples)))
        elif i == first_cue_idx and new_cue_entries:
            entries = cue_entries_by_idx[i] + new_cue_entries
            body = struct.pack("<I", len(entries)) + b"".join(entries)
            out_chunks.append(Chunk(b"cue ", body))
        elif i == first_adtl_idx and new_adtl_bytes:
            out_chunks.append(Chunk(b"LIST", c.body + new_adtl_bytes))
        else:
            out_chunks.append(c)  # 无关块与原标记未动部分逐字节照留
    if new_cue_entries and first_cue_idx is None:
        body = struct.pack("<I", len(new_cue_entries)) + b"".join(new_cue_entries)
        out_chunks.append(Chunk(b"cue ", body))
    if new_adtl_bytes and first_adtl_idx is None:
        out_chunks.append(Chunk(b"LIST", b"adtl" + new_adtl_bytes))

    riff_body = b"WAVE" + b"".join(_serialize_chunk(c) for c in out_chunks)
    return b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body + trailing

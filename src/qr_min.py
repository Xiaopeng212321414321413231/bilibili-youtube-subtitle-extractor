# -*- coding: utf-8 -*-
"""零依赖二维码：纯标准库生成 QR（byte 模式）并写出 PNG / SVG。

为什么要自己写
    扫码登录要把 B站 下发的登录 URL 变成二维码给用户扫。原来用 `qrcode` + `Pillow`
    两个第三方包，只为了画一张黑白格子图 —— 而 QR 的规范（ISO/IEC 18004）是公开的，
    用 `zlib` 就能手写 PNG。目标：`git clone` 后零安装也能扫码登录。

支持范围（够用就好，超出会明确报错而不是画错图）
    - byte 模式（UTF-8 字节），版本 1~10，纠错 L/M/Q/H
    - 自动选版本、自动选掩码（按规范的四条罚分规则）
    - 输出 PNG（1 位灰度，zlib 压缩）或 SVG

正确性怎么保证
    `selftest_subtitle.py` 里用已安装的 `qrcode` 库做**逐格比对**：同一个内容、
    同一个版本、同一个掩码，两张矩阵必须完全一致；掩码选择则比对罚分最优解。
    没有第三方库的环境跳过该比对，其余逻辑（RS 编码、格式位、PNG）仍可离线自测。

API
    matrix = encode("https://...", ecl="M")        # list[list[bool]]
    to_png(matrix, "qr.png", box=8, border=4)      # 写 PNG
    to_svg(matrix, "qr.svg", box=8, border=4)      # 写 SVG
    render(url, "qr.png")                          # 一步到位（自动选版本/掩码）
"""

from __future__ import annotations

import os
import struct
import zlib
from typing import Optional

ECL_BITS = {"L": 0b01, "M": 0b00, "Q": 0b11, "H": 0b10}

# (纠错码字数/块, 组1块数, 组1数据码字, 组2块数, 组2数据码字)，版本 1~10，顺序 L M Q H
_TABLE: dict[int, dict[str, tuple[int, int, int, int, int]]] = {
    1: {"L": (7, 1, 19, 0, 0), "M": (10, 1, 16, 0, 0), "Q": (13, 1, 13, 0, 0), "H": (17, 1, 9, 0, 0)},
    2: {"L": (10, 1, 34, 0, 0), "M": (16, 1, 28, 0, 0), "Q": (22, 1, 22, 0, 0), "H": (28, 1, 16, 0, 0)},
    3: {"L": (15, 1, 55, 0, 0), "M": (26, 1, 44, 0, 0), "Q": (18, 2, 17, 0, 0), "H": (22, 2, 13, 0, 0)},
    4: {"L": (20, 1, 80, 0, 0), "M": (18, 2, 32, 0, 0), "Q": (26, 2, 24, 0, 0), "H": (16, 4, 9, 0, 0)},
    5: {"L": (26, 1, 108, 0, 0), "M": (24, 2, 43, 0, 0), "Q": (18, 2, 15, 2, 16), "H": (22, 2, 11, 2, 12)},
    6: {"L": (18, 2, 68, 0, 0), "M": (16, 4, 27, 0, 0), "Q": (24, 4, 19, 0, 0), "H": (28, 4, 15, 0, 0)},
    7: {"L": (20, 2, 78, 0, 0), "M": (18, 4, 31, 0, 0), "Q": (18, 2, 14, 4, 15), "H": (26, 4, 13, 1, 14)},
    8: {"L": (24, 2, 97, 0, 0), "M": (22, 2, 38, 2, 39), "Q": (22, 4, 18, 2, 19), "H": (26, 4, 14, 2, 15)},
    9: {"L": (30, 2, 116, 0, 0), "M": (22, 3, 36, 2, 37), "Q": (20, 4, 16, 4, 17), "H": (24, 4, 12, 4, 13)},
    10: {"L": (18, 2, 68, 2, 69), "M": (26, 4, 43, 1, 44), "Q": (24, 6, 19, 2, 20), "H": (28, 6, 15, 2, 16)},
}

# 对齐图案中心坐标，版本 1~10
_ALIGN = {
    1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30],
    6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50],
}

# 每版末尾的填充位（remainder bits）
_REMAINDER = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0, 8: 0, 9: 0, 10: 0}

MAX_VERSION = 10


# --------------------------------------------------------------------------- #
# GF(256) 与 Reed-Solomon
# --------------------------------------------------------------------------- #
_EXP = [0] * 512
_LOG = [0] * 256


def _init_gf() -> None:
    x = 1
    for i in range(255):
        _EXP[i] = x
        _LOG[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        _EXP[i] = _EXP[i - 255]


_init_gf()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= _gf_mul(coef, 1)
            nxt[j + 1] ^= _gf_mul(coef, _EXP[i])
        poly = nxt
    return poly


def _rs_ec(data: list[int], degree: int) -> list[int]:
    """对 data 求 degree 个纠错码字。"""
    gen = _rs_generator(degree)
    rem = [0] * degree
    for b in data:
        factor = b ^ rem[0]
        rem = rem[1:] + [0]
        for i in range(degree):
            rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


# --------------------------------------------------------------------------- #
# 位流与分块
# --------------------------------------------------------------------------- #
def _pick_version(nbytes: int, ecl: str) -> int:
    for v in range(1, MAX_VERSION + 1):
        ecc, g1n, g1d, g2n, g2d = _TABLE[v][ecl]
        data_cw = g1n * g1d + g2n * g2d
        # 模式指示 4 位 + 字符计数（v<10 为 8 位，v>=10 为 16 位）
        cnt_bits = 8 if v < 10 else 16
        if 4 + cnt_bits + nbytes * 8 <= data_cw * 8:
            return v
    raise ValueError(
        f"内容太长（{nbytes} 字节），本模块只支持版本 1~{MAX_VERSION}；"
        "二维码 URL 通常不会超过这个长度，若确实需要请扩展 _TABLE"
    )


def _data_codewords(text: str, version: int, ecl: str) -> list[int]:
    raw = text.encode("utf-8")
    ecc, g1n, g1d, g2n, g2d = _TABLE[version][ecl]
    capacity = (g1n * g1d + g2n * g2d) * 8

    bits: list[int] = []

    def push(value: int, length: int) -> None:
        for i in range(length - 1, -1, -1):
            bits.append((value >> i) & 1)

    push(0b0100, 4)  # byte 模式
    push(len(raw), 8 if version < 10 else 16)
    for b in raw:
        push(b, 8)
    # 结束符最多 4 位
    push(0, min(4, capacity - len(bits)))
    # 补齐到字节
    while len(bits) % 8:
        bits.append(0)
    pad = [0xEC, 0x11]
    i = 0
    while len(bits) < capacity:
        push(pad[i % 2], 8)
        i += 1

    out = [int("".join(str(b) for b in bits[i:i + 8]), 2) for i in range(0, len(bits), 8)]
    return out


def _interleave(data: list[int], version: int, ecl: str) -> list[int]:
    ecc, g1n, g1d, g2n, g2d = _TABLE[version][ecl]
    blocks: list[list[int]] = []
    ecs: list[list[int]] = []
    pos = 0
    for _ in range(g1n):
        blk = data[pos:pos + g1d]
        pos += g1d
        blocks.append(blk)
        ecs.append(_rs_ec(blk, ecc))
    for _ in range(g2n):
        blk = data[pos:pos + g2d]
        pos += g2d
        blocks.append(blk)
        ecs.append(_rs_ec(blk, ecc))

    out: list[int] = []
    max_len = max(len(b) for b in blocks)
    for i in range(max_len):
        for blk in blocks:
            if i < len(blk):
                out.append(blk[i])
    for i in range(ecc):
        for e in ecs:
            out.append(e[i])
    return out


# --------------------------------------------------------------------------- #
# 矩阵
# --------------------------------------------------------------------------- #
class _Matrix:
    def __init__(self, version: int) -> None:
        self.version = version
        self.size = 17 + 4 * version
        self.mod = [[False] * self.size for _ in range(self.size)]
        self.func = [[False] * self.size for _ in range(self.size)]

    def put(self, r: int, c: int, dark: bool, func: bool = True) -> None:
        if 0 <= r < self.size and 0 <= c < self.size:
            self.mod[r][c] = dark
            if func:
                self.func[r][c] = True

    def finder(self, row: int, col: int) -> None:
        """定位图案 7x7 + 一圈白色分隔带。"""
        for r in range(-1, 8):
            for c in range(-1, 8):
                rr, cc = row + r, col + c
                if not (0 <= rr < self.size and 0 <= cc < self.size):
                    continue
                if not (0 <= r <= 6 and 0 <= c <= 6):
                    dark = False  # 分隔带（白）
                else:
                    dark = r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4)
                self.put(rr, cc, dark)

    def alignment(self, centers: list[int]) -> None:
        n = len(centers)
        for i in range(n):
            for j in range(n):
                if (i, j) in ((0, 0), (0, n - 1), (n - 1, 0)):
                    continue  # 与定位图案重叠
                r0, c0 = centers[i], centers[j]
                for dr in range(-2, 3):
                    for dc in range(-2, 3):
                        dark = max(abs(dr), abs(dc)) != 1
                        self.put(r0 + dr, c0 + dc, dark)

    def timing(self) -> None:
        for i in range(8, self.size - 8):
            dark = i % 2 == 0
            self.put(6, i, dark)
            self.put(i, 6, dark)

    def reserve_format(self) -> None:
        for i in range(9):
            if i == 6:
                continue  # 第 6 行/列是定时图案，不能被格式位占掉
            self.put(8, i, False)
            self.put(i, 8, False)
        for i in range(8):
            self.put(8, self.size - 1 - i, False)
            self.put(self.size - 1 - i, 8, False)
        self.put(self.size - 8, 8, True)  # 固定黑点
        if self.version >= 7:
            for i in range(6):
                for j in range(3):
                    self.put(self.size - 11 + j, i, False)
                    self.put(i, self.size - 11 + j, False)


_MASKS = [
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
    lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
]


def _bch_format(ecl: str, mask: int) -> int:
    data = (ECL_BITS[ecl] << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | rem) ^ 0x5412


def _bch_version(version: int) -> int:
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (version << 12) | rem


def _place_format(m: _Matrix, ecl: str, mask: int) -> None:
    """格式信息 15 位的两处摆放（按 ISO 18004 图 25，LSB 为 bit0）。

    第一处围绕左上定位图案（竖 9 位 + 横 9 位），第二处拆在左下竖 7 位与
    右上横 8 位。这两条的位序容易写反，写反了图能扫但会读成错的掩码。
    """
    bits = _bch_format(ecl, mask)

    # 第一处：竖（列 8，行 0~5 / 7 / 8）+ 横（行 8，列 8 / 7 / 5~0）
    for i in range(15):
        dark = bool((bits >> i) & 1)
        if i < 6:
            m.put(i, 8, dark)
        elif i < 8:
            m.put(i + 1, 8, dark)
        else:
            m.put(m.size - 15 + i, 8, dark)

    for i in range(15):
        dark = bool((bits >> i) & 1)
        if i < 8:
            m.put(8, m.size - 1 - i, dark)
        elif i < 9:
            m.put(8, 7, dark)
        else:
            m.put(8, 15 - i - 1, dark)

    m.put(m.size - 8, 8, True)  # 固定黑点


def _place_version(m: _Matrix) -> None:
    if m.version < 7:
        return
    bits = _bch_version(m.version)
    for i in range(18):
        dark = bool((bits >> i) & 1)
        r, c = i // 3, i % 3
        m.put(m.size - 11 + c, r, dark)
        m.put(r, m.size - 11 + c, dark)


def _place_data(m: _Matrix, codewords: list[int], mask: int) -> None:
    bits: list[int] = []
    for cw in codewords:
        for i in range(7, -1, -1):
            bits.append((cw >> i) & 1)
    bits += [0] * _REMAINDER[m.version]

    fn = _MASKS[mask]
    idx = 0
    total = len(bits)
    col = m.size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1  # 跳过纵向定时图案
        rows = range(m.size - 1, -1, -1) if upward else range(m.size)
        for row in rows:
            for c in (col, col - 1):
                if m.func[row][c]:
                    continue
                bit = bits[idx] if idx < total else 0
                idx += 1
                m.mod[row][c] = bool(bit) ^ fn(row, c)
        upward = not upward
        col -= 2


def _penalty(m: _Matrix) -> int:
    size, mod = m.size, m.mod
    score = 0
    # 规则1：连续同色 >=5
    for line in list(mod) + [list(col) for col in zip(*mod)]:
        run, last = 0, None
        for v in line:
            if v == last:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run, last = 1, v
        if run >= 5:
            score += 3 + (run - 5)
    # 规则2：2x2 同色块
    for r in range(size - 1):
        for c in range(size - 1):
            v = mod[r][c]
            if v == mod[r][c + 1] == mod[r + 1][c] == mod[r + 1][c + 1]:
                score += 3
    # 规则3：1:1:3:1:1 且一侧有 4 空白
    pat1 = [True, False, True, True, True, False, True, False, False, False, False]
    pat2 = [False, False, False, False, True, False, True, True, True, False, True]
    for line in list(mod) + [list(col) for col in zip(*mod)]:
        for i in range(len(line) - 10):
            seg = line[i:i + 11]
            if seg == pat1 or seg == pat2:
                score += 40
    # 规则4：暗色比例
    dark = sum(1 for row in mod for v in row if v)
    ratio = dark * 100 // (size * size)
    score += 10 * (abs(ratio - 50) // 5)
    return score


def encode(text: str, ecl: str = "M", version: Optional[int] = None,
           mask: Optional[int] = None) -> list[list[bool]]:
    """把文本编成 QR 矩阵（list[list[bool]]，True=黑）。"""
    ecl = ecl.upper()
    if ecl not in ECL_BITS:
        raise ValueError(f"纠错等级只能是 L/M/Q/H，收到 {ecl!r}")
    nbytes = len(text.encode("utf-8"))
    if version is None:
        version = _pick_version(nbytes, ecl)
    if not 1 <= version <= MAX_VERSION:
        raise ValueError(f"只支持版本 1~{MAX_VERSION}，收到 {version}")

    data = _data_codewords(text, version, ecl)
    stream = _interleave(data, version, ecl)

    best: Optional[tuple[int, list[list[bool]]]] = None
    for k in ([mask] if mask is not None else range(8)):
        m = _Matrix(version)
        m.finder(0, 0)
        m.finder(0, m.size - 7)
        m.finder(m.size - 7, 0)
        m.timing()
        m.alignment(_ALIGN[version])
        m.reserve_format()
        _place_data(m, stream, k)
        _place_format(m, ecl, k)
        _place_version(m)
        if mask is not None:
            return [row[:] for row in m.mod]
        score = _penalty(m)
        if best is None or score < best[0]:
            best = (score, [row[:] for row in m.mod])
    assert best is not None
    return best[1]


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #
def _rows_with_border(matrix: list[list[bool]], border: int) -> list[list[bool]]:
    size = len(matrix)
    blank = [False] * (size + border * 2)
    out = [blank[:] for _ in range(border)]
    for row in matrix:
        out.append([False] * border + row + [False] * border)
    out.extend(blank[:] for _ in range(border))
    return out


def to_png(matrix: list[list[bool]], path: str, box: int = 8, border: int = 4) -> str:
    """写 8 位灰度 PNG（纯 zlib，不用 Pillow）。"""
    rows = _rows_with_border(matrix, border)
    width = len(rows[0])
    raw = bytearray()
    for row in rows:
        scaled = []
        for v in row:
            scaled.extend([0 if v else 255] * box)
        for _ in range(box):  # 纵向复制 box 行
            raw.append(0)  # 过滤类型 None
            raw.extend(scaled)

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + tag + payload
                + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width * box, width * box, 8, 0, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "wb") as f:
        f.write(png)
    return path


def to_svg(matrix: list[list[bool]], path: str, box: int = 8, border: int = 4) -> str:
    rows = _rows_with_border(matrix, border)
    n = len(rows)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{n * box}" height="{n * box}" '
        f'viewBox="0 0 {n} {n}" shape-rendering="crispEdges">',
        f'<rect width="{n}" height="{n}" fill="#fff"/>',
        '<path fill="#000" d="',
    ]
    for r, row in enumerate(rows):
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                parts.append(f"M{start} {r}h{c - start}v1h{-(c - start)}z")
            else:
                c += 1
    parts.append('"/></svg>')
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("".join(parts))
    return path


def render(url: str, png_path: str, ecl: str = "M", box: int = 8, border: int = 4) -> str:
    """一步到位：文本 → PNG。"""
    return to_png(encode(url, ecl=ecl), png_path, box=box, border=border)


if __name__ == "__main__":  # 手搓自测：python -m src.qr_min <url> [out.png]
    import sys

    text = sys.argv[1] if len(sys.argv) > 1 else "https://www.bilibili.com/"
    out = sys.argv[2] if len(sys.argv) > 2 else "qr.png"
    m = encode(text)
    render(text, out)
    print(f"version={(len(m) - 17) // 4} size={len(m)} -> {out}")

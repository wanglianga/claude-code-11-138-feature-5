"""GF(2^8) 有限域运算（模约多项式 0x11D），分卷外壳的 P/Q 校验与线性恢复都建立在其上。

约定（与题目一致）：
- 加法是逐位异或；
- 乘法是二进制多项式乘后模 x^8+x^4+x^3+x^2+1（0x11D，本原多项式，2 是生成元）；
- 块级乘常数用 256 字节翻译表（bytes.translate 在 C 层完成），块间异或用大整数异或，
  避免逐字节 Python 循环成为大数据包上的瓶颈。
"""
from __future__ import annotations

POLY = 0x11D

_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= POLY
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def mul(a: int, b: int) -> int:
    """GF(2^8) 乘法：二进制多项式乘后模 0x11D。"""
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def div(a: int, b: int) -> int:
    if b == 0:
        raise ZeroDivisionError("GF(2^8) 除数为 0")
    if a == 0:
        return 0
    return _EXP[(_LOG[a] - _LOG[b]) % 255]


def inv(a: int) -> int:
    if a == 0:
        raise ZeroDivisionError("GF(2^8) 0 无逆元")
    return _EXP[255 - _LOG[a]]


# 每个常数一张 256 字节翻译表：bytes.translate 在 C 层完成“整块乘常数”
_MUL_TABLES = [bytes(mul(c, b) for b in range(256)) for c in range(256)]


def mul_block(block: bytes, coeff: int) -> bytes:
    """整块乘以 GF 常数。coeff 为 1 时直接复制，为 0 时得到等长零块。"""
    if coeff == 1:
        return bytes(block)
    return block.translate(_MUL_TABLES[coeff])


def xor_blocks(*blocks: bytes) -> bytes:
    """若干等长块逐字节异或（即 GF 加法）。"""
    if not blocks:
        raise ValueError("至少需要一个块")
    n = len(blocks[0])
    acc = int.from_bytes(blocks[0], "big")
    for b in blocks[1:]:
        if len(b) != n:
            raise ValueError("块长度不一致")
        acc ^= int.from_bytes(b, "big")
    return acc.to_bytes(n, "big")


def combine(terms: list[tuple[int, bytes]]) -> bytes:
    """线性组合 Σ coeff_i · block_i —— 分卷线性恢复的核心运算。"""
    if not terms:
        raise ValueError("至少需要一项")
    n = len(terms[0][1])
    acc = 0
    for coeff, block in terms:
        if len(block) != n:
            raise ValueError("块长度不一致")
        if coeff == 0:
            continue
        acc ^= int.from_bytes(mul_block(block, coeff), "big")
    return acc.to_bytes(n, "big")


def solve3(rows: list[tuple[int, int, int]], target: int) -> tuple[int, int, int] | None:
    """求系数 c=(c0,c1,c2)，使 Σ cj·rows[j] == e_target（GF(2^8) 上的 3x3 线性方程）。

    rows[j] 是第 j 个可用块相对于 (D0,D1,D2) 的系数向量；target 是待恢复数据块
    在 (D0,D1,D2) 中的下标（0/1/2）。返回 None 表示矩阵奇异（对本外壳的
    (1,0,0)/(0,1,0)/(0,0,1)/(1,1,1)/(1,2,4) 任取三行均非奇异，正常不会发生）。
    """
    # 对未知数 c 而言，方程为 M·c = e_target，其中 M[k][j] = rows[j][k]
    m = [[rows[j][k] for j in range(3)] + [1 if k == target else 0] for k in range(3)]
    for col in range(3):
        piv = next((r for r in range(col, 3) if m[r][col] != 0), None)
        if piv is None:
            return None
        m[col], m[piv] = m[piv], m[col]
        inv_p = inv(m[col][col])
        m[col] = [mul(v, inv_p) for v in m[col]]
        for r in range(3):
            if r != col and m[r][col] != 0:
                factor = m[r][col]
                m[r] = [a ^ mul(factor, b) for a, b in zip(m[r], m[col])]
    return (m[0][3], m[1][3], m[2][3])

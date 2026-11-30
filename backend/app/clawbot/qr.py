"""极简二维码生成器（字节模式，纠错等级 L/M，版本 1–40），不依赖第三方库，也不调用任何在线二维码服务。

算法参照 ISO/IEC 18004（与 Nayuki QR Code generator 的实现一致）。用于在本机生成微信 ClawBot 绑定二维码，
避免把绑定链接发给第三方网站。

用法：
    from app.clawbot.qr import encode, to_png
    m = encode("https://example.com")      # list[list[bool]]，True 为黑色模块
    to_png(m, "qr.png")                    # 需要 Pillow
"""

from __future__ import annotations

ECC_FORMAT_BITS = {"L": 1, "M": 0}
ECC_CODEWORDS_PER_BLOCK = {
    "L": [-1, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18, 20, 24, 26, 30, 22, 24, 28, 30, 28, 28, 28, 28, 30, 30, 26, 28,
          30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30],
    "M": [-1, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26, 26, 28, 28, 28, 28, 28,
          28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28],
}
NUM_ERROR_CORRECTION_BLOCKS = {
    "L": [-1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4, 4, 4, 4, 4, 6, 6, 6, 6, 7, 8, 8, 9, 9, 10, 12, 12, 12, 13, 14, 15, 16, 17,
          18, 19, 19, 20, 21, 22, 24, 25],
    "M": [-1, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16, 17, 17, 18, 20, 21, 23, 25, 26, 28, 29,
          31, 33, 35, 37, 38, 40, 43, 45, 47, 49],
}


def _bit(x: int, i: int) -> bool:
    return ((x >> i) & 1) != 0


def _raw_data_modules(ver: int) -> int:
    result = (16 * ver + 128) * ver + 64
    if ver >= 2:
        numalign = ver // 7 + 2
        result -= (25 * numalign - 10) * numalign - 55
        if ver >= 7:
            result -= 36
    return result


def _data_codewords(ver: int, ecl: str) -> int:
    return _raw_data_modules(ver) // 8 - ECC_CODEWORDS_PER_BLOCK[ecl][ver] * NUM_ERROR_CORRECTION_BLOCKS[ecl][ver]


def _gf_mul(x: int, y: int) -> int:
    z = 0
    for i in reversed(range(8)):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z & 0xFF


def rs_divisor(degree: int) -> list[int]:
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(len(result)):
            result[j] = _gf_mul(result[j], root)
            if j + 1 < len(result):
                result[j] ^= result[j + 1]
        root = _gf_mul(root, 0x02)
    return result


def rs_remainder(data: list[int], divisor: list[int]) -> list[int]:
    result = [0] * len(divisor)
    for b in data:
        factor = b ^ result.pop(0)
        result.append(0)
        for i, coef in enumerate(divisor):
            result[i] ^= _gf_mul(coef, factor)
    return result


def _codewords(data: bytes, ecl: str) -> tuple[int, list[int]]:
    for ver in range(1, 41):
        cc_bits = 8 if ver <= 9 else 16
        need = 4 + cc_bits + 8 * len(data)
        if need <= _data_codewords(ver, ecl) * 8:
            break
    else:
        raise ValueError("内容太长，无法生成二维码")
    bits: list[int] = []

    def put(val: int, n: int) -> None:
        bits.extend((val >> i) & 1 for i in reversed(range(n)))

    put(0b0100, 4)
    put(len(data), cc_bits)
    for b in data:
        put(b, 8)
    cap = _data_codewords(ver, ecl) * 8
    put(0, min(4, cap - len(bits)))
    put(0, (-len(bits)) % 8)
    pad = 0xEC
    while len(bits) < cap:
        put(pad, 8)
        pad ^= 0xEC ^ 0x11
    cw = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]

    numblocks = NUM_ERROR_CORRECTION_BLOCKS[ecl][ver]
    blockecclen = ECC_CODEWORDS_PER_BLOCK[ecl][ver]
    rawcodewords = _raw_data_modules(ver) // 8
    numshort = numblocks - rawcodewords % numblocks
    shortlen = rawcodewords // numblocks
    div = rs_divisor(blockecclen)
    blocks, k = [], 0
    for i in range(numblocks):
        dat = cw[k:k + shortlen - blockecclen + (0 if i < numshort else 1)]
        k += len(dat)
        ecc = rs_remainder(dat, div)
        if i < numshort:
            dat.append(0)
        blocks.append(dat + ecc)
    out = []
    for i in range(len(blocks[0])):
        for j, blk in enumerate(blocks):
            if i != shortlen - blockecclen or j >= numshort:
                out.append(blk[i])
    return ver, out


class _Grid:
    def __init__(self, ver: int) -> None:
        self.ver = ver
        self.size = ver * 4 + 17
        self.m = [[False] * self.size for _ in range(self.size)]
        self.f = [[False] * self.size for _ in range(self.size)]

    def setf(self, x: int, y: int, dark: bool) -> None:
        self.m[y][x] = dark
        self.f[y][x] = True

    def align_positions(self) -> list[int]:
        if self.ver == 1:
            return []
        numalign = self.ver // 7 + 2
        step = (self.ver * 8 + numalign * 3 + 5) // (numalign * 4 - 4) * 2
        result = [self.size - 7 - i * step for i in range(numalign - 1)] + [6]
        return list(reversed(result))

    def draw_function(self) -> None:
        s = self.size
        for i in range(s):
            self.setf(6, i, i % 2 == 0)
            self.setf(i, 6, i % 2 == 0)
        for cx, cy in ((3, 3), (s - 4, 3), (3, s - 4)):
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    x, y = cx + dx, cy + dy
                    if 0 <= x < s and 0 <= y < s:
                        self.setf(x, y, max(abs(dx), abs(dy)) not in (2, 4))
        pos = self.align_positions()
        n = len(pos)
        for i in range(n):
            for j in range(n):
                if (i == 0 and j == 0) or (i == 0 and j == n - 1) or (i == n - 1 and j == 0):
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        self.setf(pos[i] + dx, pos[j] + dy, max(abs(dx), abs(dy)) != 1)
        self.draw_format("M", 0)
        if self.ver >= 7:
            rem = self.ver
            for _ in range(12):
                rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
            bits = self.ver << 12 | rem
            for i in range(18):
                bit = _bit(bits, i)
                a, b = s - 11 + i % 3, i // 3
                self.setf(a, b, bit)
                self.setf(b, a, bit)

    def draw_format(self, ecl: str, mask: int) -> None:
        data = ECC_FORMAT_BITS[ecl] << 3 | mask
        rem = data
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = (data << 10 | rem) ^ 0x5412
        s = self.size
        for i in range(6):
            self.setf(8, i, _bit(bits, i))
        self.setf(8, 7, _bit(bits, 6))
        self.setf(8, 8, _bit(bits, 7))
        self.setf(7, 8, _bit(bits, 8))
        for i in range(9, 15):
            self.setf(14 - i, 8, _bit(bits, i))
        for i in range(8):
            self.setf(s - 1 - i, 8, _bit(bits, i))
        for i in range(8, 15):
            self.setf(8, s - 15 + i, _bit(bits, i))
        self.setf(8, s - 8, True)

    def draw_codewords(self, data: list[int]) -> None:
        s = self.size
        i = 0
        right = s - 1
        while right >= 1:
            if right == 6:
                right = 5
            for vert in range(s):
                for j in range(2):
                    x = right - j
                    upward = ((right + 1) & 2) == 0
                    y = (s - 1 - vert) if upward else vert
                    if not self.f[y][x] and i < len(data) * 8:
                        self.m[y][x] = _bit(data[i >> 3], 7 - (i & 7))
                        i += 1
            right -= 2

    def apply_mask(self, mask: int) -> None:
        fns = [
            lambda x, y: (x + y) % 2, lambda x, y: y % 2, lambda x, y: x % 3, lambda x, y: (x + y) % 3,
            lambda x, y: (x // 3 + y // 2) % 2, lambda x, y: x * y % 2 + x * y % 3,
            lambda x, y: (x * y % 2 + x * y % 3) % 2, lambda x, y: ((x + y) % 2 + x * y % 3) % 2,
        ]
        fn = fns[mask]
        for y in range(self.size):
            for x in range(self.size):
                if not self.f[y][x] and fn(x, y) == 0:
                    self.m[y][x] = not self.m[y][x]

    def penalty(self) -> int:
        s, m, score = self.size, self.m, 0
        for lines in (m, [list(col) for col in zip(*m, strict=True)]):
            for row in lines:
                run, prev = 0, None
                for v in row:
                    if v == prev:
                        run += 1
                    else:
                        if run >= 5:
                            score += run - 2
                        run, prev = 1, v
                if run >= 5:
                    score += run - 2
                txt = "".join("1" if v else "0" for v in row)
                score += 40 * (txt.count("10111010000") + txt.count("00001011101"))
        for y in range(s - 1):
            for x in range(s - 1):
                c = m[y][x]
                if c == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                    score += 3
        dark = sum(v for row in m for v in row)
        total = s * s
        k = (abs(dark * 20 - total * 10) + total - 1) // total - 1
        return score + max(k, 0) * 10


def encode(text: str, ecl: str = "M") -> list[list[bool]]:
    ver, cw = _codewords(text.encode("utf-8"), ecl)
    best = None
    for mask in range(8):
        g = _Grid(ver)
        g.draw_function()
        g.draw_codewords(cw)
        g.apply_mask(mask)
        g.draw_format(ecl, mask)
        p = g.penalty()
        if best is None or p < best[0]:
            best = (p, g)
    assert best is not None
    return best[1].m


def to_svg(matrix: list[list[bool]], border: int = 4, scale: int = 8) -> str:
    n = len(matrix) + border * 2
    rects = "".join(f'<rect x="{x + border}" y="{y + border}" width="1" height="1"/>'
                    for y, row in enumerate(matrix) for x, v in enumerate(row) if v)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" width="{n * scale}" height="{n * scale}" '
            f'shape-rendering="crispEdges"><rect width="{n}" height="{n}" fill="#fff"/><g fill="#000">{rects}</g></svg>')


def to_terminal(matrix: list[list[bool]], border: int = 2) -> str:
    """用半格字符在终端里画二维码（每个字符 = 1 列 × 2 行），深色背景终端也能扫。"""
    n = len(matrix)

    def dark(x: int, y: int) -> bool:
        return 0 <= x < n and 0 <= y < n and matrix[y][x]

    lines = []
    for y in range(-border, n + border, 2):
        row = []
        for x in range(-border, n + border):
            top, bottom = dark(x, y), dark(x, y + 1)
            # 反色输出：亮 = 字符，暗 = 空格，保证在黑底终端里是“白底黑码”
            row.append({(False, False): "█", (True, False): "▄", (False, True): "▀", (True, True): " "}[(top, bottom)])
        lines.append("".join(row))
    return "\n".join(lines)


def to_png(matrix: list[list[bool]], path: str, scale: int = 10, border: int = 4) -> None:
    from PIL import Image

    n = len(matrix)
    size = (n + border * 2) * scale
    img = Image.new("1", (size, size), 1)
    px = img.load()
    for y, row in enumerate(matrix):
        for x, v in enumerate(row):
            if v:
                for dy in range(scale):
                    for dx in range(scale):
                        px[(x + border) * scale + dx, (y + border) * scale + dy] = 0
    img.save(path)

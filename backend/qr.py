SIZE = 41
DATA = 136
BLOCKS = 2
EC = 18
CAPACITY = DATA - 2


def _multiply(a: int, b: int) -> int:
    out = 0
    while b:
        if b & 1:
            out ^= a
        a = a << 1 ^ (0x11D if a & 0x80 else 0)
        b >>= 1
    return out


def _error_correction(data: bytes) -> list[int]:
    generator, root = [1], 1
    for _ in range(EC):
        generator = [a ^ _multiply(b, root) for a, b in zip(generator + [0], [0] + generator)]
        root = _multiply(root, 2)
    rest = [0] * EC
    for byte in data:
        factor = byte ^ rest[0]
        rest = [a ^ _multiply(g, factor) for a, g in zip(rest[1:] + [0], generator[1:])]
    return rest


def _codewords(data: bytes) -> list[int]:
    bits = f"0100{len(data):08b}" + "".join(f"{b:08b}" for b in data)
    bits += "0" * min(4, DATA * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    words = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    words += [0xEC if i % 2 == 0 else 0x11 for i in range(DATA - len(words))]
    each = DATA // BLOCKS
    blocks = [words[i:i + each] for i in range(0, DATA, each)]
    checks = [_error_correction(b) for b in blocks]
    return [b[i] for i in range(each) for b in blocks] + [c[i] for i in range(EC) for c in checks]


def rows(text: str) -> list[str]:
    data = text.encode()
    if len(data) > CAPACITY:
        raise ValueError("Too long for this QR code")
    grid = [[None] * SIZE for _ in range(SIZE)]

    def square(cx, cy, reach, light):
        for y in range(cy - reach, cy + reach + 1):
            for x in range(cx - reach, cx + reach + 1):
                if 0 <= x < SIZE and 0 <= y < SIZE:
                    grid[y][x] = max(abs(x - cx), abs(y - cy)) not in light

    for i in range(SIZE):
        grid[6][i] = grid[i][6] = i % 2 == 0
    for cx, cy in ((3, 3), (SIZE - 4, 3), (3, SIZE - 4)):
        square(cx, cy, 4, (2, 4))
    square(SIZE - 7, SIZE - 7, 2, (1,))

    level_and_mask = 0b01000
    rest = level_and_mask
    for _ in range(10):
        rest = rest << 1 ^ (rest >> 9) * 0x537
    info = (level_and_mask << 10 | rest) ^ 0x5412
    first = [(8, y) for y in (0, 1, 2, 3, 4, 5, 7, 8)] + [(x, 8) for x in (7, 5, 4, 3, 2, 1, 0)]
    second = [(SIZE - 1 - i, 8) for i in range(8)] + [(8, SIZE - 7 + i) for i in range(7)]
    for spots in (first, second):
        for i, (x, y) in enumerate(spots):
            grid[y][x] = bool(info >> i & 1)
    grid[SIZE - 8][8] = True

    stream = iter("".join(f"{w:08b}" for w in _codewords(data)))
    upward = True
    for right in (*range(SIZE - 1, 6, -2), 5, 3, 1):
        for y in range(SIZE - 1, -1, -1) if upward else range(SIZE):
            for x in (right, right - 1):
                if grid[y][x] is None:
                    grid[y][x] = (next(stream, "0") == "1") ^ ((x + y) % 2 == 0)
        upward = not upward
    return ["".join("1" if cell else "0" for cell in row) for row in grid]

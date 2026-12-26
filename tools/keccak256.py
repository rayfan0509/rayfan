# Pure-Python Keccak-256 (FIPS-202 padding 0x01, NOT SHA3 0x06).
# Zero-dependency implementation,
# so selectors are computed, never hand-typed.
# Validated against known selectors (see __main__ self-test).
# No wallet, no network, no side effects: pure function only.

RC = [0x0000000000000001, 0x0000000000008082, 0x800000000000808a, 0x8000000080008000,
      0x000000000000808b, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
      0x000000000000008a, 0x0000000000000088, 0x0000000080008009, 0x000000008000000a,
      0x000000008000808b, 0x800000000000008b, 0x8000000000008089, 0x8000000000008003,
      0x8000000000008002, 0x8000000000000080, 0x000000000000800a, 0x800000008000000a,
      0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008]
R = [[0, 36, 3, 41, 18], [1, 44, 10, 45, 2], [62, 6, 43, 15, 61], [28, 55, 25, 21, 56], [27, 20, 39, 8, 14]]
MASK = (1 << 64) - 1


def _rol(x, n):
    return ((x << n) | (x >> (64 - n))) & MASK if n else x


def keccak256(data: bytes) -> bytes:
    st = [0] * 25
    rate = 136
    msg = bytearray(data)
    msg.append(0x01)
    msg.extend(bytes(-len(msg) % rate))
    msg[-1] |= 0x80  # Both padding bits share the last byte if only one remains.
    for off in range(0, len(msg), rate):
        blk = msg[off:off + rate]
        for i in range(len(blk) // 8):
            st[i] ^= int.from_bytes(blk[i * 8:i * 8 + 8], 'little')
        for rnd in range(24):
            C = [st[x] ^ st[x + 5] ^ st[x + 10] ^ st[x + 15] ^ st[x + 20] for x in range(5)]
            D = [C[(x + 4) % 5] ^ _rol(C[(x + 1) % 5], 1) for x in range(5)]
            for x in range(5):
                for y in range(5):
                    st[x + 5 * y] ^= D[x]
            B = [0] * 25
            for x in range(5):
                for y in range(5):
                    B[y + 5 * ((2 * x + 3 * y) % 5)] = _rol(st[x + 5 * y], R[x][y])
            # Chi step: both terms use the SAME y (an earlier version mixed y here
            # and failed validation against mint(uint256)=a0712d68).
            for x in range(5):
                for y in range(5):
                    st[x + 5 * y] = B[x + 5 * y] ^ ((~B[(x + 1) % 5 + 5 * y]) & B[(x + 2) % 5 + 5 * y])
            st[0] ^= RC[rnd]
    return b''.join(s.to_bytes(8, 'little') for s in st)[:32]


def selector(sig: str) -> str:
    """First 4 bytes of keccak256(signature), hex without 0x prefix."""
    return keccak256(sig.encode()).hex()[:8]


if __name__ == '__main__':
    assert selector('mint(uint256)') == 'a0712d68'
    assert selector('approve(address,uint256)') == '095ea7b3'
    assert selector('buyGenesis(uint256,uint256)') == '9f7c6a7c'
    assert selector('transfer(address,uint256)') == 'a9059cbb'
    assert selector('claim(uint256)') == '379607f5'
    assert keccak256(b'').hex() == 'c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470'
    print('keccak256.py self-test: ALL OK')

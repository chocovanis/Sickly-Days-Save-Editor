"""
Binary KSD codec for Kirikiri Z / PackinOne.dll saves.

Full pipeline:
  TJS/4s0 header → ChaCha8+xorshift32 cipher → LZ4 block stream
  → CheckerByteArchive TJS2100 binary serialization

Supports both standalone .ksd files and JPEG saves with APP11 markers.
JPEG payloads require byte-unstuffing (0xFF 0x00 -> 0xFF) since the data
sits inside the JPEG scan region where 0xFF bytes are escaped.

Read:  file → decrypt → LZ4 decompress → parse TJS2100 → Python dict
Write: Python dict → serialize TJS2100 → LZ4 compress → encrypt → file
"""

import struct
import hashlib
import os

try:
    import lz4.block
except ImportError:
    lz4 = None


# ─── XXHash32 ───────────────────────────────────────────────────────────────

def xxh32(data: bytes, seed: int = 0) -> int:
    P1, P2, P3, P4, P5 = 0x9E3779B1, 0x85EBCA77, 0xC2B2AE3D, 0x27D4EB2F, 0x165667B1
    M = 0xFFFFFFFF
    length = len(data)
    idx = 0

    if length >= 16:
        v1 = (seed + P1 + P2) & M
        v2 = (seed + P2) & M
        v3 = seed & M
        v4 = (seed - P1) & M
        while idx <= length - 16:
            for j, v in enumerate([v1, v2, v3, v4]):
                w = struct.unpack_from('<I', data, idx + j * 4)[0]
                v = (v + w * P2) & M
                v = ((v << 13) | (v >> 19)) & M
                v = (v * P1) & M
                if j == 0: v1 = v
                elif j == 1: v2 = v
                elif j == 2: v3 = v
                else: v4 = v
            idx += 16
        h = (((v1 << 1) | (v1 >> 31)) + ((v2 << 7) | (v2 >> 25)) +
             ((v3 << 12) | (v3 >> 20)) + ((v4 << 18) | (v4 >> 14))) & M
    else:
        h = (seed + P5) & M

    h = (h + length) & M
    while idx <= length - 4:
        h = (h + struct.unpack_from('<I', data, idx)[0] * P3) & M
        h = (((h << 17) | (h >> 15)) * P4) & M
        idx += 4
    while idx < length:
        h = (h + data[idx] * P5) & M
        h = (((h << 11) | (h >> 21)) * P1) & M
        idx += 1
    h = ((h ^ (h >> 15)) * P2) & M
    h = ((h ^ (h >> 13)) * P3) & M
    return (h ^ (h >> 16)) & M


# ─── ChaCha8 + Xorshift32 ──────────────────────────────────────────────────

def _rotl32(v, n):
    return ((v << n) | (v >> (32 - n))) & 0xFFFFFFFF

def _chacha_qr(s, a, b, c, d):
    s[a] = (s[a] + s[b]) & 0xFFFFFFFF; s[d] ^= s[a]; s[d] = _rotl32(s[d], 16)
    s[c] = (s[c] + s[d]) & 0xFFFFFFFF; s[b] ^= s[c]; s[b] = _rotl32(s[b], 12)
    s[a] = (s[a] + s[b]) & 0xFFFFFFFF; s[d] ^= s[a]; s[d] = _rotl32(s[d], 8)
    s[c] = (s[c] + s[d]) & 0xFFFFFFFF; s[b] ^= s[c]; s[b] = _rotl32(s[b], 7)

def chacha_block(key_32, counter, nonce_12, rounds=8):
    state = [0x61707865, 0x3320646e, 0x79622d32, 0x6b206574,
             *struct.unpack('<8I', key_32), counter & 0xFFFFFFFF,
             *struct.unpack('<3I', nonce_12)]
    w = list(state)
    for _ in range(rounds // 2):
        _chacha_qr(w, 0,4,8,12); _chacha_qr(w, 1,5,9,13)
        _chacha_qr(w, 2,6,10,14); _chacha_qr(w, 3,7,11,15)
        _chacha_qr(w, 0,5,10,15); _chacha_qr(w, 1,6,11,12)
        _chacha_qr(w, 2,7,8,13); _chacha_qr(w, 3,4,9,14)
    return struct.pack('<16I', *[(w[i] + state[i]) & 0xFFFFFFFF for i in range(16)])

def xorshift32(v):
    v ^= (v << 13) & 0xFFFFFFFF
    v ^= (v >> 17)
    v ^= (v << 5) & 0xFFFFFFFF
    return v & 0xFFFFFFFF

def expand_keystream_block(chacha_output, block_count, fallback):
    if block_count <= 1:
        return chacha_output
    all_words = list(struct.unpack('<16I', chacha_output))
    src = 0
    for _ in range(block_count * 4 - 4):
        for j in range(4):
            v = xorshift32(all_words[src + j])
            if v == 0: v = fallback
            all_words.append(v)
        src += 4
    return struct.pack(f'<{len(all_words)}I', *all_words)

def generate_keystream(key, nonce, length, rounds=8, block_count=16, fallback=0):
    buf_size = block_count * 64
    result = bytearray()
    counter = 0
    while len(result) < length:
        expanded = expand_keystream_block(
            chacha_block(key, counter, nonce, rounds), block_count, fallback)
        result.extend(expanded[:buf_size])
        counter += 1
    return bytes(result[:length])


# ─── Header ─────────────────────────────────────────────────────────────────

class BinaryKSDHeader:
    MAGIC = b'TJS/4s0\x00'

    def __init__(self, data: bytes):
        if len(data) < 16 or data[:8] != self.MAGIC:
            raise ValueError(f"Bad header magic")
        self.seed = struct.unpack_from('<I', data, 8)[0]
        self.version = struct.unpack_from('<H', data, 0xC)[0]
        self.title_len = struct.unpack_from('<H', data, 0xE)[0]
        self.title_bytes = data[0x10:0x10 + self.title_len]
        self.title = self.title_bytes.decode('utf-16-le').rstrip('\x00')
        self.header_size = 0x10 + self.title_len

    def to_bytes(self):
        out = bytearray(self.MAGIC)
        out += struct.pack('<I', self.seed)
        out += struct.pack('<H', self.version)
        out += struct.pack('<H', self.title_len)
        out += self.title_bytes
        return bytes(out)

    def __repr__(self):
        return (f"BinaryKSDHeader(seed=0x{self.seed:08x}, version={self.version}, "
                f"title={self.title!r})")


# ─── Cipher ─────────────────────────────────────────────────────────────────

def derive_cipher_params(header):
    seed_bytes = struct.pack('<I', header.seed)
    blake_key = hashlib.blake2s(header.title_bytes, digest_size=32, key=seed_bytes).digest()
    nonce_word = xxh32(header.title_bytes, seed=header.seed)
    nonce = struct.pack('<III', 0, nonce_word, header.seed)
    fallback = header.seed ^ nonce_word
    if fallback == 0:
        fallback = header.seed if header.seed != 0 else 1
    return blake_key, nonce, fallback

def _xor_bytes(data, keystream):
    return bytes(a ^ b for a, b in zip(data, keystream))

def decrypt_payload(payload, header):
    key, nonce, fallback = derive_cipher_params(header)
    ks = generate_keystream(key, nonce, len(payload), rounds=8, block_count=16, fallback=fallback)
    return _xor_bytes(payload, ks)

def encrypt_payload(plaintext, header):
    return decrypt_payload(plaintext, header)  # XOR cipher is symmetric


# ─── LZ4 Custom Framing ────────────────────────────────────────────────────

BLOCK_SIZE = 4096

def lz4_decompress_stream(data):
    """Decompress: [2B LE size][block]... terminated by size=0."""
    if lz4 is None:
        raise ImportError("lz4 package required: pip install lz4")
    offset = 0
    result = bytearray()
    prev_block = b''
    while offset < len(data):
        bsize = struct.unpack_from('<H', data, offset)[0]
        offset += 2
        if bsize == 0:
            break
        block = data[offset:offset + bsize]
        offset += bsize
        dec = lz4.block.decompress(block, uncompressed_size=65536, dict=prev_block)
        result.extend(dec)
        prev_block = dec
    return bytes(result)

def lz4_compress_stream(data):
    """Compress with custom framing: [2B LE size][block]... + [0x0000]."""
    if lz4 is None:
        raise ImportError("lz4 package required: pip install lz4")
    result = bytearray()
    prev_block = b''
    offset = 0
    while offset < len(data):
        chunk = data[offset:offset + BLOCK_SIZE]
        offset += len(chunk)
        compressed = lz4.block.compress(chunk, store_size=False, dict=prev_block)
        result += struct.pack('<H', len(compressed))
        result += compressed
        prev_block = chunk
    result += struct.pack('<H', 0)  # terminator
    return bytes(result)


# ─── Checker PRNG ───────────────────────────────────────────────────────────

class CheckerPRNG:
    """3-byte LFSR PRNG for CheckerByteArchive integrity bytes.

    Seeded from the 4-byte header seed. Generates one checker byte per type tag.
    For void tags (0x00), the PRNG does NOT advance.
    """

    def __init__(self, seed_u32):
        b0 = seed_u32 & 0xFF
        b1 = (seed_u32 >> 8) & 0xFF
        b2 = (seed_u32 >> 16) & 0xFF
        b3 = (seed_u32 >> 24) & 0xFF
        self.a = (b3 ^ b0) & 0xFF
        self.b = b1
        self.c = b2
        self.last = 0

    def next(self, tag=1):
        if tag == 0:
            return self.last
        t = ((self.a << 1) ^ self.a) & 0xFF
        t2 = ((((t >> 2) ^ self.c) >> 3) ^ self.c ^ t) & 0xFF
        self.a, self.b, self.c = self.b, self.c, t2
        self.last = t2
        return t2

    def checksum(self):
        """Compute 4-byte checksum from current PRNG state."""
        a, b, c = self.a, self.b, self.c
        a = ((a << 1) ^ a) & 0xFF
        b = ((b << 1) ^ b) & 0xFF
        a = ((((a >> 2) ^ c) >> 3) ^ c ^ a) & 0xFF
        b = ((((b >> 2) ^ a) >> 3) ^ a ^ b) & 0xFF
        c = ((c << 1) ^ c) & 0xFF
        c = ((((c >> 2) ^ b) >> 3) ^ b ^ c) & 0xFF
        return (a << 16) | (b << 8) | c


# ─── TJS2100 Types ──────────────────────────────────────────────────────────

TAG_VOID   = 0x00
TAG_NULL   = 0x01
TAG_STRING = 0x02
TAG_OCTET  = 0x03
TAG_INT64  = 0x04
TAG_DOUBLE = 0x05
TAG_ARRAY  = 0x81
TAG_DICT   = 0xC1

TAG_NAMES = {
    0x00: 'void', 0x01: 'null', 0x02: 'string', 0x03: 'octet',
    0x04: 'int64', 0x05: 'double', 0x81: 'array', 0xC1: 'dict',
}


# ─── TJS2100 Parser ─────────────────────────────────────────────────────────

class TJSValue:
    """Represents a typed TJS value preserving the original type tag."""
    __slots__ = ('tag', 'value')

    def __init__(self, tag, value):
        self.tag = tag
        self.value = value

    def __repr__(self):
        tname = TAG_NAMES.get(self.tag, f'0x{self.tag:02x}')
        if self.tag == TAG_DICT:
            return f'TJSDict({len(self.value)} entries)'
        elif self.tag == TAG_ARRAY:
            return f'TJSArray({len(self.value)} elems)'
        elif self.tag == TAG_STRING:
            v = self.value
            if len(v) > 40: v = v[:40] + '...'
            return f'TJSString({v!r})'
        elif self.tag == TAG_INT64:
            return f'TJSInt64({self.value})'
        elif self.tag == TAG_DOUBLE:
            return f'TJSDouble({self.value})'
        return f'TJS({tname})'


class TJSDict:
    """Ordered dictionary preserving key order for roundtrip serialization."""
    __slots__ = ('keys_order', 'entries')

    def __init__(self):
        self.keys_order = []
        self.entries = {}

    def __setitem__(self, key, value):
        if key not in self.entries:
            self.keys_order.append(key)
        self.entries[key] = value

    def __getitem__(self, key):
        return self.entries[key]

    def __contains__(self, key):
        return key in self.entries

    def __len__(self):
        return len(self.keys_order)

    def __iter__(self):
        return iter(self.keys_order)

    def items(self):
        for k in self.keys_order:
            yield k, self.entries[k]

    def get(self, key, default=None):
        return self.entries.get(key, default)


def parse_tjs2100(data, seed):
    """Parse TJS2100 binary data into a TJSValue tree.

    Returns (root_value, checksum_ok).
    """
    prng = CheckerPRNG(seed)
    pos = [0]

    def read_byte():
        b = data[pos[0]]; pos[0] += 1; return b

    def read_u32():
        v = struct.unpack_from('<I', data, pos[0])[0]; pos[0] += 4; return v

    def read_i64():
        v = struct.unpack_from('<q', data, pos[0])[0]; pos[0] += 8; return v

    def read_double():
        v = struct.unpack_from('<d', data, pos[0])[0]; pos[0] += 8; return v

    def read_raw(n):
        r = data[pos[0]:pos[0]+n]; pos[0] += n; return r

    def read_string():
        cc = read_u32()
        if cc == 0: return ""
        return read_raw(cc * 2).decode('utf-16-le')

    def read_value():
        tag = read_byte()
        checker = read_byte()
        expected = prng.next(tag)
        # We ignore checker mismatches during parsing (game also does graceful handling)

        if tag == TAG_VOID:
            return TJSValue(TAG_VOID, None)
        elif tag == TAG_NULL:
            return TJSValue(TAG_NULL, None)
        elif tag == TAG_STRING:
            return TJSValue(TAG_STRING, read_string())
        elif tag == TAG_OCTET:
            size = read_u32()
            return TJSValue(TAG_OCTET, read_raw(size))
        elif tag == TAG_INT64:
            return TJSValue(TAG_INT64, read_i64())
        elif tag == TAG_DOUBLE:
            return TJSValue(TAG_DOUBLE, read_double())
        elif tag == TAG_ARRAY:
            count = read_u32()
            return TJSValue(TAG_ARRAY, [read_value() for _ in range(count)])
        elif tag == TAG_DICT:
            count = read_u32()
            d = TJSDict()
            for _ in range(count):
                key = read_string()
                d[key] = read_value()
            return TJSValue(TAG_DICT, d)
        else:
            raise ValueError(f"Unknown tag 0x{tag:02x} at {pos[0]-2}")

    root = read_value()

    # Read and verify checksum
    stored_checksum = struct.unpack_from('<I', data, pos[0])[0]
    computed_checksum = prng.checksum()
    checksum_ok = (stored_checksum == computed_checksum)

    return root, checksum_ok


# ─── TJS2100 Serializer ─────────────────────────────────────────────────────

def serialize_tjs2100(root, seed):
    """Serialize a TJSValue tree to TJS2100 binary data.

    Returns bytes including the 4-byte checksum at the end.
    """
    prng = CheckerPRNG(seed)
    buf = bytearray()

    def write_byte(b):
        buf.append(b & 0xFF)

    def write_u32(v):
        buf.extend(struct.pack('<I', v))

    def write_i64(v):
        buf.extend(struct.pack('<q', v))

    def write_double(v):
        buf.extend(struct.pack('<d', v))

    def write_string(s):
        encoded = s.encode('utf-16-le')
        write_u32(len(s))
        buf.extend(encoded)

    def write_value(val):
        tag = val.tag
        write_byte(tag)
        write_byte(prng.next(tag))

        if tag == TAG_VOID or tag == TAG_NULL:
            pass
        elif tag == TAG_STRING:
            write_string(val.value)
        elif tag == TAG_OCTET:
            write_u32(len(val.value))
            buf.extend(val.value)
        elif tag == TAG_INT64:
            write_i64(val.value)
        elif tag == TAG_DOUBLE:
            write_double(val.value)
        elif tag == TAG_ARRAY:
            write_u32(len(val.value))
            for elem in val.value:
                write_value(elem)
        elif tag == TAG_DICT:
            d = val.value
            write_u32(len(d))
            for key in d:
                write_string(key)
                write_value(d[key])
        else:
            raise ValueError(f"Unknown tag 0x{tag:02x}")

    write_value(root)

    # Append checksum
    buf.extend(struct.pack('<I', prng.checksum()))
    return bytes(buf)


# ─── High-level API ─────────────────────────────────────────────────────────

def read_binary_ksd(filepath):
    """Read a binary KSD file and return (header, root_TJSValue, checksum_ok)."""
    with open(filepath, 'rb') as f:
        data = f.read()
    header = BinaryKSDHeader(data)
    payload = data[header.header_size:]

    decrypted = decrypt_payload(payload, header)
    decompressed = lz4_decompress_stream(decrypted)
    root, checksum_ok = parse_tjs2100(decompressed, header.seed)
    return header, root, checksum_ok


def write_binary_ksd(filepath, header, root):
    """Write a TJSValue tree to a binary KSD file."""
    serialized = serialize_tjs2100(root, header.seed)
    compressed = lz4_compress_stream(serialized)
    encrypted = encrypt_payload(compressed, header)

    with open(filepath, 'wb') as f:
        f.write(header.to_bytes())
        f.write(encrypted)



# ─── JPEG Save Files (APP11 embedded KSD) ─────────────────────────────────────────

def jpeg_unstuff(data):
    """Remove JPEG byte stuffing: every 0xFF 0x00 pair becomes just 0xFF.

    In JPEG scan data, any 0xFF byte must be followed by 0x00 (byte stuffing).
    The APP11 segments carrying save data are embedded in the scan region,
    so their payloads have stuffed 0x00 bytes that must be removed before
    the data can be decrypted.
    """
    result = bytearray()
    i = 0
    while i < len(data):
        result.append(data[i])
        if data[i] == 0xFF and i + 1 < len(data) and data[i + 1] == 0x00:
            i += 2  # skip the stuffed 0x00
        else:
            i += 1
    return bytes(result)


def jpeg_stuff(data):
    """Add JPEG byte stuffing: every 0xFF byte gets a 0x00 inserted after it."""
    result = bytearray()
    for b in data:
        result.append(b)
        if b == 0xFF:
            result.append(0x00)
    return bytes(result)


def extract_app11_payloads(jpeg_data):
    """Extract and concatenate APP11 (0xFF 0xEB) marker payloads from a JPEG.

    Returns the raw concatenated payloads (still byte-stuffed).
    """
    segments = []
    pos = 0
    while pos < len(jpeg_data) - 3:
        if jpeg_data[pos] == 0xFF and jpeg_data[pos + 1] == 0xEB:
            seg_len = struct.unpack_from(">H", jpeg_data, pos + 2)[0]
            payload = jpeg_data[pos + 4 : pos + 2 + seg_len]
            segments.append(payload)
            pos += 2 + seg_len
        else:
            pos += 1
    return b"".join(segments)


def read_jpeg_save(filepath):
    """Read a JPEG save file with embedded APP11 KSD data.

    Returns (header, root_TJSValue, checksum_ok).
    """
    with open(filepath, 'rb') as f:
        jpeg_data = f.read()

    raw_blob = extract_app11_payloads(jpeg_data)
    if not raw_blob:
        raise ValueError(f"No APP11 segments found in {filepath}")

    clean_blob = jpeg_unstuff(raw_blob)
    header = BinaryKSDHeader(clean_blob)
    payload = clean_blob[header.header_size:]

    decrypted = decrypt_payload(payload, header)
    decompressed = lz4_decompress_stream(decrypted)
    root, checksum_ok = parse_tjs2100(decompressed, header.seed)
    return header, root, checksum_ok


def write_jpeg_save(filepath, header, root, template_jpeg_path=None):
    """Write a TJSValue tree into a JPEG save file.

    template_jpeg_path: path to existing JPEG whose APP11 segments will be
    replaced with the new save data.  The JPEG image itself is preserved.
    """
    serialized = serialize_tjs2100(root, header.seed)
    compressed = lz4_compress_stream(serialized)
    encrypted = encrypt_payload(compressed, header)
    blob = header.to_bytes() + encrypted

    # Byte-stuff for JPEG scan embedding
    stuffed = jpeg_stuff(blob)

    if template_jpeg_path is None:
        raise ValueError("template_jpeg_path required for JPEG save writing")

    with open(template_jpeg_path, 'rb') as f:
        template = f.read()

    _replace_app11_segments(filepath, template, stuffed)


def _replace_app11_segments(filepath, template_jpeg, stuffed_data):
    """Replace APP11 segments in an existing JPEG with new stuffed data."""
    MAX_PAYLOAD = 16382  # match game's ~16KB segment size

    # Find first and last APP11 segment in the template
    first_app11_pos = None
    last_app11_end = None
    pos = 0
    while pos < len(template_jpeg) - 3:
        if template_jpeg[pos] == 0xFF and template_jpeg[pos + 1] == 0xEB:
            seg_len = struct.unpack_from(">H", template_jpeg, pos + 2)[0]
            if first_app11_pos is None:
                first_app11_pos = pos
            last_app11_end = pos + 2 + seg_len
            pos = last_app11_end
        else:
            pos += 1

    if first_app11_pos is None:
        raise ValueError("No APP11 segments found in template JPEG")

    before = template_jpeg[:first_app11_pos]
    after = template_jpeg[last_app11_end:]

    # Split stuffed data into APP11 segments
    out = bytearray(before)
    offset = 0
    while offset < len(stuffed_data):
        chunk = stuffed_data[offset:offset + MAX_PAYLOAD]
        seg_len = len(chunk) + 2  # +2 for the length field itself
        out += struct.pack(">HH", 0xFFEB, seg_len)
        out += chunk
        offset += len(chunk)
    out += after

    with open(filepath, 'wb') as f:
        f.write(out)


# ─── Utility: Convert to/from simple Python types ───────────────────────────

def tjs_to_python(val):
    """Convert TJSValue tree to plain Python dict/list/values."""
    if val.tag in (TAG_VOID, TAG_NULL):
        return None
    elif val.tag in (TAG_INT64, TAG_DOUBLE, TAG_STRING):
        return val.value
    elif val.tag == TAG_OCTET:
        return val.value  # bytes
    elif val.tag == TAG_ARRAY:
        return [tjs_to_python(v) for v in val.value]
    elif val.tag == TAG_DICT:
        return {k: tjs_to_python(v) for k, v in val.value.items()}
    return val.value


# ─── Test ────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    import sys

    path = os.path.expandvars(r'%APPDATA%\SisterPosition\sickly_days\data_anchor.ksd')
    if len(sys.argv) > 1:
        path = sys.argv[1]

    print(f"Reading: {path}")
    header, root, checksum_ok = read_binary_ksd(path)
    print(f"Header: {header}")
    print(f"Checksum: {'OK' if checksum_ok else 'FAILED'}")
    print(f"Root: {root}")

    if root.tag == TAG_DICT:
        print(f"\nTop-level keys:")
        for key in root.value:
            val = root.value[key]
            print(f"  '{key}': {val}")

        if 'core' in root.value:
            core = root.value['core']
            if core.tag == TAG_DICT:
                print(f"\n  'core' first 15 keys:")
                for i, (key, val) in enumerate(core.value.items()):
                    if i >= 15: break
                    print(f"    '{key}': {val}")

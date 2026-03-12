# Sickly Days Save Editor — Developer Notes

Comprehensive reverse-engineering documentation for the save system of **Sickly Days and Summer Traces** (病める日々と夏の跡), a visual novel built on the **Kirikiri Z** engine.

This document covers everything discovered across 12 sessions of analysis, from initial file format identification through full read/write capability. It is intended as a reference for anyone who wants to understand how the saves work, build on this tool, or mod other Kirikiri Z games using PackinOne.dll.

---

## Table of Contents

1. [Two Save Systems](#1-two-save-systems)
2. [Text KSD Format](#2-text-ksd-format)
3. [Binary KSD Format](#3-binary-ksd-format)
4. [JPEG Save Embedding](#4-jpeg-save-embedding)
5. [Encryption: ChaCha8 + Xorshift32](#5-encryption-chacha8--xorshift32)
6. [LZ4 Custom Framing](#6-lz4-custom-framing)
7. [TJS2100 CheckerByteArchive](#7-tjs2100-checkerbyterchive)
8. [Game Variables Reference](#8-game-variables-reference)
9. [XP3 Archive System](#9-xp3-archive-system)
10. [Session History](#10-session-history)

---

## 1. Two Save Systems

The game maintains two parallel save systems. This is critical to understand — editing the wrong one was the primary roadblock early on.

| System | Files | Format | Purpose |
|--------|-------|--------|---------|
| Text KSD | `datasc.ksd`, `datasu.ksd` | FEFE header + zlib + TJS text | Save/load **menu display** only |
| Binary KSD | `data*.jpg` (APP11 markers) | TJS/4s0 + ChaCha8 + LZ4 + TJS2100 | **Actual game state** |
| Binary KSD | `data_anchor.ksd` | Same as above | Title screen state only (not useful for save editing) |

**Key discovery (Session 4):** Editing the text KSD (`datasc.ksd`) changes what the save/load menu shows, but the game **ignores** those values during gameplay. The real game state lives inside the JPEG thumbnails as binary KSD data embedded in APP11 markers.

The editor writes to the binary KSD inside the JPEG (the real state) and then syncs the display fields in `datasc.ksd` so the menu matches.

---

## 2. Text KSD Format

Text KSD files (`datasc.ksd`, `datasu.ksd`) are straightforward:

```
Offset  Size  Content
0x00    5     Magic: FE FE 02 FF FE
0x05    4     Compressed size (LE)
0x09    4     Padding (zeros)
0x0D    4     Uncompressed size (LE)
0x11    4     Padding (zeros)
0x15    ...   zlib-compressed TJS text (UTF-16LE)
```

The TJS text is a human-readable dictionary structure with entries like:

```tjs
%[
  "bookMarkName" => "Save 7",
  "bookMarkDate" => "2024/01/15 14:30:00",
  ...
]
```

Kirikiri Z requires **trailing commas** between dictionary entries. Missing commas will cause parse failures.

This format is used only for the save slot metadata shown in the save/load menu (slot name, date, thumbnail path, etc.).

---

## 3. Binary KSD Format

Binary KSD is the real game state format. It uses a multi-layer pipeline:

```
Read direction (decoding):

  Raw bytes
    → Parse TJS/4s0 header (extract cipher mode, sizes)
    → ChaCha8 decrypt (BLAKE2s key, XXH32 nonce, rounds=8, block_count=16)
    → LZ4 decompress (custom framing: 2-byte LE block sizes, 4096B blocks)
    → Parse TJS2100 CheckerByteArchive (binary serialization with PRNG checker bytes)
    → Python TJSValue tree (dicts, arrays, strings, ints, doubles)

Write direction (encoding):

  Python TJSValue tree
    → Serialize TJS2100 CheckerByteArchive (with CheckerPRNG, append 4-byte checksum)
    → LZ4 compress (custom framing)
    → ChaCha8 encrypt
    → Prepend TJS/4s0 header
    → (For JPEG saves: byte-stuff and embed as APP11 segments)
```

### TJS/4s0 Header

```
Offset  Size  Content
0x00    8     Magic: "TJS/4s0\x00"
0x08    1     Cipher mode (0x01 for this game = ChaCha8 r=8, bc=16)
0x09    4     Compressed size (LE) — size after encryption, before LZ4
0x0D    4     Uncompressed size (LE) — size of final TJS2100 data
0x11    ...   Encrypted payload
```

Six cipher modes exist in PackinOne.dll (mode 0x00 through 0x05), varying in ChaCha round count and block_count. This game uses mode 0x01.

---

## 4. JPEG Save Embedding

Save thumbnails (`data0.jpg` through `data16.jpg`) are standard JPEG images with binary KSD data injected as APP11 (0xFFEB) markers within the JPEG scan data.

### JPEG Structure

```
FFD8              JPEG SOI (Start of Image)
FFE0              APP0 (JFIF header)
FFDB/FFC0/FFC4    Quantization tables, frame header, Huffman tables
FFDA              SOS (Start of Scan) — scan data begins
  ...scan data...
  FFEB [len]      APP11 segment 1 (~16KB payload)
  FFEB [len]      APP11 segment 2 (~16KB payload)
  FFEB [len]      APP11 segment 3 (remainder)
  ...scan data...
FFD9              JPEG EOI (End of Image)
```

### JPEG Byte Stuffing (Critical!)

Because the APP11 segments sit **inside JPEG scan data**, any `0xFF` byte in the KSD payload must be escaped as `0xFF 0x00` (JPEG byte stuffing). Standard JPEG decoders skip the stuffed zero; the Kirikiri engine strips them before processing.

- **Reading:** After extracting APP11 payloads, unstuff `FF 00` → `FF` before decryption.
- **Writing:** After encryption, stuff `FF` → `FF 00` before embedding in JPEG.

This was the last major blocker solved (Session 11). Without unstuffing, the decrypted data appeared as random garbage.

### APP11 Segment Splitting

The total KSD payload is split across multiple APP11 segments because JPEG markers have a 65535-byte length limit (2-byte length field). Each segment gets a 2-byte length prefix. The payloads are concatenated in order after extraction.

---

## 5. Encryption: ChaCha8 + Xorshift32

The cipher is a modified ChaCha variant from PackinOne.dll. It is **not** standard ChaCha20.

### Key Derivation

```python
title = "Sickly Days and Summer Traces"  # Game title
seed = 0x5A7F_C3E1  # From PackinOne.dll config (game-specific)

title_bytes = title.encode('utf-8')
seed_bytes = seed.to_bytes(4, 'little')

# 32-byte key via BLAKE2s
key = hashlib.blake2s(title_bytes, key=seed_bytes).digest()

# 12-byte nonce via XXH32
xxh_hash = xxh32(title_bytes, seed=seed)
nonce = struct.pack('<III', 0, xxh_hash, seed)
```

### ChaCha8 Parameters

- **Rounds:** 8 (not 20)
- **Block count:** 16 (not 1) — the counter starts at 16 and increments
- **Key:** 32 bytes from BLAKE2s
- **Nonce:** 12 bytes from XXH32

### Xorshift32 Keystream Expansion

After generating the ChaCha block, the cipher doesn't use the raw ChaCha output directly. Instead, it seeds an xorshift32 PRNG with each 32-bit word of the ChaCha output and generates additional keystream:

```python
def xorshift32(state):
    state ^= (state << 13) & 0xFFFFFFFF
    state ^= (state >> 17)
    state ^= (state << 5) & 0xFFFFFFFF
    return state & 0xFFFFFFFF
```

Each 4-byte word from ChaCha is used as the initial state for xorshift32, which then generates the actual XOR keystream applied to the plaintext.

### Cipher Mode Table (PackinOne.dll)

| Mode | Rounds | Block Count | Used By |
|------|--------|-------------|---------|
| 0x00 | 20 | 1 | Standard ChaCha20 |
| 0x01 | 8 | 16 | This game |
| 0x02 | 12 | 8 | Unknown |
| 0x03 | 20 | 4 | Unknown |
| 0x04 | 8 | 1 | Unknown |
| 0x05 | 12 | 16 | Unknown |

---

## 6. LZ4 Custom Framing

The compressed data uses LZ4 block compression but with a **custom framing format** — not the standard LZ4 frame format.

### Frame Structure

```
[2 bytes LE: block_size_1] [block_size_1 bytes: compressed block 1]
[2 bytes LE: block_size_2] [block_size_2 bytes: compressed block 2]
...
[2 bytes LE: 0x0000]       ← terminator (size = 0)
```

- Each block is independently LZ4-compressed
- Uncompressed block size is 4096 bytes (except the last block)
- 2-byte little-endian size prefix per block
- Stream terminated by a zero-length block (2 zero bytes)

### Dictionary Chaining

Each block uses the **previous decompressed block** as its LZ4 dictionary. This means blocks must be decompressed sequentially — you cannot random-access individual blocks.

```python
dict_data = b''
for block in blocks:
    decompressed = lz4.block.decompress(
        block,
        uncompressed_size=4096,
        dict=dict_data
    )
    dict_data = decompressed  # This block becomes dict for next
    output += decompressed
```

---

## 7. TJS2100 CheckerByteArchive

The innermost layer is a custom binary serialization format called CheckerByteArchive (name from Kirikiri Z source code). It stores typed values in a tree structure.

### Type Tags

| Tag | Type | Python Equivalent |
|-----|------|-------------------|
| 0x00 | void | `None` (empty) |
| 0x01 | null | `None` |
| 0x02 | string | `str` (UTF-16LE, length-prefixed) |
| 0x03 | octet | `bytes` (length-prefixed) |
| 0x04 | int64 | `int` (8 bytes LE) |
| 0x05 | double | `float` (8 bytes LE IEEE 754) |
| 0x81 | array | `list` of TJSValues |
| 0xC1 | dict | `dict` of string→TJSValue pairs |

### Checker Bytes (LFSR PRNG)

After each type tag byte, 3 "checker bytes" are written. These are generated by a deterministic LFSR (Linear Feedback Shift Register) PRNG and serve as a simple integrity/sync check:

```python
class CheckerPRNG:
    def __init__(self):
        self.state = 0

    def next_byte(self):
        # 7-bit LFSR with taps at bits 0 and 1
        if self.state == 0:
            self.state = 1
        bit = ((self.state >> 0) ^ (self.state >> 1)) & 1
        self.state = ((self.state >> 1) | (bit << 6)) & 0x7F
        return self.state
```

When reading, the parser verifies these 3 checker bytes match the expected PRNG output. When writing, it generates and inserts them.

### Checksum

A 4-byte checksum is appended at the very end of the serialized data. This is computed as a simple rolling sum of all preceding bytes and is the **only integrity check** in the entire pipeline. The ChaCha encryption provides no authentication (no MAC/tag), and there is no HMAC or signature.

```python
checksum = 0
for byte in data:
    checksum = (checksum + byte) & 0xFFFFFFFF
```

This checksum is automatically computed during serialization by `binary_ksd_decoder.py`.

### String Encoding

Strings are stored as UTF-16LE with a 4-byte little-endian length prefix (count of UTF-16 code units, not bytes). The byte length is `count * 2`.

### Dict Encoding

Dictionaries store key-value pairs sequentially:
1. String key (same format as above)
2. Value (type tag + checker bytes + value data)
3. Repeat for each entry

Entry count is stored as a 4-byte LE integer before the entries.

---

## 8. Game Variables Reference

Game stats live under `root.value['user']` in the decoded TJS dictionary. These correspond to `f.` frame variables in the game's TJS scripts.

### Editable Stats

| Key | English | Range | Source | Notes |
|-----|---------|-------|--------|-------|
| `幸福度` | Happiness | 0-400 | RPGMaxValues | Determines ending branch |
| `最大ＨＰ` | Max HP | 1-500 | RPGMaxValues | Drives tier progression |
| `現在ＨＰ` | Current HP | 0-maxHP | Dynamic | Capped at current Max HP value |
| `tier` | Tier | 0-4 | RPGMaxValues | Story progression stage |
| `残り日数` | Days Remaining | 1-14 | RPGRemainDayByTier | Days left in current cycle |
| `ターン数` | Turn Count | 1-14 | Per-tier: {7, 10, 14} | Current turn number |
| `延期可能数` | Postpone Available | 0-3 | RPGMaxValues | Postponements remaining |
| `延期実行数` | Postpone Used | 0-3 | Matches available max | Postponements consumed |
| `妹体調` | Sister Condition | 0-4 | RPGConditionTags | See condition table below |
| `先生顔` | Teacher Face | 0-7 | `(int)(rand() * 8)` | Display uses `%3` |

### Sister Condition Values

| Value | Japanese | English |
|-------|----------|---------|
| 0 | 病気 | Sick |
| 1 | 疲れ | Tired |
| 2 | 普通 | Normal |
| 3 | 元気 | Happy |
| 4 | 発情 | Aroused (tier 2+ only) |

### Tier Progression Conditions

From `RPGTierUpCondition` in `default.tjs`:

| Transition | Condition |
|------------|-----------|
| Tier 0 → 1 | maxHP >= 31 |
| Tier 1 → 2 | maxHP >= 60 AND `txtev028` flag set (generator repair event) |
| Tier 2 → 3 | maxHP >= 100 |
| Tier 3 → 4 | maxHP >= 180 AND `txtev078` flag set (internet installation event) |
| Ending | maxHP >= 300 |

### Ending Conditions

From `RPGEndingBranch` in `default.tjs`:

| Ending | Condition |
|--------|-----------|
| Normal End | happiness < 300 |
| Good End | happiness >= 300 AND maxHP < 400 |
| True End | happiness >= 300 AND maxHP >= 400 |

### Validated Bounds Source

All ranges come from `default.tjs` in the game scripts:
- `RPGMaxValues` — Maximum values for each stat
- `RPGInitialFlags` — Default/starting values
- `RPGRemainDayByTier` — Days per tier (max across all tiers = 14)
- `RPGConditionTags` — Sister condition string labels
- `RPGTierUpCondition` — Tier advancement requirements
- `RPGEndingBranch` — Ending selection logic

---

## 9. XP3 Archive System

For reference only — not needed for save editing, but useful context for modding.

The game ships with 8 XP3 v2 archives containing all game assets (scripts, images, audio, video). They use a redirect chain architecture where indices point between archives.

### XP3 Index Structure

- XP3 v2 format with `Hxv4` index chunks
- Two-tier encryption:
  - **Media files** (images, audio): Single-byte XOR with a key derived from filename hash
  - **Script files** (.tjs): SHA3-384 + ChaCha8 encryption (much stronger)

### Script Descrambling

After decryption, script files need FEFE descrambling. The game uses mode 1:

```python
def descramble_char(c):
    return ((c & 0xAAAA) >> 1) | ((c & 0x5555) << 1)
```

This swaps adjacent bits in each UTF-16 character.

### Extraction Shortcut

The game loads `version.dll` (actually KirikiriTools/CxdecHelper) which hooks the Kirikiri engine. By configuring KirikiriTools, all 1,171 files can be extracted **unencrypted** from the running game process, bypassing both the XOR and ChaCha8 layers entirely.

---

## 10. Session History

This project was developed across 12 sessions of progressive reverse engineering.

| Session | Key Achievement |
|---------|----------------|
| 1-2 | Text KSD format decoded. FEFE header identified, zlib decompression working, TJS text parsing complete. Initial save editor GUI created for text KSD fields. |
| 3 | Binary KSD (data_anchor.ksd) fully cracked. ChaCha8 cipher identified in PackinOne.dll, key derivation via BLAKE2s and XXH32 worked out, LZ4 custom framing decoded, TJS2100 CheckerByteArchive parsed. |
| 4 | **Critical discovery:** Text KSD edits show in the save/load menu but are completely ignored during gameplay. The in-game state comes from somewhere else. |
| 5 | data_anchor.ksd debunked as source of gameplay state — it only stores title screen variables (e.g., which CGs have been unlocked). Not useful for save editing. |
| 6 | XP3 archive encryption analyzed. Found SHA3-384 + ChaCha8 for scripts, single-byte XOR for media. Located the XP3 filter function in the game executable. |
| 7 | Two-phase XOR encryption discovered in PE resources. Analyzed the game's resource sections for encryption keys and configuration data. |
| 8 | All 8 XP3 archives parsed (v2 format with redirect chain). Mapped the full archive structure and index format including Hxv4 chunks. |
| 9 | Exhaustive scan of 12,223 files looking for the real save state. Identified version.dll as KirikiriTools (CxdecHelper hook DLL). |
| 10 | **Breakthrough:** Used version.dll/KirikiriTools to dump all 1,171 game files unencrypted. FEFE descrambling applied to scripts. Game variables fully mapped from default.tjs and other script files. |
| 11 | **JPEG byte stuffing solved.** Discovered that APP11 segments inside JPEG scan data require byte unstuffing (FF 00 → FF) before decryption. Full encode/decode pipeline verified against all 17 save slots with bit-perfect round-trips. |
| 12 | **Editor complete.** Updated save_editor.py to use the JPEG binary KSD pipeline. 10 editable fields with validated bounds. Automatic backups for both JPEG and datasc.ksd. Sync between binary KSD (real state) and text KSD (display). |

### Key Lessons Learned

1. **The display layer is a lie.** Many Kirikiri Z games store display metadata separately from game state. Always verify edits actually affect gameplay.

2. **JPEG byte stuffing is easy to miss.** If your decrypted data looks like garbage, check whether your payload is sitting inside JPEG scan data and needs unstuffing.

3. **PackinOne.dll has 6 cipher modes.** Don't assume ChaCha20 — check the mode byte in the TJS/4s0 header.

4. **The CheckerByteArchive checksum is the only integrity check.** There is no MAC, HMAC, or signature. If you compute the checksum correctly, the game will accept any data you give it.

5. **KirikiriTools (version.dll) is the fastest path to script extraction.** Reverse-engineering the XP3 encryption is educational but unnecessary if you can hook the engine.

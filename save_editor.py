#!/usr/bin/env python3
"""
Sickly Days and Summer Traces - Save File Editor
==================================================
A GUI tool for viewing and editing save files for Sickly Days and Summer Traces
(Kirikiri Z / KAG engine).

Edits actual in-game state stored inside JPEG save thumbnails (APP11 binary KSD),
and optionally syncs the display-only metadata in datasc.ksd bookMarkIndex.

Text KSD (datasc.ksd/datasu.ksd): zlib-compressed TJS text — display metadata only.
Binary KSD (data*.jpg APP11): ChaCha8 + LZ4 + TJS2100 — actual game state.
"""

import os
import re
import sys
import json
import zlib
import struct
import shutil
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from datetime import datetime
from pathlib import Path
from io import BytesIO

try:
    from binary_ksd_decoder import (
        read_binary_ksd, write_binary_ksd, tjs_to_python,
        read_jpeg_save, write_jpeg_save,
        BinaryKSDHeader, TJSValue, TAG_DICT, TAG_INT64, TAG_DOUBLE, TAG_STRING,
    )
    HAS_BINARY_KSD = True
except ImportError:
    HAS_BINARY_KSD = False

# ─── Constants ───────────────────────────────────────────────────────────────

KSD_MAGIC = b'\xfe\xfe\x02\xff\xfe'
KSD_HEADER_SIZE = 21  # 5 magic + 4 comp_size + 4 padding + 4 uncomp_size + 4 padding
BINARY_KSD_MAGIC = b'TJS/4s0\x00'

# AppData path for binary KSD (data_anchor.ksd)
APPDATA_SAVE_DIR = os.path.join(
    os.environ.get('APPDATA', ''), 'SisterPosition', 'sickly_days'
)

# Game-specific identifiers for auto-detection
GAME_EXE_NAME = "sickly_days.exe"
STEAM_APP_ID = None  # Will detect from folder structure

# JPEG save game variables with validated bounds from scripts_decoded/default.tjs
# These are the actual in-game state variables under root.value['user']
# Format: (tjs_key, display_name, description, min_val, max_val)
JPEG_STAT_FIELDS = [
    ("\u5e78\u798f\u5ea6",       "Happiness",          "Main stat",                                0, 400),
    ("\u6700\u5927\uff28\uff30", "Max HP",             "Maximum hit points",                       1, 500),
    ("\u73fe\u5728\uff28\uff30", "Current HP",         "Current hit points (\u2264 Max HP)",       0, 500),
    ("tier",                     "Tier",               "Progression tier",                         0, 4),
    ("\u6b8b\u308a\u65e5\u6570", "Days Remaining",     "Days until checkup",                       1, 14),
    ("\u30bf\u30fc\u30f3\u6570", "Turn Count",         "Status bar gauge segments",                1, 14),
    ("\u5ef6\u671f\u53ef\u80fd\u6570", "Postpone Available", "Postponements remaining",            0, 3),
    ("\u5ef6\u671f\u5b9f\u884c\u6570", "Postpone Used",      "Postponements used",                0, 3),
    ("\u59b9\u4f53\u8abf",       "Sister Condition",   "0=sick 1=tired 2=normal 3=happy 4=aroused", 0, 4),
    ("\u5148\u751f\u9854",       "Teacher Face",       "Teacher icon type (face %3)",              0, 7),
]

# Sister condition labels for display
SISTER_CONDITION_LABELS = {
    0: "Sick (\u4f53\u8abf\u4e0d\u826f)",
    1: "Tired (\u75b2\u52b4)",
    2: "Normal (\u666e\u901a)",
    3: "Happy (\u4e0a\u6a5f\u5acc)",
    4: "Aroused (\u6b32\u60c5) [Tier 2+]",
}

# Mapping from JPEG user dict keys to bookMarkIndex Info keys (for sync)
JPEG_TO_BOOKMARK_MAP = {
    "\u5e78\u798f\u5ea6":       "happiness",
    "\u6700\u5927\uff28\uff30": "maxhp",
    "\u73fe\u5728\uff28\uff30": "curhp",
    "\u6b8b\u308a\u65e5\u6570": "daysleft",
    "tier":                     "tier",
}

# Additional Info fields (read-only display)
INFO_DISPLAY_FIELDS = [
    ("textlang",  "Language"),
    ("rpgview",   "RPG View"),
    ("autosave",  "Auto Save"),
]

# ─── TJS Parser ──────────────────────────────────────────────────────────────
# Parses TJS dictionary text notation into Python objects.
# Format examples:
#   (const) %[ "key" => value, ... ]   → dict (OrderedDict-like)
#   (const) [ val1, val2, ... ]        → list
#   "string"                           → str
#   123                                → int
#   void                               → None
#   0x1.D4C0000000000p14 /* 30000 */   → TjsFloat (preserves original text)


class TjsFloat:
    """Represents a TJS hex float value, preserving the original text for round-trip."""
    def __init__(self, raw_text, value):
        self.raw_text = raw_text
        self.value = value

    def __repr__(self):
        return f"TjsFloat({self.value}, raw={self.raw_text!r})"

    def __eq__(self, other):
        if isinstance(other, TjsFloat):
            return self.value == other.value
        return NotImplemented


class TjsDict(dict):
    """OrderedDict-like dict that preserves insertion order (Python 3.7+)."""
    pass


class TjsParser:
    """Recursive descent parser for TJS dictionary notation."""

    def __init__(self, text):
        self.text = text
        self.pos = 0
        self.length = len(text)

    def parse(self):
        self._skip_whitespace()
        result = self._parse_value()
        self._skip_whitespace()
        return result

    def _skip_whitespace(self):
        while self.pos < self.length and self.text[self.pos] in ' \t\r\n,':
            self.pos += 1

    def _peek(self, n=1):
        return self.text[self.pos:self.pos + n]

    def _expect(self, s):
        if self.text[self.pos:self.pos + len(s)] != s:
            ctx = self.text[max(0, self.pos - 20):self.pos + 20]
            raise ValueError(
                f"Expected {s!r} at pos {self.pos}, got {self._peek(len(s))!r}. "
                f"Context: ...{ctx}..."
            )
        self.pos += len(s)

    def _parse_value(self):
        self._skip_whitespace()

        if self.pos >= self.length:
            raise ValueError("Unexpected end of input")

        # (const) %[ ... ] → dict
        # (const) [ ... ]  → list
        if self.text[self.pos:self.pos + 7] == '(const)':
            self.pos += 7
            self._skip_whitespace()
            if self._peek(2) == '%[':
                return self._parse_dict()
            elif self._peek(1) == '[':
                return self._parse_list()
            else:
                raise ValueError(f"Expected %[ or [ after (const) at pos {self.pos}")

        # "string"
        if self._peek(1) == '"':
            return self._parse_string()

        # void
        if self.text[self.pos:self.pos + 4] == 'void':
            self.pos += 4
            return None

        # Hex float: 0x1.D4C0000000000p14 /* 30000 */
        if self.text[self.pos:self.pos + 2] == '0x':
            return self._parse_hex_float()

        # Negative number
        if self._peek(1) == '-':
            return self._parse_number()

        # Number
        if self._peek(1).isdigit():
            return self._parse_number()

        raise ValueError(
            f"Unexpected character {self._peek(1)!r} at pos {self.pos}. "
            f"Context: ...{self.text[max(0, self.pos-10):self.pos+20]}..."
        )

    def _parse_dict(self):
        self._expect('%[')
        result = TjsDict()

        self._skip_whitespace()
        while self.pos < self.length and self._peek(1) != ']':
            # Parse key
            key = self._parse_string()
            self._skip_whitespace()
            self._expect('=>')
            self._skip_whitespace()
            # Parse value
            value = self._parse_value()
            result[key] = value
            self._skip_whitespace()

        self._expect(']')
        return result

    def _parse_list(self):
        self._expect('[')
        result = []

        self._skip_whitespace()
        while self.pos < self.length and self._peek(1) != ']':
            value = self._parse_value()
            result.append(value)
            self._skip_whitespace()

        self._expect(']')
        return result

    def _parse_string(self):
        self._expect('"')
        chars = []
        while self.pos < self.length:
            c = self.text[self.pos]
            if c == '\\':
                self.pos += 1
                if self.pos < self.length:
                    nc = self.text[self.pos]
                    if nc == '"':
                        chars.append('"')
                    elif nc == '\\':
                        chars.append('\\')
                    elif nc == 'n':
                        chars.append('\n')
                    elif nc == 'r':
                        chars.append('\r')
                    elif nc == 't':
                        chars.append('\t')
                    elif nc == "'":
                        chars.append("'")
                    elif nc == 'x':
                        # \xNN hex escape
                        hex_str = self.text[self.pos + 1:self.pos + 3]
                        chars.append(chr(int(hex_str, 16)))
                        self.pos += 2
                    else:
                        chars.append('\\')
                        chars.append(nc)
                self.pos += 1
            elif c == '"':
                self.pos += 1
                return ''.join(chars)
            else:
                chars.append(c)
                self.pos += 1

        raise ValueError("Unterminated string")

    def _parse_hex_float(self):
        # Match pattern like: 0x1.D4C0000000000p14 /* 30000 */
        start = self.pos
        # Read the hex float part
        m = re.match(
            r'0x[0-9a-fA-F]+\.[0-9a-fA-F]+p[+-]?\d+',
            self.text[self.pos:]
        )
        if not m:
            raise ValueError(f"Invalid hex float at pos {self.pos}")

        hex_part = m.group(0)
        self.pos += len(hex_part)
        value = float.fromhex(hex_part)

        # Check for /* comment */ annotation
        self._skip_whitespace()
        raw_text = hex_part
        if self.text[self.pos:self.pos + 2] == '/*':
            comment_end = self.text.index('*/', self.pos + 2)
            comment = self.text[self.pos:comment_end + 2]
            raw_text = hex_part + ' ' + comment
            self.pos = comment_end + 2

        return TjsFloat(raw_text, value)

    def _parse_number(self):
        start = self.pos
        if self._peek(1) == '-':
            self.pos += 1
        while self.pos < self.length and self.text[self.pos].isdigit():
            self.pos += 1
        num_str = self.text[start:self.pos]
        return int(num_str)


def parse_tjs(text):
    """Parse a TJS dictionary text string into Python objects."""
    parser = TjsParser(text)
    return parser.parse()


# ─── TJS Serializer ──────────────────────────────────────────────────────────

def _append_comma(entry_str):
    """Add a trailing comma to the last line of a serialized entry."""
    lines = entry_str.split('\n')
    lines[-1] += ','
    return '\n'.join(lines)


def serialize_tjs(obj, indent=0):
    """Serialize a Python object back to TJS dictionary notation.

    Produces valid TJS with commas between entries (matching Kirikiri Z format).
    """
    prefix = ' ' * indent

    if obj is None:
        return 'void'

    if isinstance(obj, TjsFloat):
        return obj.raw_text

    if isinstance(obj, bool):
        return '1' if obj else '0'

    if isinstance(obj, int):
        return str(obj)

    if isinstance(obj, str):
        # Escape special characters
        escaped = obj.replace('\\', '\\\\')
        escaped = escaped.replace('"', '\\"')
        escaped = escaped.replace("'", "\\'")
        escaped = escaped.replace('\n', '\\n')
        escaped = escaped.replace('\r', '\\r')
        escaped = escaped.replace('\t', '\\t')
        return f'"{escaped}"'

    if isinstance(obj, dict):
        if not obj:
            return '(const) %[\n' + prefix + ']'
        items = list(obj.items())
        lines = ['(const) %[']
        for i, (key, value) in enumerate(items):
            val_str = serialize_tjs(value, indent + 1)
            entry = f'{prefix} {serialize_tjs(key)} => {val_str}'
            # Add comma after every entry except the last
            if i < len(items) - 1:
                entry = _append_comma(entry)
            lines.append(entry)
        lines.append(f'{prefix}]')
        return '\n'.join(lines)

    if isinstance(obj, list):
        if not obj:
            return '(const) [\n' + prefix + ']'
        lines = ['(const) [']
        for i, value in enumerate(obj):
            val_str = serialize_tjs(value, indent + 1)
            entry = f'{prefix} {val_str}'
            # Add comma after every element except the last
            if i < len(obj) - 1:
                entry = _append_comma(entry)
            lines.append(entry)
        lines.append(f'{prefix}]')
        return '\n'.join(lines)

    return str(obj)


# ─── KSD File I/O ────────────────────────────────────────────────────────────

def read_ksd(filepath):
    """Read a KSD file and return the parsed TJS dictionary.

    Returns (parsed_dict, raw_text) tuple.
    """
    with open(filepath, 'rb') as f:
        data = f.read()

    if len(data) < KSD_HEADER_SIZE:
        raise ValueError(f"File too small: {len(data)} bytes")

    magic = data[:5]
    if magic != KSD_MAGIC:
        raise ValueError(f"Invalid KSD magic: {magic.hex()} (expected {KSD_MAGIC.hex()})")

    comp_size = struct.unpack_from('<I', data, 5)[0]
    uncomp_size = struct.unpack_from('<I', data, 13)[0]

    compressed = data[KSD_HEADER_SIZE:]
    decompressed = zlib.decompress(compressed)

    if len(decompressed) != uncomp_size:
        raise ValueError(
            f"Decompressed size mismatch: got {len(decompressed)}, "
            f"expected {uncomp_size}"
        )

    text = decompressed.decode('utf-16-le')
    parsed = parse_tjs(text)
    return parsed, text


def write_ksd(filepath, data_dict):
    """Serialize a TJS dictionary and write it as a KSD file."""
    text = serialize_tjs(data_dict)
    encoded = text.encode('utf-16-le')
    compressed = zlib.compress(encoded)

    header = bytearray(KSD_HEADER_SIZE)
    header[0:5] = KSD_MAGIC
    struct.pack_into('<I', header, 5, len(compressed))
    # padding at 9-12 (already zeros)
    struct.pack_into('<I', header, 13, len(encoded))
    # padding at 17-20 (already zeros)

    with open(filepath, 'wb') as f:
        f.write(header)
        f.write(compressed)


# ─── Save Directory Detection ────────────────────────────────────────────────

def find_save_directories():
    """Auto-detect possible save data directories.

    Returns a list of (path, label) tuples.
    """
    candidates = []

    # Check common Steam library locations
    steam_paths = [
        os.path.join(os.environ.get('ProgramFiles(x86)', ''), 'Steam'),
        os.path.join(os.environ.get('ProgramFiles', ''), 'Steam'),
        'C:\\Steam',
        'D:\\Steam',
        'E:\\Steam',
        'F:\\Steam',
        'G:\\Steam',
        'H:\\Steam',
    ]

    # Also check all drive letters for common game install patterns
    for drive in 'CDEFGHIJ':
        steam_paths.append(f'{drive}:\\Games\\Steam')
        steam_paths.append(f'{drive}:\\SteamLibrary')
        steam_paths.append(f'{drive}:\\Program Files (x86)\\Steam')

    # Search Steam userdata directories
    for steam_base in steam_paths:
        userdata = os.path.join(steam_base, 'userdata')
        if os.path.isdir(userdata):
            try:
                for user_id in os.listdir(userdata):
                    user_path = os.path.join(userdata, user_id)
                    if os.path.isdir(user_path):
                        # Look for game folders containing Remote with KSD files
                        for game_id in os.listdir(user_path):
                            remote = os.path.join(user_path, game_id, 'remote')
                            if os.path.isdir(remote):
                                ksd_path = os.path.join(remote, 'datasc.ksd')
                                if os.path.isfile(ksd_path):
                                    label = f"Steam ({user_id}/{game_id})"
                                    candidates.append((remote, label))
            except PermissionError:
                continue

    # Check known game installation paths (scan for 0/Remote structure)
    game_paths = []
    for drive in 'CDEFGHIJ':
        game_paths.extend([
            f'{drive}:\\Games',
            f'{drive}:\\Games\\Stuff',
            os.path.join(os.environ.get('ProgramFiles(x86)', ''), 'Steam',
                         'steamapps', 'common'),
            os.path.join(f'{drive}:\\SteamLibrary', 'steamapps', 'common'),
        ])

    for base_path in game_paths:
        if not os.path.isdir(base_path):
            continue
        try:
            for item in os.listdir(base_path):
                if 'sickly' in item.lower() or 'summer traces' in item.lower():
                    game_dir = os.path.join(base_path, item)
                    # Check for 0/Remote structure
                    remote = os.path.join(game_dir, '0', 'Remote')
                    if os.path.isdir(remote):
                        ksd_path = os.path.join(remote, 'datasc.ksd')
                        if os.path.isfile(ksd_path):
                            candidates.append((remote, f"Game Folder: {item}"))
        except PermissionError:
            continue

    # Deduplicate by resolved path
    seen = set()
    unique = []
    for path, label in candidates:
        resolved = os.path.realpath(path)
        if resolved not in seen:
            seen.add(resolved)
            unique.append((path, label))

    return unique


# ─── Save Data Model ─────────────────────────────────────────────────────────

class SaveData:
    """Represents the complete save data from a directory."""

    def __init__(self, directory):
        self.directory = directory
        self.datasc_path = os.path.join(directory, 'datasc.ksd')
        self.datasu_path = os.path.join(directory, 'datasu.ksd')
        self.datasc = None  # Parsed TJS dict
        self.datasu = None  # Parsed TJS dict
        self.datasc_text = ""  # Raw TJS text
        self.datasu_text = ""  # Raw TJS text
        self.slots = {}  # slot_number → slot info dict
        # Binary KSD (data_anchor.ksd) from AppData
        self.data_anchor_path = os.path.join(APPDATA_SAVE_DIR, 'data_anchor.ksd')
        self.data_anchor_header = None   # BinaryKSDHeader
        self.data_anchor_root = None     # TJSValue tree
        self.data_anchor_ok = False      # Checksum verified
        # JPEG save cache: slot_num → (header, root, checksum_ok)
        self.jpeg_cache = {}

    def load(self):
        """Load and parse both KSD files + data_anchor.ksd."""
        if os.path.isfile(self.datasc_path):
            self.datasc, self.datasc_text = read_ksd(self.datasc_path)
        else:
            raise FileNotFoundError(f"datasc.ksd not found in {self.directory}")

        if os.path.isfile(self.datasu_path):
            self.datasu, self.datasu_text = read_ksd(self.datasu_path)
        else:
            self.datasu = TjsDict()
            self.datasu_text = ""

        self._load_data_anchor()
        self._parse_slots()

    def _load_data_anchor(self):
        """Try to load data_anchor.ksd from AppData (non-fatal if missing)."""
        if not HAS_BINARY_KSD:
            return
        if not os.path.isfile(self.data_anchor_path):
            return
        try:
            header, root, checksum_ok = read_binary_ksd(self.data_anchor_path)
            self.data_anchor_header = header
            self.data_anchor_root = root
            self.data_anchor_ok = checksum_ok
        except Exception:
            pass

    def _parse_slots(self):
        """Extract save slot data from bookMarkIndex."""
        self.slots.clear()
        bmi = self.datasc.get('bookMarkIndex')
        if not isinstance(bmi, dict):
            return

        for key, slot_data in bmi.items():
            try:
                slot_num = int(key)
            except (ValueError, TypeError):
                continue

            if slot_data is None:  # void entry
                continue

            if not isinstance(slot_data, dict):
                continue

            info = slot_data.get('Info', {})
            if not isinstance(info, dict):
                info = {}

            self.slots[slot_num] = {
                'num': slot_num,
                'info': info,
                'date': slot_data.get('Date', ''),
                'playtime': slot_data.get('PlayTime', 0),
                'name': slot_data.get('Name', ''),
                'storage': slot_data.get('Storage', ''),
                'storetime': slot_data.get('StoreTime', 0),
                'last_text': info.get('lastText', ''),
                # Stats (from bookMarkIndex display metadata)
                'happiness': info.get('happiness', 0),
                'maxhp': info.get('maxhp', 0),
                'curhp': info.get('curhp', 0),
                'daysleft': info.get('daysleft', 0),
                'tier': info.get('tier', 0),
                # Flags
                'textlang': info.get('textlang', ''),
                'rpgview': info.get('rpgview', 0),
                'autosave': info.get('autosave', 0),
            }

    def update_slot_stats(self, slot_num, stats):
        """Update the stats for a specific slot in the bookMarkIndex data."""
        bmi = self.datasc.get('bookMarkIndex')
        if not isinstance(bmi, dict):
            return

        key = str(slot_num)
        if key not in bmi or bmi[key] is None:
            return

        info = bmi[key].get('Info')
        if not isinstance(info, dict):
            return

        for field_key, value in stats.items():
            info[field_key] = value

        # Update local cache
        if slot_num in self.slots:
            self.slots[slot_num].update(stats)

    def save_datasc(self):
        """Write datasc.ksd back to disk."""
        write_ksd(self.datasc_path, self.datasc)

    def save_datasu(self):
        """Write datasu.ksd back to disk."""
        write_ksd(self.datasu_path, self.datasu)

    def save_data_anchor(self):
        """Write data_anchor.ksd back to disk."""
        if not HAS_BINARY_KSD or not self.data_anchor_header or not self.data_anchor_root:
            return
        write_binary_ksd(self.data_anchor_path, self.data_anchor_header, self.data_anchor_root)

    def get_data_anchor_json(self):
        """Return data_anchor.ksd content as formatted JSON string."""
        if not self.data_anchor_root:
            return None
        try:
            py_data = tjs_to_python(self.data_anchor_root)
            return json.dumps(py_data, indent=2, ensure_ascii=False, default=str)
        except Exception as e:
            return f"(error converting to JSON: {e})"

    def get_thumbnail_path(self, slot_num):
        """Get the JPEG thumbnail path for a save slot."""
        jpg_path = os.path.join(self.directory, f'data{slot_num}.jpg')
        if os.path.isfile(jpg_path):
            return jpg_path
        return None

    def get_jpeg_path(self, slot_num):
        """Get the JPEG save file path for a slot."""
        return os.path.join(self.directory, f'data{slot_num}.jpg')

    def load_jpeg_slot(self, slot_num):
        """Load and decode the JPEG save for a specific slot.

        Returns (header, root, checksum_ok) or None if the JPEG doesn't exist.
        Caches the result for subsequent edits.
        """
        if slot_num in self.jpeg_cache:
            return self.jpeg_cache[slot_num]

        jpeg_path = self.get_jpeg_path(slot_num)
        if not os.path.isfile(jpeg_path):
            return None

        header, root, checksum_ok = read_jpeg_save(jpeg_path)
        self.jpeg_cache[slot_num] = (header, root, checksum_ok)
        return (header, root, checksum_ok)

    def save_jpeg_slot(self, slot_num):
        """Write the cached JPEG save data back to disk."""
        if slot_num not in self.jpeg_cache:
            raise ValueError(f"No JPEG data cached for slot {slot_num}")

        header, root, _ = self.jpeg_cache[slot_num]
        jpeg_path = self.get_jpeg_path(slot_num)

        if not os.path.isfile(jpeg_path):
            raise FileNotFoundError(f"JPEG save file not found: {jpeg_path}")

        write_jpeg_save(jpeg_path, header, root, template_jpeg_path=jpeg_path)

    def invalidate_jpeg_cache(self, slot_num=None):
        """Clear cached JPEG data. If slot_num given, clear only that slot."""
        if slot_num is not None:
            self.jpeg_cache.pop(slot_num, None)
        else:
            self.jpeg_cache.clear()

    def sync_bookmark_from_jpeg(self, slot_num):
        """Sync bookMarkIndex display values from JPEG save data."""
        if slot_num not in self.jpeg_cache:
            return

        _, root, _ = self.jpeg_cache[slot_num]
        if root.tag != TAG_DICT or 'user' not in root.value:
            return

        user = root.value['user']
        if user.tag != TAG_DICT:
            return

        bookmark_stats = {}
        for jpeg_key, bookmark_key in JPEG_TO_BOOKMARK_MAP.items():
            if jpeg_key in user.value:
                val = user.value[jpeg_key]
                if val.tag == TAG_INT64:
                    bookmark_stats[bookmark_key] = val.value

        if bookmark_stats:
            self.update_slot_stats(slot_num, bookmark_stats)

    def get_jpeg_user_dict(self, slot_num):
        """Get the user dict TJSValue from a cached JPEG save, or None."""
        if slot_num not in self.jpeg_cache:
            return None
        _, root, _ = self.jpeg_cache[slot_num]
        if root.tag != TAG_DICT or 'user' not in root.value:
            return None
        user = root.value['user']
        if user.tag != TAG_DICT:
            return None
        return user

    def get_cg_flags(self):
        """Get all CG unlock flags from datasu."""
        if not self.datasu:
            return {}
        return {k: v for k, v in self.datasu.items() if k.startswith('cg_')}

    def get_bgm_flags(self):
        """Get all BGM unlock flags from datasu."""
        if not self.datasu:
            return {}
        return {k: v for k, v in self.datasu.items() if k.startswith('bgm_')}

    def get_movie_flags(self):
        """Get all movie unlock flags from datasu."""
        if not self.datasu:
            return {}
        return {k: v for k, v in self.datasu.items() if k.startswith('movie_')}

    def get_scene_flags(self):
        """Get text event flags from datasu."""
        if not self.datasu:
            return {}
        return {k: v for k, v in self.datasu.items() if k.startswith('txtev')}


# ─── Backup System ───────────────────────────────────────────────────────────

def create_backup(filepath):
    """Create a timestamped backup of a file."""
    if not os.path.isfile(filepath):
        return None

    backup_dir = os.path.join(os.path.dirname(filepath), 'backups')
    os.makedirs(backup_dir, exist_ok=True)

    basename = os.path.basename(filepath)
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    backup_name = f"{basename}_{timestamp}.bak"
    backup_path = os.path.join(backup_dir, backup_name)

    shutil.copy2(filepath, backup_path)
    return backup_path


def get_backup_files(directory):
    """Return a list of all backup files in the backups subdirectory."""
    backup_dir = os.path.join(directory, 'backups')
    if not os.path.isdir(backup_dir):
        return []
    return [
        os.path.join(backup_dir, f)
        for f in sorted(os.listdir(backup_dir))
        if f.endswith('.bak')
    ]


# ─── Main GUI Application ───────────────────────────────────────────────────

class SaveEditorApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Sickly Days and Summer Traces - Save Editor")

        # Dynamic window sizing based on screen resolution
        screen_w = root.winfo_screenwidth()
        screen_h = root.winfo_screenheight()
        win_w = max(1050, int(screen_w * 0.55))
        win_h = max(750, int(screen_h * 0.75))
        x = (screen_w - win_w) // 2
        y = (screen_h - win_h) // 2
        self.root.geometry(f"{win_w}x{win_h}+{x}+{y}")
        self.root.minsize(950, 700)

        self.save_data = None
        self.current_slot_num = None
        self.stat_vars = {}       # tjs_key → tk.StringVar for JPEG stats
        self.stat_entries = {}    # tjs_key → tk.Entry widget
        self._thumb_image = None
        self._original_stats = {}  # Track original values for change detection

        self._build_ui()
        self._auto_detect_saves()

    # ── UI Construction ──────────────────────────────────────────────────

    def _build_ui(self):
        self.root.configure(bg='#1e1e2e')

        style = ttk.Style()
        style.theme_use('clam')

        # Catppuccin Mocha colors
        bg = '#1e1e2e'
        fg = '#cdd6f4'
        accent = '#89b4fa'
        surface = '#313244'
        surface2 = '#45475a'
        red = '#f38ba8'
        green = '#a6e3a1'
        yellow = '#f9e2af'
        teal = '#94e2d5'

        style.configure('.', background=bg, foreground=fg, fieldbackground=surface)
        style.configure('TFrame', background=bg)
        style.configure('TLabel', background=bg, foreground=fg, font=('Segoe UI', 10))
        style.configure('Header.TLabel', background=bg, foreground=accent,
                        font=('Segoe UI', 14, 'bold'))
        style.configure('SubHeader.TLabel', background=bg, foreground=yellow,
                        font=('Segoe UI', 11, 'bold'))
        style.configure('Stat.TLabel', background=bg, foreground=fg,
                        font=('Segoe UI', 10))
        style.configure('TButton', background=surface2, foreground=fg,
                        font=('Segoe UI', 10), padding=6)
        style.map('TButton',
                  background=[('active', accent), ('pressed', accent)],
                  foreground=[('active', bg), ('pressed', bg)])
        style.configure('Save.TButton', background=green, foreground='#1e1e2e',
                        font=('Segoe UI', 11, 'bold'), padding=8)
        style.map('Save.TButton',
                  background=[('active', teal), ('pressed', teal)])
        style.configure('Danger.TButton', background=red, foreground='#1e1e2e',
                        font=('Segoe UI', 10, 'bold'), padding=6)
        style.configure('TLabelframe', background=bg, foreground=accent)
        style.configure('TLabelframe.Label', background=bg, foreground=accent,
                        font=('Segoe UI', 10, 'bold'))
        style.configure('TNotebook', background=bg)
        style.configure('TNotebook.Tab', background=surface2, foreground=fg,
                        font=('Segoe UI', 10), padding=[10, 4])
        style.map('TNotebook.Tab',
                  background=[('selected', accent)],
                  foreground=[('selected', bg)])

        # Treeview styling
        style.configure('Treeview', background=surface, foreground=fg,
                        fieldbackground=surface, rowheight=28,
                        font=('Segoe UI', 9))
        style.configure('Treeview.Heading', background=surface2, foreground=accent,
                        font=('Segoe UI', 10, 'bold'))
        style.map('Treeview', background=[('selected', accent)],
                  foreground=[('selected', bg)])

        # Separator
        style.configure('TSeparator', background=surface2)

        # ── Top bar ──
        top_frame = ttk.Frame(self.root)
        top_frame.pack(fill=tk.X, padx=10, pady=(10, 5))

        ttk.Label(top_frame, text="Sickly Days - Save Editor",
                  style='Header.TLabel').pack(side=tk.LEFT)

        btn_frame = ttk.Frame(top_frame)
        btn_frame.pack(side=tk.RIGHT)

        ttk.Button(btn_frame, text="Browse Folder...",
                   command=self._browse_folder).pack(side=tk.LEFT, padx=4)
        ttk.Button(btn_frame, text="Refresh",
                   command=self._reload_data).pack(side=tk.LEFT, padx=4)

        # ── Directory label ──
        self.dir_var = tk.StringVar(value="(no directory loaded)")
        dir_label = ttk.Label(self.root, textvariable=self.dir_var,
                              font=('Segoe UI', 8), foreground='#6c7086')
        dir_label.pack(fill=tk.X, padx=12, pady=(0, 5))

        # ── Main content pane ──
        paned = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)

        # LEFT: Save list + thumbnail + unlocks
        left_frame = ttk.Frame(paned)
        paned.add(left_frame, weight=2)

        self._build_left_panel(left_frame)

        # RIGHT: Editor panel with tabs
        right_frame = ttk.Frame(paned)
        paned.add(right_frame, weight=3)

        self._build_right_panel(right_frame)

        # ── Bottom status bar ──
        status_frame = ttk.Frame(self.root)
        status_frame.pack(fill=tk.X, padx=10, pady=(5, 10))

        self.status_var = tk.StringVar(value="Ready")
        ttk.Label(status_frame, textvariable=self.status_var,
                  font=('Segoe UI', 9), foreground='#6c7086').pack(side=tk.LEFT)

    def _build_left_panel(self, parent):
        """Build the left panel: save slot list, thumbnail, unlocks."""

        # Save slot list
        ttk.Label(parent, text="Save Slots",
                  style='SubHeader.TLabel').pack(anchor=tk.W, padx=5, pady=(0, 5))

        tree_frame = ttk.Frame(parent)
        tree_frame.pack(fill=tk.BOTH, expand=True)

        columns = ('slot', 'date', 'hp', 'happy', 'tier', 'days')
        self.tree = ttk.Treeview(tree_frame, columns=columns, show='headings',
                                 selectmode='browse')
        self.tree.heading('slot', text='#')
        self.tree.heading('date', text='Date')
        self.tree.heading('hp', text='HP')
        self.tree.heading('happy', text='Happy')
        self.tree.heading('tier', text='Tier')
        self.tree.heading('days', text='Days')

        self.tree.column('slot', width=40, minwidth=30, anchor=tk.CENTER)
        self.tree.column('date', width=130, minwidth=100)
        self.tree.column('hp', width=60, minwidth=45, anchor=tk.CENTER)
        self.tree.column('happy', width=55, minwidth=40, anchor=tk.CENTER)
        self.tree.column('tier', width=40, minwidth=30, anchor=tk.CENTER)
        self.tree.column('days', width=45, minwidth=35, anchor=tk.CENTER)

        scrollbar = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL,
                                  command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)

        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind('<<TreeviewSelect>>', self._on_slot_select)

        # Thumbnail preview
        thumb_frame = ttk.LabelFrame(parent, text="Thumbnail")
        thumb_frame.pack(fill=tk.X, padx=5, pady=(10, 5))

        self.thumb_label = tk.Label(thumb_frame, bg='#313244', relief=tk.SUNKEN,
                                    bd=1)
        self.thumb_label.pack(padx=10, pady=8)

        # Unlocks section
        unlock_frame = ttk.LabelFrame(parent, text="Gallery Unlocks (datasu.ksd)")
        unlock_frame.pack(fill=tk.X, padx=5, pady=(5, 5))

        self.cg_label_var = tk.StringVar(value="CGs: --")
        self.bgm_label_var = tk.StringVar(value="BGMs: --")
        self.movie_label_var = tk.StringVar(value="Movies: --")

        ttk.Label(unlock_frame, textvariable=self.cg_label_var).pack(
            anchor=tk.W, padx=10, pady=1)
        ttk.Label(unlock_frame, textvariable=self.bgm_label_var).pack(
            anchor=tk.W, padx=10, pady=1)
        ttk.Label(unlock_frame, textvariable=self.movie_label_var).pack(
            anchor=tk.W, padx=10, pady=1)

        ttk.Button(unlock_frame, text="Unlock All CGs / BGMs / Movies",
                   command=self._unlock_all_gallery).pack(padx=10, pady=(5, 8))

        # Backup management
        maint_frame = ttk.LabelFrame(parent, text="Backups")
        maint_frame.pack(fill=tk.X, padx=5, pady=(5, 5))

        self.backup_label_var = tk.StringVar(value="Backups: --")
        ttk.Label(maint_frame, textvariable=self.backup_label_var).pack(
            anchor=tk.W, padx=10, pady=2)

        ttk.Button(maint_frame, text="Delete All Backups",
                   style='Danger.TButton',
                   command=self._delete_all_backups).pack(padx=10, pady=(2, 8))

    def _build_right_panel(self, parent):
        """Build the right panel: action bar + tabbed editor."""

        # Action buttons - fixed at top
        btn_bar = ttk.Frame(parent)
        btn_bar.pack(fill=tk.X, padx=5, pady=(5, 0))

        ttk.Button(btn_bar, text="Apply Changes", style='Save.TButton',
                   command=self._apply_changes).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_bar, text="Revert", command=self._revert).pack(
            side=tk.LEFT, padx=5)
        ttk.Button(btn_bar, text="Max Stats",
                   command=self._max_all_stats).pack(side=tk.LEFT, padx=5)

        ttk.Separator(parent, orient=tk.HORIZONTAL).pack(
            fill=tk.X, padx=5, pady=5)

        # Tabbed notebook
        self.notebook = ttk.Notebook(parent)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)

        # Tab 1: Stats (JPEG save - actual game state)
        self._build_stats_tab()

        # Tab 2: Settings
        self._build_settings_tab()

        # Tab 3: Raw TJS
        self._build_raw_tab()

    def _build_stats_tab(self):
        """Build the stats editing tab (edits actual in-game state from JPEG saves)."""
        outer = ttk.Frame(self.notebook)
        self.notebook.add(outer, text='  Stats  ')

        # Scrollable canvas
        canvas = tk.Canvas(outer, bg='#1e1e2e', highlightthickness=0)
        vsb = ttk.Scrollbar(outer, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)

        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        frame = ttk.Frame(canvas)
        canvas_win = canvas.create_window((0, 0), window=frame, anchor='nw')
        self.stats_frame = frame
        self._stats_canvas = canvas

        def _on_frame_configure(event):
            canvas.configure(scrollregion=canvas.bbox('all'))

        def _on_canvas_configure(event):
            canvas.itemconfig(canvas_win, width=event.width)

        frame.bind('<Configure>', _on_frame_configure)
        canvas.bind('<Configure>', _on_canvas_configure)

        # Mousewheel scrolling
        def _on_mousewheel(event):
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        canvas.bind('<Enter>', lambda e: canvas.bind_all('<MouseWheel>', _on_mousewheel))
        canvas.bind('<Leave>', lambda e: canvas.unbind_all('<MouseWheel>'))

        # ── Slot info header ──
        ttk.Label(frame, text="In-Game Stats (JPEG Save)",
                  style='SubHeader.TLabel').grid(
            row=0, column=0, columnspan=3, sticky=tk.W, padx=10, pady=(5, 2))

        # Last text preview
        ttk.Label(frame, text="Last Text:", style='Stat.TLabel').grid(
            row=1, column=0, sticky=tk.NW, padx=10, pady=2)
        self.last_text_var = tk.StringVar(value="(no save selected)")
        self.last_text_label = ttk.Label(frame, textvariable=self.last_text_var,
                                         wraplength=400, foreground='#94e2d5',
                                         font=('Segoe UI', 9, 'italic'))
        self.last_text_label.grid(row=1, column=1, columnspan=2,
                                  sticky=tk.W, padx=5, pady=2)

        # Date & playtime
        ttk.Label(frame, text="Save Date:", style='Stat.TLabel').grid(
            row=2, column=0, sticky=tk.W, padx=10, pady=2)
        self.date_var = tk.StringVar(value="--")
        ttk.Label(frame, textvariable=self.date_var,
                  foreground='#6c7086').grid(
            row=2, column=1, sticky=tk.W, padx=5, pady=2)

        ttk.Label(frame, text="Play Time:", style='Stat.TLabel').grid(
            row=3, column=0, sticky=tk.W, padx=10, pady=2)
        self.playtime_var = tk.StringVar(value="--")
        ttk.Label(frame, textvariable=self.playtime_var,
                  foreground='#6c7086').grid(
            row=3, column=1, sticky=tk.W, padx=5, pady=2)

        # Slot type (manual/autosave)
        ttk.Label(frame, text="Type:", style='Stat.TLabel').grid(
            row=4, column=0, sticky=tk.W, padx=10, pady=2)
        self.type_var = tk.StringVar(value="--")
        ttk.Label(frame, textvariable=self.type_var,
                  foreground='#6c7086').grid(
            row=4, column=1, sticky=tk.W, padx=5, pady=2)

        # JPEG decode status
        ttk.Label(frame, text="JPEG Status:", style='Stat.TLabel').grid(
            row=5, column=0, sticky=tk.W, padx=10, pady=2)
        self.jpeg_status_var = tk.StringVar(value="--")
        self.jpeg_status_label = ttk.Label(frame,
                                           textvariable=self.jpeg_status_var,
                                           foreground='#a6e3a1')
        self.jpeg_status_label.grid(row=5, column=1, columnspan=2,
                                    sticky=tk.W, padx=5, pady=2)

        ttk.Separator(frame, orient=tk.HORIZONTAL).grid(
            row=6, column=0, columnspan=3, sticky=tk.EW, padx=10, pady=8)

        # ── Editable stats ──
        ttk.Label(frame, text="Character Stats",
                  style='SubHeader.TLabel').grid(
            row=7, column=0, columnspan=3, sticky=tk.W, padx=10, pady=(0, 2))

        note_text = "Editing the actual game state from the JPEG save file."
        ttk.Label(frame, text=note_text,
                  foreground='#6c7086', font=('Segoe UI', 8)).grid(
            row=8, column=0, columnspan=3, sticky=tk.W, padx=12, pady=(0, 5))

        row = 9
        for tjs_key, display_name, desc, min_v, max_v in JPEG_STAT_FIELDS:
            ttk.Label(frame, text=f"{display_name}:", style='Stat.TLabel').grid(
                row=row, column=0, sticky=tk.W, padx=(15, 5), pady=3)

            var = tk.StringVar(value="--")
            self.stat_vars[tjs_key] = var

            entry = tk.Entry(frame, textvariable=var, width=10,
                             font=('Consolas', 11),
                             bg='#313244', fg='#cdd6f4',
                             insertbackground='#cdd6f4',
                             relief=tk.FLAT, highlightthickness=1,
                             highlightcolor='#89b4fa',
                             highlightbackground='#45475a')
            entry.grid(row=row, column=1, sticky=tk.W, padx=5, pady=3)
            self.stat_entries[tjs_key] = entry

            range_text = f"[{min_v}\u2013{max_v}] {desc}"
            ttk.Label(frame, text=range_text, foreground='#6c7086',
                      font=('Segoe UI', 8)).grid(
                row=row, column=2, sticky=tk.W, padx=5, pady=3)

            row += 1

        # Sister condition label (shows name for the current value)
        self.sister_label_var = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.sister_label_var,
                  foreground='#94e2d5', font=('Segoe UI', 9)).grid(
            row=row, column=0, columnspan=3, sticky=tk.W, padx=15, pady=2)
        row += 1

        # HP warning label
        self.hp_warning_var = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.hp_warning_var,
                  foreground='#f38ba8', font=('Segoe UI', 9)).grid(
            row=row, column=0, columnspan=3, sticky=tk.W, padx=15, pady=2)

    def _build_settings_tab(self):
        """Build the game settings editing tab."""
        outer = ttk.Frame(self.notebook)
        self.notebook.add(outer, text='  Settings  ')

        frame = ttk.Frame(outer)
        frame.pack(fill=tk.BOTH, expand=True, anchor=tk.NW)
        self.settings_frame = frame

        ttk.Label(frame, text="Game Settings (datasc.ksd)",
                  style='SubHeader.TLabel').grid(
            row=0, column=0, columnspan=3, sticky=tk.W, padx=10, pady=(5, 8))

        self.setting_vars = {}
        self.setting_entries = {}

        settings_defs = [
            ("PlayerName_en", "Player Name", "English player name", "str"),
            ("fullScreen", "Fullscreen", "1=fullscreen, 0=windowed", "int"),
            ("windowWidth", "Window Width", "Window width in pixels", "int"),
            ("windowHeight", "Window Height", "Window height in pixels", "int"),
            ("autoModeLineWait", "Auto Line Wait", "Auto mode line wait (ms)", "int"),
            ("autoModePageWait", "Auto Page Wait", "Auto mode page wait (ms)", "int"),
            ("allskip", "Skip All", "0=read only, 1=skip all text", "int"),
            ("noeffect", "No Effects", "Disable transition effects", "int"),
            ("EventSkipMode", "Event Skip", "Skip seen events", "int"),
        ]

        row = 1
        for key, display_name, desc, dtype in settings_defs:
            ttk.Label(frame, text=f"{display_name}:", style='Stat.TLabel').grid(
                row=row, column=0, sticky=tk.W, padx=(15, 5), pady=3)

            var = tk.StringVar(value="")
            self.setting_vars[key] = var

            entry = tk.Entry(frame, textvariable=var, width=20,
                             font=('Consolas', 11),
                             bg='#313244', fg='#cdd6f4',
                             insertbackground='#cdd6f4',
                             relief=tk.FLAT, highlightthickness=1,
                             highlightcolor='#89b4fa',
                             highlightbackground='#45475a')
            entry.grid(row=row, column=1, sticky=tk.W, padx=5, pady=3)
            self.setting_entries[key] = entry

            ttk.Label(frame, text=desc, foreground='#6c7086',
                      font=('Segoe UI', 8)).grid(
                row=row, column=2, sticky=tk.W, padx=5, pady=3)

            row += 1

        # Settings action buttons
        row += 1
        settings_btn_frame = ttk.Frame(frame)
        settings_btn_frame.grid(row=row, column=0, columnspan=3, sticky=tk.W,
                                padx=10, pady=10)

        ttk.Button(settings_btn_frame, text="Apply Settings", style='Save.TButton',
                   command=self._apply_settings).pack(side=tk.LEFT, padx=5)
        ttk.Button(settings_btn_frame, text="Revert Settings",
                   command=self._revert_settings).pack(side=tk.LEFT, padx=5)

    def _build_raw_tab(self):
        """Build the raw TJS text view tab."""
        outer = ttk.Frame(self.notebook)
        self.notebook.add(outer, text='  Raw TJS  ')

        # Dropdown to select which file
        top = ttk.Frame(outer)
        top.pack(fill=tk.X, padx=5, pady=5)

        ttk.Label(top, text="File:").pack(side=tk.LEFT, padx=5)
        self.raw_file_var = tk.StringVar(value="datasc.ksd")
        raw_files = ["datasc.ksd", "datasu.ksd"]
        if HAS_BINARY_KSD:
            raw_files.extend(["data_anchor.ksd", "JPEG Save (current slot)"])
        combo = ttk.Combobox(top, textvariable=self.raw_file_var,
                             values=raw_files,
                             state='readonly', width=25)
        combo.pack(side=tk.LEFT, padx=5)
        combo.bind('<<ComboboxSelected>>', self._on_raw_file_change)

        ttk.Button(top, text="Refresh", command=self._refresh_raw_view).pack(
            side=tk.LEFT, padx=10)

        # Text widget
        text_frame = ttk.Frame(outer)
        text_frame.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)

        self.raw_text = tk.Text(text_frame, bg='#313244', fg='#cdd6f4',
                                font=('Consolas', 10), wrap=tk.NONE,
                                insertbackground='#cdd6f4', state='disabled')
        scroll_y = ttk.Scrollbar(text_frame, orient=tk.VERTICAL,
                                 command=self.raw_text.yview)
        scroll_x = ttk.Scrollbar(text_frame, orient=tk.HORIZONTAL,
                                 command=self.raw_text.xview)
        self.raw_text.configure(yscrollcommand=scroll_y.set,
                                xscrollcommand=scroll_x.set)

        scroll_y.pack(side=tk.RIGHT, fill=tk.Y)
        scroll_x.pack(side=tk.BOTTOM, fill=tk.X)
        self.raw_text.pack(fill=tk.BOTH, expand=True)

    # ── Directory & Data Loading ─────────────────────────────────────────

    def _auto_detect_saves(self):
        """Try to auto-detect save directories on startup."""
        candidates = find_save_directories()

        if len(candidates) == 1:
            self._load_directory(candidates[0][0])
        elif len(candidates) > 1:
            # Show selection dialog
            self.root.after(300, lambda: self._show_directory_selection(candidates))
        else:
            self.root.after(300, self._show_directory_prompt)

    def _show_directory_selection(self, candidates):
        """Show a dialog to select from multiple detected save directories."""
        dialog = tk.Toplevel(self.root)
        dialog.title("Select Save Directory")
        dialog.geometry("500x300")
        dialog.configure(bg='#1e1e2e')
        dialog.transient(self.root)
        dialog.grab_set()

        ttk.Label(dialog, text="Multiple save directories detected:",
                  style='SubHeader.TLabel').pack(padx=10, pady=(10, 5))

        listbox = tk.Listbox(dialog, bg='#313244', fg='#cdd6f4',
                             font=('Consolas', 10), selectmode=tk.SINGLE,
                             highlightthickness=0)
        for path, label in candidates:
            listbox.insert(tk.END, f"{label}: {path}")
        listbox.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)

        if candidates:
            listbox.selection_set(0)

        def on_select():
            sel = listbox.curselection()
            if sel:
                path = candidates[sel[0]][0]
                dialog.destroy()
                self._load_directory(path)

        btn_frame = ttk.Frame(dialog)
        btn_frame.pack(fill=tk.X, padx=10, pady=10)

        ttk.Button(btn_frame, text="Select", style='Save.TButton',
                   command=on_select).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_frame, text="Browse...",
                   command=lambda: [dialog.destroy(), self._browse_folder()]
                   ).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_frame, text="Cancel",
                   command=dialog.destroy).pack(side=tk.RIGHT, padx=5)

    def _show_directory_prompt(self):
        """Prompt user to locate save directory."""
        result = messagebox.askokcancel(
            "Save Directory Not Found",
            "Could not auto-detect the save directory.\n\n"
            "The save data is typically located in:\n"
            "  <Steam>\\userdata\\<ID>\\<GameID>\\remote\\\n"
            "  or inside the game folder under 0\\Remote\\\n\n"
            "Look for a folder containing 'datasc.ksd'.\n\n"
            "Click OK to browse for your save folder."
        )
        if result:
            self._browse_folder()

    def _browse_folder(self):
        initial = ""
        if self.save_data:
            initial = self.save_data.directory
        path = filedialog.askdirectory(initialdir=initial,
                                       title="Select Save Directory (contains datasc.ksd)")
        if path:
            # Verify it contains datasc.ksd
            if os.path.isfile(os.path.join(path, 'datasc.ksd')):
                self._load_directory(path)
            else:
                messagebox.showerror(
                    "Invalid Directory",
                    f"No datasc.ksd found in:\n{path}\n\n"
                    "Please select the folder that contains the save files."
                )

    def _load_directory(self, directory):
        """Load save data from a directory."""
        try:
            self.save_data = SaveData(directory)
            self.save_data.load()
        except Exception as e:
            messagebox.showerror("Load Error", f"Failed to load save data:\n{e}")
            self.save_data = None
            return

        self.dir_var.set(directory)
        self.current_slot_num = None
        self._clear_editor()
        self._populate_slot_list()
        self._update_unlock_counts()
        self._update_backup_count()
        self._populate_settings()
        self._refresh_raw_view()

        anchor_status = ""
        if self.save_data.data_anchor_root:
            cs = "OK" if self.save_data.data_anchor_ok else "BAD CHECKSUM"
            anchor_status = f" | data_anchor.ksd loaded ({cs})"

        jpeg_count = sum(
            1 for s in self.save_data.slots
            if os.path.isfile(self.save_data.get_jpeg_path(s))
        )
        self.status_var.set(
            f"Loaded {len(self.save_data.slots)} save slots "
            f"({jpeg_count} JPEG saves) from {directory}"
            f"{anchor_status}"
        )

    def _reload_data(self):
        """Reload from the current directory."""
        if self.save_data:
            self.save_data.invalidate_jpeg_cache()
            self._load_directory(self.save_data.directory)

    def _clear_editor(self):
        """Reset all editor fields to defaults."""
        self.last_text_var.set("(no save selected)")
        self.date_var.set("--")
        self.playtime_var.set("--")
        self.type_var.set("--")
        self.jpeg_status_var.set("--")
        self.jpeg_status_label.configure(foreground='#6c7086')
        self.sister_label_var.set("")
        self.hp_warning_var.set("")
        self._original_stats.clear()
        for tjs_key, _, _, _, _ in JPEG_STAT_FIELDS:
            if tjs_key in self.stat_vars:
                self.stat_vars[tjs_key].set("--")
            if tjs_key in self.stat_entries:
                self.stat_entries[tjs_key].configure(state='normal')

    # ── Slot List ────────────────────────────────────────────────────────

    def _populate_slot_list(self):
        """Fill the treeview with save slot data."""
        self.tree.delete(*self.tree.get_children())

        if not self.save_data:
            return

        for slot_num in sorted(self.save_data.slots.keys()):
            slot = self.save_data.slots[slot_num]

            # Determine slot type label
            is_auto = slot.get('autosave', 0)
            slot_label = f"A{slot_num}" if is_auto else str(slot_num)

            hp_str = f"{slot['curhp']}/{slot['maxhp']}" if slot.get('maxhp') else "--"

            self.tree.insert('', tk.END, iid=str(slot_num),
                             values=(
                                 slot_label,
                                 slot.get('date', ''),
                                 hp_str,
                                 slot.get('happiness', 0),
                                 slot.get('tier', '--'),
                                 slot.get('daysleft', '--'),
                             ))

    # ── Slot Selection ───────────────────────────────────────────────────

    def _on_slot_select(self, event):
        """Handle save slot selection."""
        sel = self.tree.selection()
        if not sel:
            return

        slot_num = int(sel[0])

        # Check for unsaved stat changes
        if self.current_slot_num is not None and self._has_stat_changes():
            if not messagebox.askyesno("Unsaved Changes",
                                       f"Slot {self.current_slot_num} has unsaved "
                                       f"stat changes. Discard?"):
                self.tree.selection_set(str(self.current_slot_num))
                return

        self.current_slot_num = slot_num
        self._populate_editor()

    def _populate_editor(self):
        """Fill editor fields with the current slot's data from JPEG save."""
        if not self.save_data or self.current_slot_num is None:
            return

        slot = self.save_data.slots.get(self.current_slot_num)
        if not slot:
            return

        # Last text
        last_text = slot.get('last_text', '')
        self.last_text_var.set(last_text if last_text else "(empty)")

        # Date
        self.date_var.set(slot.get('date', '--'))

        # Playtime (convert ms to readable format)
        pt_ms = slot.get('playtime', 0)
        if isinstance(pt_ms, int) and pt_ms > 0:
            total_sec = pt_ms // 1000
            hours = total_sec // 3600
            minutes = (total_sec % 3600) // 60
            seconds = total_sec % 60
            self.playtime_var.set(f"{hours}h {minutes}m {seconds}s")
        else:
            self.playtime_var.set("--")

        # Type
        is_auto = slot.get('autosave', 0)
        self.type_var.set("Auto Save" if is_auto else "Manual Save")

        # Load JPEG save data
        if not HAS_BINARY_KSD:
            self.jpeg_status_var.set("binary_ksd_decoder not available")
            self.jpeg_status_label.configure(foreground='#f38ba8')
            for tjs_key, _, _, _, _ in JPEG_STAT_FIELDS:
                self.stat_vars[tjs_key].set("N/A")
                self.stat_entries[tjs_key].configure(state='disabled')
            self.status_var.set(f"Slot {self.current_slot_num} - JPEG decode unavailable")
            return

        try:
            result = self.save_data.load_jpeg_slot(self.current_slot_num)
        except Exception as e:
            self.jpeg_status_var.set(f"Decode error: {e}")
            self.jpeg_status_label.configure(foreground='#f38ba8')
            for tjs_key, _, _, _, _ in JPEG_STAT_FIELDS:
                self.stat_vars[tjs_key].set("N/A")
                self.stat_entries[tjs_key].configure(state='disabled')
            self.status_var.set(f"Slot {self.current_slot_num} - JPEG decode failed")
            return

        if result is None:
            jpeg_path = self.save_data.get_jpeg_path(self.current_slot_num)
            self.jpeg_status_var.set(f"No JPEG file: {os.path.basename(jpeg_path)}")
            self.jpeg_status_label.configure(foreground='#f38ba8')
            for tjs_key, _, _, _, _ in JPEG_STAT_FIELDS:
                self.stat_vars[tjs_key].set("N/A")
                self.stat_entries[tjs_key].configure(state='disabled')
            self.status_var.set(f"Slot {self.current_slot_num} - no JPEG save file")
            return

        header, root, checksum_ok = result
        cs_str = "checksum OK" if checksum_ok else "CHECKSUM FAILED"
        self.jpeg_status_var.set(
            f"Decoded (seed=0x{header.seed:08x}, {cs_str})")
        self.jpeg_status_label.configure(
            foreground='#a6e3a1' if checksum_ok else '#f38ba8')

        # Get user dict
        user = self.save_data.get_jpeg_user_dict(self.current_slot_num)

        # Populate stat fields
        self._original_stats.clear()
        for tjs_key, _, _, _, _ in JPEG_STAT_FIELDS:
            entry = self.stat_entries[tjs_key]
            entry.configure(state='normal')

            if user is not None and tjs_key in user.value:
                val_obj = user.value[tjs_key]
                if val_obj.tag == TAG_INT64:
                    val = val_obj.value
                elif val_obj.tag == TAG_DOUBLE:
                    val = int(val_obj.value)
                else:
                    val = 0
                self.stat_vars[tjs_key].set(str(val))
                self._original_stats[tjs_key] = val
            else:
                # Key not present in this save
                self.stat_vars[tjs_key].set("N/A")
                entry.configure(state='disabled')
                self._original_stats[tjs_key] = None

        # Update sister condition label and HP warning
        self._update_sister_label()
        self._check_hp_warning()

        # Thumbnail
        self._load_thumbnail()

        self.status_var.set(f"Editing Slot {self.current_slot_num} (JPEG save)")

    def _update_sister_label(self):
        """Update the sister condition display label."""
        try:
            val = int(self.stat_vars.get("\u59b9\u4f53\u8abf", tk.StringVar()).get())
            label = SISTER_CONDITION_LABELS.get(val, f"Unknown ({val})")
            self.sister_label_var.set(f"  \u2192 {label}")
        except (ValueError, TypeError):
            self.sister_label_var.set("")

    def _check_hp_warning(self):
        """Show warning if Current HP > Max HP."""
        try:
            curhp = int(self.stat_vars["\u73fe\u5728\uff28\uff30"].get())
            maxhp = int(self.stat_vars["\u6700\u5927\uff28\uff30"].get())
            if curhp > maxhp:
                self.hp_warning_var.set(
                    f"Warning: Current HP ({curhp}) exceeds Max HP ({maxhp})")
            else:
                self.hp_warning_var.set("")
        except (ValueError, KeyError):
            self.hp_warning_var.set("")

    def _has_stat_changes(self):
        """Check if any stat values have been modified from their original values."""
        for tjs_key, _, _, _, _ in JPEG_STAT_FIELDS:
            orig = self._original_stats.get(tjs_key)
            if orig is None:
                continue  # Skip fields that weren't loaded
            try:
                current = int(self.stat_vars[tjs_key].get())
            except (ValueError, KeyError):
                return True  # Invalid or missing value counts as a change
            if current != orig:
                return True
        return False

    def _load_thumbnail(self):
        """Load and display the save slot thumbnail."""
        if not self.save_data or self.current_slot_num is None:
            self.thumb_label.configure(image='', text="No save selected",
                                       fg='#6c7086')
            return

        jpg_path = self.save_data.get_thumbnail_path(self.current_slot_num)
        if not jpg_path:
            self.thumb_label.configure(image='', text="No thumbnail",
                                       fg='#6c7086')
            return

        try:
            try:
                from PIL import Image, ImageTk
                img = Image.open(jpg_path)
                # Scale up 2x for visibility (original is 253x142)
                new_size = (img.width * 2, img.height * 2)
                img = img.resize(new_size, Image.LANCZOS)
                self._thumb_image = ImageTk.PhotoImage(img)
                self.thumb_label.configure(image=self._thumb_image, text='',
                                           width=new_size[0], height=new_size[1])
            except ImportError:
                self.thumb_label.configure(
                    image='', width=0, height=0,
                    text=f"Thumbnail: {os.path.basename(jpg_path)}\n"
                         f"(install Pillow for preview)",
                    fg='#6c7086')
        except Exception as e:
            self.thumb_label.configure(image='', width=0, height=0,
                                       text=f"Error: {e}", fg='#f38ba8')

    # ── Settings ─────────────────────────────────────────────────────────

    def _populate_settings(self):
        """Fill settings fields from datasc."""
        if not self.save_data or not self.save_data.datasc:
            return

        for key, var in self.setting_vars.items():
            val = self.save_data.datasc.get(key)
            if val is None:
                var.set("void")
            elif isinstance(val, TjsFloat):
                var.set(str(int(val.value)))
            else:
                var.set(str(val))

    def _apply_settings(self):
        """Apply edited settings to datasc and save."""
        if not self.save_data:
            messagebox.showwarning("No Data", "No save data loaded.")
            return

        # Update settings in the data structure
        for key, var in self.setting_vars.items():
            val_str = var.get()
            if val_str == "void":
                self.save_data.datasc[key] = None
            else:
                # Try to preserve original type
                original = self.save_data.datasc.get(key)
                if isinstance(original, int):
                    try:
                        self.save_data.datasc[key] = int(val_str)
                    except ValueError:
                        self.save_data.datasc[key] = val_str
                elif isinstance(original, TjsFloat):
                    try:
                        int_val = int(val_str)
                        # Keep as regular int if it was a float
                        self.save_data.datasc[key] = int_val
                    except ValueError:
                        pass
                else:
                    self.save_data.datasc[key] = val_str

        # Backup and save
        try:
            create_backup(self.save_data.datasc_path)
            self.save_data.save_datasc()
            self._update_backup_count()
            self.status_var.set("Settings saved successfully!")
            messagebox.showinfo("Success", "Settings saved to datasc.ksd!")
        except Exception as e:
            messagebox.showerror("Save Failed", f"Could not save settings:\n{e}")

    def _revert_settings(self):
        """Revert settings to loaded values."""
        self._populate_settings()
        self.status_var.set("Settings reverted")

    # ── Stat Editing Actions ─────────────────────────────────────────────

    def _apply_changes(self):
        """Validate and write stat changes to the JPEG save file."""
        if not self.save_data or self.current_slot_num is None:
            messagebox.showwarning("No Save Selected",
                                   "Please select a save slot first.")
            return

        if not HAS_BINARY_KSD:
            messagebox.showerror("Not Available",
                                 "binary_ksd_decoder is required to edit JPEG saves.")
            return

        user = self.save_data.get_jpeg_user_dict(self.current_slot_num)
        if user is None:
            messagebox.showerror("No JPEG Data",
                                 f"No JPEG save data loaded for slot "
                                 f"{self.current_slot_num}.")
            return

        # Validate stats
        new_values = {}
        for tjs_key, display_name, desc, min_v, max_v in JPEG_STAT_FIELDS:
            # Skip fields that aren't present in this save
            if self._original_stats.get(tjs_key) is None:
                continue

            raw = self.stat_vars[tjs_key].get()
            if raw == "N/A":
                continue

            try:
                val = int(raw)
            except ValueError:
                messagebox.showerror("Invalid Value",
                                     f"{display_name}: must be an integer.")
                self.stat_entries[tjs_key].focus_set()
                return

            if val < min_v or val > max_v:
                messagebox.showerror("Out of Range",
                                     f"{display_name}: must be between "
                                     f"{min_v} and {max_v}.")
                self.stat_entries[tjs_key].focus_set()
                return

            new_values[tjs_key] = val

        # Dynamic validation: Current HP <= Max HP
        curhp_key = "\u73fe\u5728\uff28\uff30"
        maxhp_key = "\u6700\u5927\uff28\uff30"
        if curhp_key in new_values and maxhp_key in new_values:
            if new_values[curhp_key] > new_values[maxhp_key]:
                if not messagebox.askyesno(
                        "HP Warning",
                        f"Current HP ({new_values[curhp_key]}) exceeds "
                        f"Max HP ({new_values[maxhp_key]}).\n"
                        f"The game caps Current HP at Max HP.\n\n"
                        f"Save anyway?"):
                    return

        # Apply values to the TJSValue tree
        for tjs_key, val in new_values.items():
            if tjs_key in user.value:
                user.value[tjs_key].value = val

        # Backup JPEG and write
        try:
            jpeg_path = self.save_data.get_jpeg_path(self.current_slot_num)
            create_backup(jpeg_path)
            self.save_data.save_jpeg_slot(self.current_slot_num)
        except Exception as e:
            messagebox.showerror("Save Failed",
                                 f"Could not write JPEG save:\n{e}")
            return

        # Sync bookMarkIndex display metadata and save datasc.ksd
        try:
            self.save_data.sync_bookmark_from_jpeg(self.current_slot_num)
            create_backup(self.save_data.datasc_path)
            self.save_data.save_datasc()
        except Exception as e:
            # JPEG was saved successfully, just the bookmark sync failed
            messagebox.showwarning("Partial Success",
                                   f"JPEG save updated, but bookMarkIndex sync "
                                   f"failed:\n{e}\n\n"
                                   f"The in-game state will be correct, but the "
                                   f"save/load menu display may not match.")

        self._update_backup_count()

        # Update original stats tracker
        for tjs_key, val in new_values.items():
            self._original_stats[tjs_key] = val

        # Update treeview display
        slot = self.save_data.slots[self.current_slot_num]
        is_auto = slot.get('autosave', 0)
        slot_label = f"A{self.current_slot_num}" if is_auto else str(self.current_slot_num)
        curhp = slot.get('curhp', 0)
        maxhp = slot.get('maxhp', 0)
        hp_str = f"{curhp}/{maxhp}" if maxhp else "--"

        self.tree.item(str(self.current_slot_num), values=(
            slot_label,
            slot.get('date', ''),
            hp_str,
            slot.get('happiness', 0),
            slot.get('tier', '--'),
            slot.get('daysleft', '--'),
        ))

        # Invalidate JPEG cache so re-selecting slot will re-read from disk
        self.save_data.invalidate_jpeg_cache(self.current_slot_num)

        self._update_sister_label()
        self._check_hp_warning()
        self._refresh_raw_view()
        self.status_var.set(
            f"Saved changes to Slot {self.current_slot_num} "
            f"(JPEG + bookMarkIndex)")
        messagebox.showinfo("Success",
                            f"Slot {self.current_slot_num} updated!\n\n"
                            f"JPEG save file and bookMarkIndex both updated.\n"
                            f"Backups created in backups/ folder.")

    def _revert(self):
        """Revert stat changes for the current slot by re-reading from cache."""
        if self.current_slot_num is not None:
            # Invalidate cache to force re-read from disk
            if self.save_data:
                self.save_data.invalidate_jpeg_cache(self.current_slot_num)
            self._populate_editor()
            self.status_var.set(f"Reverted Slot {self.current_slot_num}")

    def _max_all_stats(self):
        """Set all stats to their maximum game-valid values."""
        if self.current_slot_num is None:
            messagebox.showwarning("No Save Selected",
                                   "Please select a save slot first.")
            return

        if not HAS_BINARY_KSD:
            messagebox.showerror("Not Available",
                                 "binary_ksd_decoder is required.")
            return

        user = self.save_data.get_jpeg_user_dict(self.current_slot_num) if self.save_data else None
        if user is None:
            messagebox.showwarning("No JPEG Data",
                                   "No JPEG save data loaded for this slot.")
            return

        # Game-accurate max values from default.tjs RPGMaxValues
        presets = {
            "\u5e78\u798f\u5ea6":       400,   # Happiness max
            "\u6700\u5927\uff28\uff30": 500,   # Max HP max
            "\u73fe\u5728\uff28\uff30": 500,   # Current HP = Max HP
            "tier":                     4,     # Max tier
            "\u6b8b\u308a\u65e5\u6570": 14,    # Max days (tier 3/4)
            "\u30bf\u30fc\u30f3\u6570": 14,    # Max turns
            "\u5ef6\u671f\u53ef\u80fd\u6570": 3, # Max postponements
            "\u5ef6\u671f\u5b9f\u884c\u6570": 0, # No postponements used
            "\u59b9\u4f53\u8abf":       3,     # Happy (上機嫌)
            "\u5148\u751f\u9854":       0,     # Default teacher face
        }

        for tjs_key, val in presets.items():
            if tjs_key in self.stat_vars:
                # Only set if the field is editable (key exists in save)
                if self._original_stats.get(tjs_key) is not None:
                    self.stat_vars[tjs_key].set(str(val))

        self._update_sister_label()
        self.hp_warning_var.set("")
        self.status_var.set("Stats maxed - click 'Apply Changes' to save")

    # ── Gallery Unlocks ──────────────────────────────────────────────────

    def _update_unlock_counts(self):
        """Update the gallery unlock count labels."""
        if not self.save_data:
            return

        cgs = self.save_data.get_cg_flags()
        bgms = self.save_data.get_bgm_flags()
        movies = self.save_data.get_movie_flags()

        self.cg_label_var.set(f"CGs: {len(cgs)} unlocked")
        self.bgm_label_var.set(f"BGMs: {len(bgms)} unlocked")
        self.movie_label_var.set(f"Movies: {len(movies)} unlocked")

    def _unlock_all_gallery(self):
        """Unlock all CG/BGM/Movie entries by reading known flags from old saves."""
        if not self.save_data:
            messagebox.showerror("Error", "No save data loaded.")
            return

        if not messagebox.askyesno(
                "Unlock All Gallery",
                "This will add all known CG, BGM, and movie unlock flags "
                "to datasu.ksd.\n\n"
                "A backup will be created. Continue?"):
            return

        # Known CG flags from the fully-completed save
        known_cgs = [
            "cg_TITLE_BG", "cg_HS_LOGO", "cg_BRANDLOGO", "cg_WHITE",
            "cg_LAY_BLACK", "cg_TUTORIAL01", "cg_TUTORIAL02", "cg_TUTORIAL03",
            "cg__CLIPI_3LINE_U", "cg__CLIPI_3LINE_D",
            # Backgrounds
            "cg_BG01_01", "cg_BG01_02", "cg_BG01_03",
            "cg_BG02_\u663c", "cg_BG02_\u663c_\u30ac\u30e9\u30b9\u6238",
            "cg_BG02_\u591c_\u70b9\u706f", "cg_BG02_\u591c_\u6d88\u706f",
            "cg_BG03_\u663c",
            "cg_BG04_\u663c", "cg_BG04_\u5915_\u969c\u5b50", "cg_BG04_\u591c_\u70b9\u706f",
            "cg_BG05_\u663c",
            "cg_BG06_\u663c", "cg_BG06_\u5915",
            "cg_BG07_\u663c",
            # Characters
            "cg_\u3042\u3059\u307f.STAND", "cg_\u5148\u751f.STAND",
            # Events
            "cg_EVA01_01", "cg_EVA01_02", "cg_EVA01_03", "cg_EVA01_04", "cg_EVA01_05",
            "cg_EVA01A_02", "cg_EVA01A_03", "cg_EVA01A_05",
            "cg_EVA02A_01", "cg_EVA02A_02", "cg_EVA02A_03", "cg_EVA02A_04",
            "cg_EVA02A_05", "cg_EVA02A_06", "cg_EVA02A_07", "cg_EVA02A_08",
            "cg_EVA02A_09", "cg_EVA02A_10", "cg_EVA02A_12", "cg_EVA02A_15",
            "cg_EVA02X_24", "cg_EVA02X_25",
            "cg_EVA02SX30E", "cg_EVA02SX30G",
            "cg_EVA03_01", "cg_EVA03_02", "cg_EVA03_03", "cg_EVA03_04", "cg_EVA03_05",
            "cg_EVA07A_01", "cg_EVA07A_02", "cg_EVA07A_03", "cg_EVA07A_04",
            "cg_EVA07A_05", "cg_EVA07A_06", "cg_EVA07A_07", "cg_EVA07A_08",
            "cg_EVA07A_09", "cg_EVA07A_10", "cg_EVA07A_11", "cg_EVA07A_12",
        ]

        known_bgms = [
            "bgm_BGM01", "bgm_BGM02", "bgm_BGM05", "bgm_BGM07",
            "bgm_BGM08", "bgm_BGM09", "bgm_BGM10", "bgm_BGM11",
            "bgm_BGM12", "bgm_BGM13",
        ]

        known_movies = [
            "movie_opmovie_en", "movie_opmovie_cn", "movie_open",
        ]

        # Add all known flags
        added = 0
        for flag in known_cgs + known_bgms + known_movies:
            if flag not in self.save_data.datasu:
                self.save_data.datasu[flag] = 1
                added += 1

        # Backup and save
        try:
            create_backup(self.save_data.datasu_path)
            self.save_data.save_datasu()
            self._update_unlock_counts()
            self._update_backup_count()
            self._refresh_raw_view()
            self.status_var.set(f"Unlocked all gallery entries! ({added} new flags added)")
            messagebox.showinfo("Done",
                                f"Gallery unlocked!\n"
                                f"{added} new flags added.\n"
                                "Backup created in backups/ folder.")
        except Exception as e:
            messagebox.showerror("Save Failed", f"Could not save:\n{e}")

    # ── Backup Management ────────────────────────────────────────────────

    def _update_backup_count(self):
        """Update the backup count label."""
        if not self.save_data:
            self.backup_label_var.set("Backups: --")
            return
        backups = get_backup_files(self.save_data.directory)
        self.backup_label_var.set(f"Backups: {len(backups)} file(s)")

    def _delete_all_backups(self):
        """Delete all backup files."""
        if not self.save_data:
            return

        backups = get_backup_files(self.save_data.directory)
        if not backups:
            messagebox.showinfo("No Backups", "There are no backup files to delete.")
            return

        if not messagebox.askyesno(
                "Delete All Backups",
                f"This will permanently delete {len(backups)} backup file(s).\n\n"
                "This cannot be undone. Continue?"):
            return

        deleted = 0
        for path in backups:
            try:
                os.remove(path)
                deleted += 1
            except Exception:
                pass

        # Remove backup dir if empty
        backup_dir = os.path.join(self.save_data.directory, 'backups')
        try:
            if os.path.isdir(backup_dir) and not os.listdir(backup_dir):
                os.rmdir(backup_dir)
        except Exception:
            pass

        self._update_backup_count()
        self.status_var.set(f"Deleted {deleted} backup file(s)")

    # ── Raw TJS View ─────────────────────────────────────────────────────

    def _on_raw_file_change(self, event=None):
        self._refresh_raw_view()

    def _refresh_raw_view(self):
        """Refresh the raw TJS text display."""
        self.raw_text.configure(state='normal')
        self.raw_text.delete('1.0', tk.END)

        if not self.save_data:
            self.raw_text.insert('1.0', "(no save data loaded)")
            self.raw_text.configure(state='disabled')
            return

        which = self.raw_file_var.get()
        if which == "datasc.ksd" and self.save_data.datasc:
            text = serialize_tjs(self.save_data.datasc)
        elif which == "datasu.ksd" and self.save_data.datasu:
            text = serialize_tjs(self.save_data.datasu)
        elif which == "data_anchor.ksd":
            anchor_json = self.save_data.get_data_anchor_json()
            if anchor_json:
                header = self.save_data.data_anchor_header
                checksum = "OK" if self.save_data.data_anchor_ok else "FAILED"
                text = (f"// data_anchor.ksd (binary KSD)\n"
                        f"// Seed: 0x{header.seed:08x}  "
                        f"Checksum: {checksum}\n"
                        f"// Source: {self.save_data.data_anchor_path}\n\n"
                        f"{anchor_json}")
            else:
                text = ("(data_anchor.ksd not loaded)\n\n"
                        f"Expected at: {self.save_data.data_anchor_path}\n"
                        + ("" if HAS_BINARY_KSD else
                           "\nNote: binary_ksd_decoder.py or lz4 package not available."))
        elif which == "JPEG Save (current slot)":
            text = self._get_jpeg_raw_text()
        else:
            text = "(file not loaded)"

        self.raw_text.insert('1.0', text)
        self.raw_text.configure(state='disabled')

    def _get_jpeg_raw_text(self):
        """Get formatted JSON text of the current JPEG save's user dict."""
        if self.current_slot_num is None:
            return "(no save slot selected)"

        if not HAS_BINARY_KSD:
            return "(binary_ksd_decoder not available)"

        try:
            result = self.save_data.load_jpeg_slot(self.current_slot_num)
        except Exception as e:
            return f"(error decoding JPEG save: {e})"

        if result is None:
            return f"(no JPEG file for slot {self.current_slot_num})"

        header, root, checksum_ok = result
        cs_str = "OK" if checksum_ok else "FAILED"

        try:
            py_data = tjs_to_python(root)
            json_str = json.dumps(py_data, indent=2, ensure_ascii=False, default=str)
        except Exception as e:
            json_str = f"(error converting to JSON: {e})"

        return (f"// JPEG Save: data{self.current_slot_num}.jpg (binary KSD)\n"
                f"// Seed: 0x{header.seed:08x}  Checksum: {cs_str}\n"
                f"// Title: {header.title}\n\n"
                f"{json_str}")


# ─── Entry Point ─────────────────────────────────────────────────────────────

def main():
    # Enable DPI awareness for sharp rendering on high-DPI displays
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    root = tk.Tk()

    try:
        root.iconbitmap(default='')
    except Exception:
        pass

    app = SaveEditorApp(root)
    root.mainloop()


if __name__ == '__main__':
    main()

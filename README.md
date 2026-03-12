# Sickly Days Save Editor

A save editor for **Sickly Days and Summer Traces** (病める日々と夏の跡), a Kirikiri Z engine visual novel.

Edit your in-game stats — happiness, HP, tier, and more — directly from your save files.

## Features

- Edits the **actual in-game state** embedded inside JPEG save files
- 10 editable stats with validated bounds (no invalid values)
- Automatic save folder detection (Steam userdata)
- Thumbnail preview of save slots
- Automatic backups before every write
- Syncs display metadata so the save/load menu matches your edits
- Raw TJS viewer for inspecting decoded save data

## Download

A portable Windows build is available on the **Releases** page of this repository. No installation required — just extract and run.

## Running from Source

Requires **Python 3.10+**.

```bash
pip install lz4 Pillow
python save_editor.py
```

Both `save_editor.py` and `binary_ksd_decoder.py` must be in the same directory.

| Dependency | Purpose | Required? |
|------------|---------|-----------|
| `lz4` | LZ4 block compression for binary KSD | Yes |
| `Pillow` | Thumbnail preview in the GUI | Optional (graceful fallback) |
| `tkinter` | GUI framework | Included with Python |

## Finding Your Save Files

Save files are stored in your Steam userdata folder. The typical path is:

```
C:\Program Files (x86)\Steam\userdata\<your-steam-id>\<app-id>\remote\
```

Look for files named `data0.jpg` through `data16.jpg`. These are your save slots — the thumbnail images you see in the game's save/load menu, with the actual game state embedded inside them.

The editor will attempt to auto-detect this folder on launch.

## Usage

1. Launch the editor
2. Select your save folder (or let it auto-detect)
3. Pick a save slot from the list
4. Edit the stats you want to change
5. Click **Apply** to save your changes
6. Launch the game and load that save slot

> **Important:** Close the game before editing saves. Changes only take effect when you load the save after editing.

## Editable Stats

| Stat | Japanese | Range | Description |
|------|----------|-------|-------------|
| Happiness | 幸福度 | 0–400 | Affects ending branch |
| Max HP | 最大ＨＰ | 1–500 | Determines tier progression |
| Current HP | 現在ＨＰ | 0–Max HP | Current health (capped at Max HP) |
| Tier | tier | 0–4 | Story progression tier |
| Days Remaining | 残り日数 | 1–14 | Days left in current cycle |
| Turn Count | ターン数 | 1–14 | Current turn number |
| Postpone Available | 延期可能数 | 0–3 | Postponements you can use |
| Postpone Used | 延期実行数 | 0–3 | Postponements already used |
| Sister Condition | 妹体調 | 0–4 | 0=Sick, 1=Tired, 2=Normal, 3=Happy, 4=Aroused (tier 2+) |
| Teacher Face | 先生顔 | 0–7 | Teacher expression variant |

## Ending Conditions

| Ending | Requirements |
|--------|-------------|
| Normal End | Happiness < 300 |
| Good End | Happiness ≥ 300 **and** Max HP < 400 |
| True End | Happiness ≥ 300 **and** Max HP ≥ 400 |

## Backups

The editor automatically creates backups before writing any changes. Backups are stored in a `backups` subfolder next to your save files. Both the JPEG save and the display metadata file (`datasc.ksd`) are backed up.

Use the **Delete All Backups** button in the editor to clean them up when you no longer need them.

## Troubleshooting

**Antivirus flags the exe:**
PyInstaller-built executables are sometimes flagged as false positives. You may need to add an exception in your antivirus software.

**Editor won't start or crashes immediately (portable build):**
Make sure the `_internal` folder is in the same directory as the exe. Do not move the exe out of its folder.

**Can't find save files:**
Make sure you have at least one save in the game. The editor looks for JPEG files (`data0.jpg` through `data16.jpg`) in your Steam userdata remote folder.

**Changes don't appear in-game:**
Close the game before editing saves. The game reads save files on load, so changes only take effect when you load the save after editing.

## Building from Source

To build a portable executable:

```bash
pip install pyinstaller
pyinstaller --onedir --windowed --name "Sickly Days Save Editor" \
  --hidden-import PIL --hidden-import PIL._tkinter_finder --hidden-import lz4.block \
  save_editor.py
```

Output goes to `dist/Sickly Days Save Editor/`. The `_internal/` folder must stay alongside the exe.

## Technical Details

For a comprehensive breakdown of the reverse-engineering process, encryption schemes, binary formats, and JPEG embedding — see [DEVNOTES.md](DEVNOTES.md).

## License

This project is licensed under the [GNU General Public License v3.0](LICENSE).

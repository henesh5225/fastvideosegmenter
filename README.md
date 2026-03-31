# Fast Video Segmenter

A fast, modern desktop tool for splitting video files into equal-length segments using ffmpeg stream copy — no re-encoding, no quality loss.

![Python](https://img.shields.io/badge/Python-3.9+-blue)
![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)
![License](https://img.shields.io/badge/License-MIT-green)

## Features

- ⚡ Fast precise cuts via ffmpeg stream copy (no re-encoding)
- 🔄 Parallel splitting — run multiple ffmpeg processes simultaneously
- 🎬 Supports `.mp4` `.mov` `.mkv` `.avi` `.webm`
- 🌙 Dark mode UI built with CustomTkinter
- 🔇 Handles videos with no audio stream
- 💾 Remembers your last settings across sessions
- 📂 Drag & drop support (requires `tkinterdnd2`)
- ✕ Cancel mid-split — kills all running ffmpeg processes cleanly

## Requirements

- Python 3.9+
- ffmpeg & ffprobe in PATH

## Installation

### 1. Install ffmpeg

**Windows**
```bash
winget install Gyan.FFmpeg --source winget
```

**macOS**
```bash
brew install ffmpeg
```

**Linux**
```bash
sudo apt update && sudo apt install ffmpeg
```

### 2. Install Python dependencies
```bash
pip install customtkinter
pip install tkinterdnd2   # optional — enables drag and drop
```

### 3. Run
```bash
python FastVideoSegmenter.py
```

## Usage

1. Select or drag & drop a video file
2. Choose an output folder (defaults to same folder as video)
3. Set segment length in seconds (default: 15s)
4. Set parallel workers (default: 4)
5. Click **Split Video**

## Modes

| Mode | Speed | Quality | How |
|------|-------|---------|-----|
| Fast precise cuts ✅ (default) | Very fast | Lossless | Stream copy, seeks to nearest keyframe |
| Re-encode | 5–30× slower | Re-encoded | Frame-accurate, clean keyframes |

## License

MIT
```

---

**3. Create a `.gitignore`**
```
__pycache__/
*.py[cod]
*.pyo
.env
venv/
.venv/
*.egg-info/
dist/
build/
.DS_Store
Thumbs.db
~/.fastvideosegmenter.json
```

---

**4. Create a `LICENSE` (MIT)**
```
MIT License

Copyright (c) 2026 <Your Name>

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
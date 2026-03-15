#!/bin/bash
# ============================================================
# TikTok Uploader — Setup Script
# ============================================================
set -e

echo "🎵 TikTok Video Uploader — Setup"
echo "================================="

# 1. Create virtualenv
if [ ! -d ".venv" ]; then
  echo "→ Membuat virtual environment..."
  python3 -m venv .venv
fi

source .venv/bin/activate

# 2. Install dependencies
echo "→ Menginstall dependensi..."
pip install --upgrade pip -q
pip install -r requirements.txt -q

# 3. Playwright browsers
echo "→ Menginstall Playwright Chromium..."
playwright install chromium

# 4. Copy .env
if [ ! -f ".env" ]; then
  cp .env.example .env
  echo "→ File .env dibuat dari .env.example"
  echo "   ⚠️  Edit .env dan isi credential TikTok kamu!"
fi

# 5. Create dirs
mkdir -p uploads cookies logs

echo ""
echo "✅ Setup selesai!"
echo ""
echo "Langkah berikutnya:"
echo "  1. Edit .env dan isi TIKTOK_ACCESS_TOKEN atau TIKTOK_SESSION_ID"
echo "  2. Jalankan: source .venv/bin/activate && python app.py"
echo "  3. Buka browser: http://localhost:8000"
echo ""

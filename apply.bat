@echo off
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Khong tim thay Python trong PATH.
  pause
  exit /b 1
)

python -c "import importlib.util as u; import sys; sys.exit(not all(u.find_spec(name) for name in ('flask', 'playwright', 'numpy', 'PIL', 'torch', 'edge_tts', 'kokoro', 'vieneu', 'pyopenjtalk', 'unidic_lite', 'pypinyin_dict')))" >nul 2>nul
if errorlevel 1 (
  echo [SETUP] Dang cai thu vien Python...
  python -m pip install -r requirements.txt
  if errorlevel 1 (
    echo [ERROR] Khong cai duoc thu vien.
    pause
    exit /b 1
  )
)

python -c "import torch; import sys; sys.exit(torch.version.cuda is None)" >nul 2>nul
if errorlevel 1 (
  echo [SETUP] Dang cai PyTorch CUDA cho GPU NVIDIA...
  python -m pip install -r requirements.txt
  if errorlevel 1 (
    echo [ERROR] Khong cai duoc PyTorch CUDA.
    pause
    exit /b 1
  )
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1"
exit /b %errorlevel%

@echo off
REM Live JP-ZH caption tool - one-time environment setup
REM Creates project .venv (Python 3.11) with uv, installs dependencies, downloads models.

setlocal
cd /d "%~dp0"

set "UV_EXE=uv.exe"
where uv.exe >nul 2>&1
if errorlevel 1 (
  if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\uv.exe" set "UV_EXE=%LOCALAPPDATA%\Microsoft\WinGet\Links\uv.exe"
)
if errorlevel 1 (
  if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"
)
"%UV_EXE%" --version >nul 2>&1
if errorlevel 1 (
  echo [ERROR] uv.exe not found. Install uv first: winget install --id astral-sh.uv --exact
  pause
  exit /b 1
)

set "VENV_DIR=%~dp0.venv"
set "PYTHON=%VENV_DIR%\Scripts\python.exe"

echo === [1/4] Creating .venv ^(Python 3.11^) ===
if exist "%PYTHON%" (
  echo .venv already exists, skipping creation.
) else (
  "%UV_EXE%" venv --python 3.11 --python-preference only-managed --seed "%VENV_DIR%" || goto :fail
)

echo === [2/4] Installing dependencies ===
"%UV_EXE%" pip install --python "%PYTHON%" -r requirements.txt || goto :fail
REM llama-cpp-python Windows CUDA 12.4 wheel
"%UV_EXE%" pip install --python "%PYTHON%" https://github.com/abetlen/llama-cpp-python/releases/download/v0.3.36-cu124/llama_cpp_python-0.3.36-py3-none-win_amd64.whl || goto :fail

echo === [3/4] Preparing faster-whisper large-v3 model cache ===
if not exist "models\faster-whisper\models--Systran--faster-whisper-large-v3" (
  if exist "D:\claudeFile\20261017-whisper-subs\models\faster-whisper\models--Systran--faster-whisper-large-v3" (
    mklink /J "models\faster-whisper\models--Systran--faster-whisper-large-v3" "D:\claudeFile\20261017-whisper-subs\models\faster-whisper\models--Systran--faster-whisper-large-v3" || goto :fail
    echo Linked model cache from whisper-subs project ^(no re-download needed^).
  ) else (
    echo whisper-subs cache not found; large-v3 will be downloaded on first run ^(about 3 GB^).
  )
) else (
  echo Model cache already present.
)

echo === [4/4] Downloading Qwen3-4B-Instruct-2507 Q4_K_M GGUF ^(about 2.5 GB^) ===
if exist "models\Qwen3-4B-Instruct-2507-Q4_K_M.gguf" (
  echo GGUF already exists, skipping.
) else (
  "%VENV_DIR%\Scripts\hf.exe" download unsloth/Qwen3-4B-Instruct-2507-GGUF Qwen3-4B-Instruct-2507-Q4_K_M.gguf --local-dir models || goto :fail
)

"%PYTHON%" -m pip freeze > requirements.lock.txt

echo.
echo Setup finished.
echo Next: double-click run_live.bat, then click the extension icon on the target tab.
pause
exit /b 0

:fail
echo.
echo [ERROR] Setup failed. See messages above.
pause
exit /b 1

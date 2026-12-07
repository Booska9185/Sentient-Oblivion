@echo off
rem Sentient Oblivion: start LM Studio, the AI and the game
rem Uses Sentient's own Python 3.12 (official python.org files), unpacked once into %LOCALAPPDATA%\Sentient.
rem Nothing is added to PATH and a Python you already have is never touched.
setlocal
set "PYDIR=%LOCALAPPDATA%\Sentient\python-3.12.10"
set "PYZIP=%~dp0runtime\sentient-python-3.12.10.zip"
if not exist "%PYDIR%\pythonw.exe" (
  echo Unpacking Sentient's private Python 3.12.10, one time only...
  if not exist "%PYDIR%" mkdir "%PYDIR%"
  tar -xf "%PYZIP%" -C "%PYDIR%" 2>nul
  if not exist "%PYDIR%\pythonw.exe" powershell -NoProfile -Command "Expand-Archive -LiteralPath $env:PYZIP -DestinationPath $env:PYDIR -Force"
)
if not exist "%PYDIR%\pythonw.exe" (
  echo Could not unpack runtime\sentient-python-3.12.10.zip. Download Sentient Oblivion again, then run this file again.
  pause
  exit /b 1
)
start "" "%PYDIR%\pythonw.exe" -E -s "%~dp0sentient_oblivion_launcher.pyw" --play

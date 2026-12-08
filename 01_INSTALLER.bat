@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Installation

echo Installation des dependances Python Path Forward...
python -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo ERREUR : installation Python impossible.
  echo Verifiez Python et votre connexion, puis relancez ce fichier.
  pause
  exit /b 1
)

echo.
echo Dependances Python installees.
echo Pour activer Qwen sans cle API, lancez ensuite :
echo 10_INSTALLER_QWEN_LOCAL.bat
pause

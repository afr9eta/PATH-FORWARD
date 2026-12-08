@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Qwen local

if not exist "%~dp0models\Qwen3-0.6B-Q8_0.gguf" (
  echo [ATTENTION] Le modele Qwen local est absent.
  echo Le cockpit demarrera quand meme en mode Python securise.
  echo Pour activer Qwen, placez Qwen3-0.6B-Q8_0.gguf dans le dossier models.
  echo.
)
where llama-server >nul 2>nul
if errorlevel 1 (
  echo [ATTENTION] llama-server est introuvable.
  echo Lancez 10_INSTALLER_QWEN_LOCAL.bat pour l'installer.
  echo Le cockpit demarrera quand meme sans generation Qwen.
  echo.
)
python app.py
if errorlevel 1 (
  echo.
  echo ERREUR : Path Forward ne peut pas demarrer.
  echo Lancez d'abord 01_INSTALLER.bat puis recommencez.
  pause
)

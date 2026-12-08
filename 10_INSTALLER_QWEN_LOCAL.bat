@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
title Path Forward - Installation Qwen local

set "MODEL_DIR=%~dp0models"
set "MODEL_FILE=%MODEL_DIR%\Qwen3-0.6B-Q8_0.gguf"
set "DOWNLOAD_FILE=%USERPROFILE%\Downloads\Qwen3-0.6B-Q8_0.gguf"

echo Installation du moteur llama.cpp pour Qwen local...
where llama-server >nul 2>nul
if errorlevel 1 (
  where winget >nul 2>nul
  if errorlevel 1 (
    echo.
    echo Winget est introuvable.
    echo Installez llama.cpp manuellement, puis rendez llama-server accessible dans PATH.
    echo Page officielle : https://github.com/ggml-org/llama.cpp/releases
    pause
    exit /b 1
  )
  winget install llama.cpp --accept-package-agreements --accept-source-agreements
  if errorlevel 1 (
    echo.
    echo L'installation automatique a echoue.
    echo Installez llama.cpp manuellement depuis sa page officielle.
    pause
    exit /b 1
  )
)

if not exist "%MODEL_DIR%" mkdir "%MODEL_DIR%"
if not exist "%MODEL_FILE%" if exist "%~dp0Qwen3-0.6B-Q8_0.gguf" copy /Y "%~dp0Qwen3-0.6B-Q8_0.gguf" "%MODEL_FILE%" >nul
if not exist "%MODEL_FILE%" if exist "%DOWNLOAD_FILE%" copy /Y "%DOWNLOAD_FILE%" "%MODEL_FILE%" >nul

if not exist "%MODEL_FILE%" (
  echo.
  echo Le modele est introuvable.
  echo Copiez Qwen3-0.6B-Q8_0.gguf dans :
  echo %MODEL_DIR%
  echo Puis relancez ce fichier.
  pause
  exit /b 1
)

for %%I in ("%MODEL_FILE%") do set "MODEL_SIZE=%%~zI"
if !MODEL_SIZE! LSS 500000000 (
  echo.
  echo Le fichier GGUF semble incomplet : !MODEL_SIZE! octets.
  echo Terminez son telechargement puis recommencez.
  pause
  exit /b 1
)

where llama-cli >nul 2>nul
if errorlevel 1 (
  echo.
  echo llama-cli est introuvable apres l'installation.
  echo Fermez ce terminal, ouvrez-en un nouveau et relancez ce fichier.
  pause
  exit /b 1
)

echo.
echo Test direct de Qwen sur CPU...
llama-cli -m "%MODEL_FILE%" --jinja --gpu-layers 0 --ctx-size 512 --n-predict 32 --temp 0.1 -p "/no_think Reponds uniquement : modele local pret."
if errorlevel 1 (
  echo.
  echo Le moteur existe, mais le test Qwen a echoue.
  echo Verifiez que le fichier GGUF est complet et compatible.
  pause
  exit /b 1
)

echo.
echo SUCCES : Qwen local est pret. Aucune cle API n'est necessaire.
pause

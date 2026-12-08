@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Modifier une adresse email

python gerer_comptes.py email
echo.
pause

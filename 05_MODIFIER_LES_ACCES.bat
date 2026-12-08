@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Modifier les acces

python gerer_comptes.py acces
echo.
pause


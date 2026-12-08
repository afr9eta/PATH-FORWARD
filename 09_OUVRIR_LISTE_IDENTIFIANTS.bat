@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Liste unique des identifiants

python gerer_comptes.py ouvrir-liste
echo.
pause


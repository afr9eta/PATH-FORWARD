@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Affectations

python gerer_comptes.py lister
echo.
pause


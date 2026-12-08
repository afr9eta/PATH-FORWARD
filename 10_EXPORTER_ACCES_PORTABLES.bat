@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Exporter les acces portables

python gerer_comptes.py exporter-auth
echo.
pause

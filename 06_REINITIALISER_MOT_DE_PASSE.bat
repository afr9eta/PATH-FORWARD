@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Mot de passe

python gerer_comptes.py motdepasse
echo.
pause


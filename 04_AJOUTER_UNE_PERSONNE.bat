@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Ajouter une personne

python gerer_comptes.py ajouter
echo.
pause


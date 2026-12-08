@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Ajouter document Knowledge

echo Ajoutez uniquement un document metier valide, sans mot de passe ni secret.
echo.
python gerer_ia_locale.py ajouter-document
echo.
pause

@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Importer les acces portables

echo Placez PathForward_Auth_Portable.zip dans ce dossier avant de continuer.
echo Fermez Path Forward sur cet appareil pendant l'import.
echo.
python gerer_comptes.py importer-auth
echo.
pause

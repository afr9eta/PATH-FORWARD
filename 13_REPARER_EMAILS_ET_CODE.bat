@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Reparer les emails et le code commun

echo Cette action corrige les emails existants sans changer les acces.
echo Elle replace uniquement les deux comptes superadmin sur le code commun.
echo Les autres comptes et mots de passe personnels restent inchanges.
echo.
python gerer_comptes.py reparer-superadmins
echo.
pause

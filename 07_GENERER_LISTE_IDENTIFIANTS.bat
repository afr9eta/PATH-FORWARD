@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Creer ou ouvrir la liste des identifiants

echo Cette action cree la liste une seule fois.
echo Si elle existe deja, elle sera seulement ouverte : aucun mot de passe
echo ne sera modifie ou regenere.
echo Avec ce meme paquet, un seul code initial commun est utilise
echo pour tous les comptes et tous les appareils.
echo.
python gerer_comptes.py liste-initiale
echo.
pause

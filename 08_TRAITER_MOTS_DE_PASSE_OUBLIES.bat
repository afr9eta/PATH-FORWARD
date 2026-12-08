@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Mots de passe oublies

echo Ce programme affiche les demandes envoyees avec l'option :
echo "Je ne l'ai plus".
echo Il doit etre lance sur le PC qui heberge Path Forward.
echo.
python gerer_comptes.py demandes-oublis
if errorlevel 1 (
  echo.
  echo ERREUR : le traitement n'a pas pu demarrer.
  echo Verifiez que Python et les dependances sont installes.
)
echo.
pause

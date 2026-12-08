@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Ajouter une question reponse IA

echo Cette action ajoute une reponse validee dans la base locale du chatbot.
echo Ne saisissez jamais de mot de passe, de secret ou de chemin personnel.
echo.
python gerer_base_ia.py ajouter
echo.
pause


@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Cours - traiter des enregistrements deja faits
python cours.py fichiers
pause

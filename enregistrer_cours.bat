@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Cours - enregistrement en direct
python cours.py rec
pause

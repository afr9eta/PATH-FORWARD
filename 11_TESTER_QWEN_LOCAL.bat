@echo off
setlocal
cd /d "%~dp0"
title Path Forward - Test Qwen local
python tester_qwen_local.py
pause

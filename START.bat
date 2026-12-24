@echo off
chcp 65001 >nul
title PChome Grabber
cd /d "%~dp0"
py menu.py
if errorlevel 1 (
  echo.
  echo Python not found. Please install Python 3.10+ and check "Add python.exe to PATH".
  pause
)

@echo off
rem Publish a new Bonk version: release.bat [patch|minor|major|X.Y.Z] [--dry-run] [--no-push]
python "%~dp0tools\release.py" %*
if errorlevel 1 pause

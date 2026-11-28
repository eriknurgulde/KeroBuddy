@echo off
rem Double-click to close KeroBuddy.
cd /d "%~dp0"
where python >nul 2>nul && (python kero.py --stop) || (py kero.py --stop)

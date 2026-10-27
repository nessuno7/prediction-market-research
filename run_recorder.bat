@echo off
rem Watchdog for record_live.py: restarts the recorder whenever it exits.
rem Start it from Task Scheduler (see README.md) or by double-clicking.
rem Uses the base conda env, which is the recorder's env (the kbt env is for research only).
cd /d "%~dp0"
if not exist data mkdir data
:loop
echo [%date% %time%] starting recorder>> data\record_live.log
"%USERPROFILE%\miniconda3\python.exe" -u record_live.py >> data\record_live.log 2>&1
echo [%date% %time%] recorder exited with code %errorlevel%, restarting in 10 s>> data\record_live.log
timeout /t 10 /nobreak > nul
goto loop

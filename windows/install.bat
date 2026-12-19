@echo off
chcp 65001 >nul
title Shorts Bot setup
echo Checking Python 3.12...
call :check
if not errorlevel 1 goto have
echo Installing Python 3.12 (1-3 min)...
py install -y 3.12
call :check
if not errorlevel 1 goto have
py install 3.12
call :check
if not errorlevel 1 goto have
winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
call :check
if not errorlevel 1 goto have
echo Python 3.12 install failed. Take a photo of this window and send it to Claude.
pause
exit /b 1
:have
echo Python 3.12 OK
rem setup.py comes only from the newest main commit whose GitHub checks passed (same rule as app\selfupdate.py)
py -V:3.12 -c "import json,urllib.request as u;A='https://api.github.com/repos/Valijan/shorts-bot/';g=lambda x:json.load(u.urlopen(u.Request(A+x,headers={'User-Agent':'shorts-bot'}),timeout=30));ok=lambda r:bool(r) and all(c['status']=='completed' and c['conclusion'] in ('success','skipped','neutral') for c in r) and any(c['conclusion']=='success' for c in r);s=next((c['sha'] for c in g('commits?sha=main&per_page=10') if ok(g('commits/'+c['sha']+'/check-runs')['check_runs'])),'');s or exit('GitHub checks of the newest versions are still running or failed. Try again in 10 minutes.');u.urlretrieve('https://raw.githubusercontent.com/Valijan/shorts-bot/'+s+'/windows/setup.py',r'%TEMP%\shorts_setup.py');print('setup',s[:7])"
if errorlevel 1 (
echo Could not get a checked version of the bot from GitHub (see the message above). Check the internet and try again in 10 minutes.
pause
exit /b 1
)
py -V:3.12 "%TEMP%\shorts_setup.py"
del "%TEMP%\shorts_setup.py" >nul 2>&1
pause
exit /b 0
:check
py -V:3.12 -c "import sys;print(sys.version)" 2>nul | findstr /b "3.12" >nul
exit /b %errorlevel%

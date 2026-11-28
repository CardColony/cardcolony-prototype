@echo off
rem [scheduled task 2026-11-04] "CardColony daily restart 5700" runs at 07:00.
rem [multi-process topology 2026-11-07] restarts the whole cluster:
rem   kill watchdog -> .manual_stop -> kill group -> launch services independently -> watchdog.
rem No pause, all minimized, output -> logs\service_restart.log.
rem NOTE: keep this file pure ASCII - chcp races make non-ASCII lines flaky.
cd /d "%~dp0"
setlocal enabledelayedexpansion

if not defined ECO_RUNNER_COUNT set ECO_RUNNER_COUNT=4
if %ECO_RUNNER_COUNT% lss 1 set ECO_RUNNER_COUNT=1
set BASE_PORT=5701
set ECO_RUNNER_BASE_PORT=%BASE_PORT%
set /a LAST=%ECO_RUNNER_COUNT%-1

rem ---- backup storage roots on E: mechanical disk (2026-11-22 disk relief) ----
rem    keep in sync with start.bat; pure ASCII only.
if not defined ECO_SNAPSHOT_ROOT set ECO_SNAPSHOT_ROOT=E:\AI_station_backups\data_snapshots
if not defined ECO_DB_QUAR_ROOT set ECO_DB_QUAR_ROOT=E:\AI_station_backups\db_quarantine

set LOG=logs\service_restart.log
if not exist logs mkdir logs
echo manual stop> logs\.manual_stop
echo [%date% %time%] ===== daily restart: web + %ECO_RUNNER_COUNT% runners ===== >> %LOG%

rem ---- 0) watchdog: pid file first, cmdline scan as fallback ----
if exist logs\.watchdog.pid (
    set /p WDPID=<logs\.watchdog.pid
    if defined WDPID (
        taskkill /PID !WDPID! /F >> %LOG% 2>&1
        echo watchdog killed via pid file !WDPID! >> %LOG%
    )
    del logs\.watchdog.pid >nul 2>&1
)
for /f "delims=" %%a in ('powershell -NoProfile -ExecutionPolicy Bypass -File wdpid.ps1 2^>nul') do (
    taskkill /PID %%a /F >> %LOG% 2>&1
    echo watchdog killed via cmdline %%a >> %LOG%
)

rem ---- 1) stop service group: pid files, then port sweep 5700-5708 ----
for %%f in (.server.pid .server-runner*.pid .server-condense.pid) do (
    if exist %%f (
        set "PID="
        set /p PID=<%%f
        if defined PID (
            tasklist /FI "PID eq !PID!" 2>nul | findstr "!PID!" >nul
            if not errorlevel 1 (
                taskkill /PID !PID! /F /T >> %LOG% 2>&1
                echo killed !PID! via %%f >> %LOG%
            )
        )
        del %%f >nul 2>&1
    )
)
for /l %%p in (5700,1,5710) do (
    for /f "tokens=5" %%a in ('netstat -ano ^| findstr LISTENING ^| findstr ":%%p "') do (
        if not "%%a"=="0" (
            taskkill /PID %%a /F >> %LOG% 2>&1
            echo port-sweep killed %%a on %%p >> %LOG%
        )
    )
)
ping -n 3 127.0.0.1 >nul

rem ---- 2) start: web, runners and condense without a readiness dependency ----
call .venv\Scripts\activate.bat

start "CardColony-web" /min cmd /c "set ECO_ROLE=web&& set ECO_RUNNER_COUNT=%ECO_RUNNER_COUNT%&& set ECO_RUNNER_URL=&& set ECO_RUNNER_URLS=&& set ECO_PORT=&& set ECO_STDOUT_LOG=logs\service_stdout.log&& python main.py >> logs\service_boot.log 2>&1"
echo started web >> %LOG%

for /l %%i in (0,1,%LAST%) do (
    start "CardColony-runner%%i" /min cmd /c "set ECO_ROLE=runner&& set ECO_RUNNER_COUNT=%ECO_RUNNER_COUNT%&& set ECO_RUNNER_INDEX=%%i&& set ECO_RUNNER_URL=&& set ECO_RUNNER_URLS=&& set ECO_PORT=&& set ECO_STDOUT_LOG=logs\runner%%i_stdout.log&& python runner_main.py %%i >> logs\runner%%i_boot.log 2>&1"
    echo started runner%%i >> %LOG%
)

rem condense dedicated process: sole owner of condensation (probe 5710)
start "CardColony-condense" /min cmd /c "set ECO_ROLE=condense&& set ECO_RUNNER_COUNT=%ECO_RUNNER_COUNT%&& set ECO_RUNNER_URL=&& set ECO_RUNNER_URLS=&& set ECO_PORT=&& set ECO_STDOUT_LOG=logs\condense_stdout.log&& python condense_main.py >> logs\condense_boot.log 2>&1"
echo started condense >> %LOG%

rem ---- 3) verify: max ~30s, .server.pid present + 5700 listening ----
set OK=0
for /l %%i in (1,1,15) do (
    ping -n 2 127.0.0.1 >nul
    if exist .server.pid (
        netstat -ano | findstr "LISTENING" | findstr ":5700 " >nul
        if not errorlevel 1 ( set OK=1 & goto :done )
    )
)
:done
if %OK%==1 (
    set /p PID=<.server.pid
    echo [%date% %time%] web up PID=!PID! >> %LOG%
) else (
    echo [%date% %time%] restart FAILED: no .server.pid or 5700 not listening >> %LOG%
)

rem ---- 4) watchdog back up + clear flag ----
start "CardColony-watchdog" /min cmd /c "set ECO_STDOUT_LOG=logs\watchdog_stdout.log&& python watchdog.py >> logs\watchdog_boot.log 2>&1"
del logs\.manual_stop >nul 2>&1
echo [%date% %time%] watchdog restarted, flag cleared >> %LOG%
endlocal

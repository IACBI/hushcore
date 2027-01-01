@echo off
rem HushCore launcher for Windows. It works when started from any folder.
rem
rem Usage: run.bat [options]
rem   --rebuild   Rebuild the dashboard and the native engine even when they already exist.
rem   --help      Show this help and exit.
rem
rem Without options: the dashboard is built when backend\static is missing or older than frontend, venv is created
rem once (and again when its Python no longer runs), backend\requirements.lock is installed again only
rem when it changes.
rem The native audio engine is built with cargo only when no engine binary exists yet or the existing
rem one is from before HQ AI was part of it, or with --rebuild. An engine in backend\bin takes precedence over a built one, so --rebuild renames it
rem to hushcore-engine.old-N.exe after a successful build. Without Rust the Python engine is used.
rem
rem Failures are caught with "||": "if errorlevel 1" misses the negative exit code of a crash.
setlocal

set "FLAG_REBUILD="
set "OLD_DASHBOARD="

:parse_args
if "%~1"=="" goto args_done
if /i "%~1"=="-h" goto usage
if /i "%~1"=="--help" goto usage
if /i "%~1"=="--rebuild" set "FLAG_REBUILD=1"
rem Shortcuts made for older versions may still pass these.
if /i "%~1"=="--ai" echo HQ AI is part of the native engine now, so --ai is not needed any more.
if /i "%~1"=="--no-ai" echo HQ AI is part of the native engine now, so --no-ai is not needed any more.
if /i not "%~1"=="--rebuild" if /i not "%~1"=="--ai" if /i not "%~1"=="--no-ai" goto bad_arg
rem Plain "shift" would also replace %%0, which the cd below needs.
shift /1
goto parse_args

:args_done
cd /d "%~dp0"
set "VENV_PY=venv\Scripts\python.exe"

echo ===================================================
echo             HUSHCORE VOICE INITIALIZER
echo ===================================================

rem The backend uses "X | Y" annotations at runtime, which need Python 3.10 or newer.
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul || goto no_python

echo.
echo [1/3] Dashboard
if defined FLAG_REBUILD goto build_frontend
if not exist "backend\static\index.html" goto build_frontend
python scripts\dashboard_is_current.py || goto old_dashboard
echo Already built in backend\static. Use --rebuild to build it again.
goto frontend_done

:old_dashboard
echo The dashboard in backend\static is older than its source.
set "OLD_DASHBOARD=1"

:build_frontend
if not exist "frontend\package.json" goto no_frontend
where node >nul 2>nul || goto no_node
where npm >nul 2>nul || goto no_node
rem The locked Vite supports Node 20.19 or later in the 20 line, or 22.12 and newer; Node 21 and 22.0-22.11 are not supported.
node -e "const [a,b]=process.versions.node.split('.').map(Number);process.exit((a===20&&b>=19)||(a===22&&b>=12)||a>22?0:1)" >nul 2>nul || goto no_node

pushd frontend
if exist "package-lock.json" goto npm_locked
echo Installing frontend dependencies...
call npm install || goto npm_failed
goto npm_ready
:npm_locked
rem The stamp is written after a complete install, so an interrupted one or a new lock file is redone.
fc /b "package-lock.json" "node_modules\.hushcore-lock" >nul 2>nul && goto npm_ready
echo Installing frontend dependencies...
call npm ci || goto npm_failed
copy /y "package-lock.json" "node_modules\.hushcore-lock" >nul
:npm_ready
echo Compiling the dashboard with Vite...
call npm run build || goto build_failed
popd

:frontend_done
cd /d "%~dp0"

echo.
echo [2/3] Python environment
rem Run it instead of looking for the file: venv breaks when the Python it was made from is removed,
rem and an interrupted creation leaves one without pip.
if not exist "venv\" goto venv_create
"%VENV_PY%" -c "import sys, pip; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul && goto venv_ready
echo The virtual environment in venv does not work, for example because its Python was removed.
echo Deleting and creating it again.
:venv_create
echo Creating virtual environment in venv...
python -m venv --clear venv || goto venv_failed
"%VENV_PY%" -m pip install --quiet --upgrade pip || echo [WARNING] Could not upgrade pip. Continuing with the bundled version.

:venv_ready
rem The lock holds the exact packages this version was tested with. They may have no build for a newer Python.
set "REQUIREMENTS=backend\requirements.lock"
"%VENV_PY%" -c "import sys; sys.exit(0 if (3, 16) > sys.version_info else 1)" && goto deps_chosen
set "REQUIREMENTS=backend\requirements.txt"
echo [WARNING] HushCore was tested with Python 3.10 to 3.15. The newest packages are used with this Python.
:deps_chosen
rem The stamp is a copy of that file kept inside venv, so pip runs only after a change.
fc /b "%REQUIREMENTS%" "venv\.deps-installed" >nul 2>nul && goto deps_ready
echo Installing core dependencies...
"%VENV_PY%" -m pip install --quiet -r "%REQUIREMENTS%" || goto deps_failed
copy /y "%REQUIREMENTS%" "venv\.deps-installed" >nul
:deps_ready

echo.
echo Native audio engine (optional)
set "NEED_ENGINE="
if defined FLAG_REBUILD set "NEED_ENGINE=1"
if not exist "backend\bin\hushcore-engine.exe" if not exist "engine\target\release\hushcore-engine.exe" set "NEED_ENGINE=1"
set "OLD_ENGINE="
set "ENGINE_EXE=engine\target\release\hushcore-engine.exe"
if exist "backend\bin\hushcore-engine.exe" set "ENGINE_EXE=backend\bin\hushcore-engine.exe"
rem An engine that has HQ AI ends without an error here, because its input is empty.
if exist "%ENGINE_EXE%" "%ENGINE_EXE%" denoise <nul >nul 2>nul || set "OLD_ENGINE=1"
if defined OLD_ENGINE echo The native engine is from an older version without HQ AI.
if defined OLD_ENGINE set "NEED_ENGINE=1"
if not defined NEED_ENGINE goto engine_done
where cargo >nul 2>nul || goto no_cargo
echo Building the native engine with cargo (release)...
rem The backend looks in engine\target, whatever CARGO_TARGET_DIR or a cargo config says.
call cargo build --release --manifest-path "engine\Cargo.toml" --target-dir "engine\target" || goto engine_build_failed
if not exist "backend\bin\hushcore-engine.exe" goto engine_done
set "OLD_N=1"
:old_engine_name
if not exist "backend\bin\hushcore-engine.old-%OLD_N%.exe" goto old_engine_move
set /a OLD_N+=1 >nul
goto old_engine_name
:old_engine_move
ren "backend\bin\hushcore-engine.exe" "hushcore-engine.old-%OLD_N%.exe" || goto old_engine_stays
echo The engine that was in backend\bin is now hushcore-engine.old-%OLD_N%.exe, so the new build is used.
goto engine_done

:old_engine_stays
echo [WARNING] backend\bin\hushcore-engine.exe could not be renamed. It is still used instead of the new build.
goto engine_done

:no_cargo
if defined FLAG_REBUILD echo [WARNING] Rust ^(cargo^) was not found, so the native engine was not rebuilt.
if defined OLD_ENGINE echo [WARNING] HQ AI needs a new engine. Install Rust from https://rustup.rs/ or download the engine, see README.md.
if exist "backend\bin\hushcore-engine.exe" goto engine_done
if exist "engine\target\release\hushcore-engine.exe" goto engine_done
echo Rust ^(cargo^) was not found, so the Python engine will be used, without HQ AI.
echo Install Rust from https://rustup.rs/ to enable the native engine. This is optional.
goto engine_done

:engine_build_failed
echo [WARNING] Native engine build failed. HushCore uses an engine built earlier, or else the Python engine.

:engine_done

echo.
echo [3/3] Starting HushCore backend...
if not defined HUSHCORE_PORT set "HUSHCORE_PORT=8000"
echo Dashboard: http://127.0.0.1:%HUSHCORE_PORT% (set HUSHCORE_PORT to change the port)
echo ===================================================
"%VENV_PY%" backend\main.py
if "%errorlevel%"=="0" goto finished
rem STATUS_CONTROL_C_EXIT: stopped with Ctrl+C, which is the normal way to stop it.
if "%errorlevel%"=="-1073741510" goto finished

:server_failed
echo.
echo [ERROR] The backend stopped with an error. Check the log above.
goto fail_pause

:finished
pause
endlocal
exit /b 0

:usage
echo Usage: run.bat [--rebuild] [--help]
echo.
echo   --rebuild   Rebuild the dashboard and the native engine even when they already exist.
echo   --help      Show this help and exit.
endlocal
exit /b 0

:bad_arg
echo [ERROR] Unknown option: %~1
echo Run "run.bat --help" to see the available options.
endlocal
exit /b 1

:no_python
echo [ERROR] Python 3.10 or newer is required and must be on PATH.
echo Install it from https://www.python.org/ and tick "Add python.exe to PATH".
goto fail_pause

:no_frontend
echo [ERROR] The frontend folder was not found in %CD%.
goto fail_pause

:keep_dashboard
echo [WARNING] The dashboard could not be built again. The older one is used, which may not know every feature.
goto frontend_done

:no_node
if defined OLD_DASHBOARD echo [WARNING] Building it needs Node.js 20.19+ or 22.12+ from https://nodejs.org/.
if defined OLD_DASHBOARD goto keep_dashboard
echo [ERROR] Node.js 20.19+ or 22.12+ is required to build the dashboard.
echo Install it from https://nodejs.org/ (it is only needed to build the dashboard).
goto fail_pause

:npm_failed
if defined OLD_DASHBOARD goto keep_dashboard
echo [ERROR] npm install failed.
goto fail_pause

:build_failed
if defined OLD_DASHBOARD goto keep_dashboard
echo [ERROR] Vite build failed.
goto fail_pause

:venv_failed
echo [ERROR] Could not create the virtual environment in venv.
goto fail_pause

:deps_failed
echo [ERROR] Installing %REQUIREMENTS% failed.
goto fail_pause

:fail_pause
echo.
pause
endlocal
exit /b 1

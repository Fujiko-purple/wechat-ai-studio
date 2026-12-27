@echo off
setlocal
pushd "%~dp0" || exit /b 1
python -X utf8 -B tools\run_admin.py --host 127.0.0.1 --port 18892 --text-copy --ask-key
set "STUDIO_RESULT=%ERRORLEVEL%"
popd
if not "%STUDIO_RESULT%"=="0" pause
exit /b %STUDIO_RESULT%

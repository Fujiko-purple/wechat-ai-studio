@echo off
setlocal
pushd "%~dp0" || exit /b 1
python -X utf8 -B tools\eval\practice.py --latest --port 18893
set "STUDIO_RESULT=%ERRORLEVEL%"
popd
if not "%STUDIO_RESULT%"=="0" pause
exit /b %STUDIO_RESULT%

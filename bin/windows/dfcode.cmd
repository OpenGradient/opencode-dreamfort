@echo off
set "DFCODE_HOME=__DFCODE_HOME__"
"%DFCODE_HOME%\venv\Scripts\python.exe" -Es "%DFCODE_HOME%\privacy\launch.py" %*
exit /b %ERRORLEVEL%

@echo off
set "DocuSyncLauncher=%~dp0..\..\Start_DocuSync_AI.bat"
if not exist "%DocuSyncLauncher%" (
    echo The repository root DocuSync launcher is missing. Keep this starter folder beside the repository root launcher.
    pause
    exit /b 1
)
call "%DocuSyncLauncher%" %*
exit /b %errorlevel%
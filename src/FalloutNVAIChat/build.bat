@echo off
rem Builds Data\NVSE\Plugins\FalloutNVAIChat.dll for FalloutNV.exe 1.4.0.525 (MSVC v143, x86).
rem Find Visual Studio with vswhere; fall back to the old 2022 BuildTools path.
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
set "VSROOT="
if exist "%VSWHERE%" for /f "usebackq delims=" %%i in (`"%VSWHERE%" -latest -products * -property installationPath`) do set "VSROOT=%%i"
if not defined VSROOT set "VSROOT=C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools"
call "%VSROOT%\VC\Auxiliary\Build\vcvarsall.bat" x86 >nul
set "NV=C:\BETHESDA MODDING\Fallout New Vegas"
set "SRC=%NV%\src\FalloutNVAIChat"
set "OUT=%SRC%\build"
if not exist "%OUT%" mkdir "%OUT%"
cd /d "%SRC%"
cl.exe /nologo /c /O2 /EHa /std:c++20 /W4 /MT /DWIN32 /D_CRT_SECURE_NO_WARNINGS /I"%SRC%" ^
  plugin_main.cpp controller.cpp game_state.cpp presentation.cpp json_lite.cpp npc_voice.cpp world_events.cpp ^
  /Fo"%OUT%\\"
if errorlevel 1 exit /b %ERRORLEVEL%
cl.exe /nologo /c /O2 /EHa /std:c++20 /W4 /MT /DWIN32 /D_CRT_SECURE_NO_WARNINGS /I"%SRC%" ^
  ipc_client.cpp /Fo"%OUT%\\"
if errorlevel 1 exit /b %ERRORLEVEL%
link /nologo /DLL /IMPLIB:"%OUT%\FalloutNVAIChat.lib" /OUT:"%OUT%\FalloutNVAIChat.dll" ^
  "%OUT%\plugin_main.obj" "%OUT%\controller.obj" "%OUT%\game_state.obj" "%OUT%\ipc_client.obj" ^
  "%OUT%\presentation.obj" "%OUT%\json_lite.obj" "%OUT%\npc_voice.obj" "%OUT%\world_events.obj" ^
  ws2_32.lib winmm.lib user32.lib
if errorlevel 1 exit /b %ERRORLEVEL%
if not exist "%NV%\Data\NVSE\Plugins" mkdir "%NV%\Data\NVSE\Plugins"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%SRC%\install_plugin.ps1" -CloseGame
if errorlevel 1 exit /b 1
exit /b 0

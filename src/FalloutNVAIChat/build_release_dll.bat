@echo off
rem Builds the public-release FalloutNVAIChat.dll into build-release\ (same compiler flags as build.bat,
rem plus version information). Never installs, never touches the game or the staged build\ DLL.
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
set "VSROOT="
if exist "%VSWHERE%" for /f "usebackq delims=" %%i in (`"%VSWHERE%" -latest -products * -property installationPath`) do set "VSROOT=%%i"
if not defined VSROOT set "VSROOT=C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools"
call "%VSROOT%\VC\Auxiliary\Build\vcvarsall.bat" x86 >nul
set "NV=C:\BETHESDA MODDING\Fallout New Vegas"
set "SRC=%NV%\src\FalloutNVAIChat"
set "OUT=%SRC%\build-release"
if not exist "%OUT%" mkdir "%OUT%"
cd /d "%SRC%"
cl.exe /nologo /c /O2 /EHa /std:c++20 /W4 /MT /DWIN32 /D_CRT_SECURE_NO_WARNINGS /I"%SRC%" ^
  plugin_main.cpp controller.cpp game_state.cpp presentation.cpp json_lite.cpp npc_voice.cpp world_events.cpp ^
  /Fo"%OUT%\\"
if errorlevel 1 exit /b %ERRORLEVEL%
cl.exe /nologo /c /O2 /EHa /std:c++20 /W4 /MT /DWIN32 /D_CRT_SECURE_NO_WARNINGS /I"%SRC%" ^
  ipc_client.cpp /Fo"%OUT%\\"
if errorlevel 1 exit /b %ERRORLEVEL%
rc.exe /nologo /fo"%OUT%\FalloutNVAIChat.res" "%SRC%\FalloutNVAIChat.rc"
if errorlevel 1 exit /b %ERRORLEVEL%
link /nologo /DLL /IMPLIB:"%OUT%\FalloutNVAIChat.lib" /OUT:"%OUT%\FalloutNVAIChat.dll" ^
  "%OUT%\plugin_main.obj" "%OUT%\controller.obj" "%OUT%\game_state.obj" "%OUT%\ipc_client.obj" ^
  "%OUT%\presentation.obj" "%OUT%\json_lite.obj" "%OUT%\npc_voice.obj" "%OUT%\world_events.obj" ^
  "%OUT%\FalloutNVAIChat.res" ws2_32.lib winmm.lib user32.lib
if errorlevel 1 exit /b %ERRORLEVEL%
exit /b 0

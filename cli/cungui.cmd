@echo off
rem cungui - Windows launcher for the cungui entry point.
rem ASCII only. Locates its own directory, picks a Windows Python 3 and hands
rem the caller's already-quoted arguments over unchanged, then returns the real
rem exit code. No delayed expansion, no "call" re-parsing, no chcp.
setlocal
rem A calling agent may hand us a rebuilt environment: PATH reduced to
rem System32+SystemRoot, and standard Windows variables dropped. Two things
rem break, both on the ACE path (tables/verify/qc-result):
rem   * powershell.exe becomes unresolvable by name -> append its directory;
rem   * COMMONPROGRAMFILES vanishes and ACE resolves its engine DLLs relative
rem     to it, so every SELECT fails with "class not registered" while DDL and
rem     INSERT still work -> restore it when the caller did not provide one.
rem Both are only filled in when missing, so a normal desktop shell is untouched.
rem Two flags record what we had to repair, so doctor can report the fact
rem instead of guessing (CUNGUI_PS_ON_PATH=0 means we appended the directory).
set "CUNGUI_PS_ON_PATH=0"
if /i not "%PATH%"=="%PATH:\WindowsPowerShell\v1.0=%" set "CUNGUI_PS_ON_PATH=1"
if /i not "%PATH%"=="%PATH:/WindowsPowerShell/v1.0=%" set "CUNGUI_PS_ON_PATH=1"
if defined SystemRoot if "%CUNGUI_PS_ON_PATH%"=="0" set "PATH=%PATH%;%SystemRoot%\System32\WindowsPowerShell\v1.0"
set "CUNGUI_CPF_FILLED=0"
if not defined COMMONPROGRAMFILES set "CUNGUI_CPF_FILLED=1"
rem ProgramW6432 is set only in a 32-bit process and points at the 64-bit
rem Program Files; prefer it so a 32-bit cmd does not hand ACE an x86 path.
if not defined COMMONPROGRAMFILES if defined ProgramW6432 set "COMMONPROGRAMFILES=%ProgramW6432%\Common Files"
if not defined COMMONPROGRAMFILES if defined ProgramFiles set "COMMONPROGRAMFILES=%ProgramFiles%\Common Files"
if not defined COMMONPROGRAMFILES set "COMMONPROGRAMFILES=%SystemDrive%\Program Files\Common Files"
set "CUNGUI_HERE=%~dp0"
set "CUNGUI_PY=%CUNGUI_PYTHON%"
if not "%CUNGUI_PY%"=="" goto :explicit
rem Prefer the interpreter the runtime already provides: a sandboxed host puts
rem its own Python on PATH (...\binaries\python\versions\<ver>), which is present
rem by construction, so the tool does not depend on the user having installed
rem Python. Matched by directory shape, never by a hard-coded version, so a host
rem upgrade that bumps <ver> still resolves. An empty result or any other
rem python.exe (WindowsApps stub, user install) is ignored on purpose: those are
rem exactly the ones whose behaviour we cannot pin down.
for %%I in (python.exe) do set "CUNGUI_BUNDLED=%%~$PATH:I"
rem Pure-cmd substring test: calling find.exe here would pick up whatever the
rem inherited PATH resolves first (a POSIX find shadows it), which is the very
rem problem this launcher exists to survive.
if not defined CUNGUI_BUNDLED goto :default_launcher
if /i not "%CUNGUI_BUNDLED%"=="%CUNGUI_BUNDLED:\binaries\python\versions\=%" set "CUNGUI_PY=%CUNGUI_BUNDLED%"
if not "%CUNGUI_PY%"=="" goto :explicit
:default_launcher
where py.exe >nul 2>nul
if errorlevel 1 goto :missing
rem Prove the interpreter can actually start before the real run: a failed
rem launch is an entry error (exit 2 with a fixed ASCII summary), while a
rem started business process keeps its real exit code and raw output.
py.exe -3 -c "pass" >nul 2>nul
if not "%ERRORLEVEL%"=="0" goto :unstartable
py.exe -3 "%CUNGUI_HERE%cungui.py" %*
set "CUNGUI_RC=%ERRORLEVEL%"
if "%CUNGUI_RC%"=="9009" set "CUNGUI_RC=2"
endlocal & exit /b %CUNGUI_RC%
:explicit
if not exist "%CUNGUI_PY%" goto :bad
rem Directory test by actually entering it, then leaving again: neither the
rem trailing-backslash form (`if exist "p\"`, which answers TRUE for a plain
rem file under some roots such as the sandbox's own binaries\python tree) nor a
rem wildcard child (`p\*`, which answers FALSE for an empty directory) is
rem reliable here.
pushd "%CUNGUI_PY%" >nul 2>nul && (popd & goto :bad)
rem Same pre-flight as the default branch: separate "cannot start" (entry
rem error 2) from a started business process, whose real exit code is returned
rem as-is. Existence alone does not prove the file can execute.
"%CUNGUI_PY%" -c "pass" >nul 2>nul
if not "%ERRORLEVEL%"=="0" goto :unstartable
"%CUNGUI_PY%" "%CUNGUI_HERE%cungui.py" %*
set "CUNGUI_RC=%ERRORLEVEL%"
rem 9009 is cmd/py "not found"; no business command returns it, so it means the
rem interpreter could not be started at all (entry-level failure, exit 2).
if "%CUNGUI_RC%"=="9009" set "CUNGUI_RC=2"
endlocal & exit /b %CUNGUI_RC%
:missing
>&2 echo [cungui] Windows Python 3 launcher (py.exe) was not found.
>&2 echo [cungui] Install Python 3 for Windows, or set CUNGUI_PYTHON to its full path.
endlocal & exit /b 2
:bad
>&2 echo [cungui] CUNGUI_PYTHON is not a usable Windows Python 3 executable:
>&2 echo [cungui] Set CUNGUI_PYTHON to the full path of python.exe.
endlocal & exit /b 2
:unstartable
>&2 echo [cungui] The selected Windows Python 3 interpreter exists but cannot be started:
>&2 echo [cungui] Set CUNGUI_PYTHON to the full path of python.exe.
endlocal & exit /b 2

@echo off
rem Builds dist\Curabit.exe in an isolated environment (.venv-build).
cd /d "%~dp0"
if not exist .venv-build\Scripts\python.exe python -m venv .venv-build || exit /b 1
.venv-build\Scripts\python -m pip install --upgrade pyinstaller pillow || exit /b 1
.venv-build\Scripts\python -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name Curabit --icon "%~dp0curabit.ico" ^
    --add-data "%~dp0curabit.ico;." --add-data "%~dp0curabit.png;." ^
    --specpath build --distpath dist --workpath build carver_gui.py || exit /b 1
echo.
echo Done: dist\Curabit.exe

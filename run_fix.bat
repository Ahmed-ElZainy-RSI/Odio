@echo off
rem A book ALREADY VOICED: Gemini listening review -> fix every flagged line -> approve (5/5) -> Desktop\الجديد
rem   run_fix.bat "الغضب والجدال"        PAID (Gemini listening + line fixes), user approval
rem   set REVIEW_USD (default 0.35 a run) / TRIES (default 3 runs) first to change them
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if "%REVIEW_USD%"=="" set REVIEW_USD=0.35
if "%TRIES%"=="" set TRIES=3
set BOOKS=
:loop
if "%~1"=="" goto run
set BOOKS=%BOOKS% --book "%~1"
shift
goto loop
:run
python tools\audiobook\book_pipeline.py %BOOKS% --review-only --review-usd %REVIEW_USD% --tries %TRIES% --approve

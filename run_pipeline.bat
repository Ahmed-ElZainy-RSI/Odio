@echo off
rem THE PIPELINE: voice -> Gemini listening review -> fix every flagged line -> approve (5/5) -> Desktop\الجديد
rem   run_pipeline.bat التسامح الغيرة "حسن الخلق" الذكاء       PAID (Gemini TTS + Gemini listening), user approval
rem   set VOICE_USD / REVIEW_USD first to change the budget a book (default 0.45 each)
rem   tools\audiobook\book_pipeline.py --book X   (without --approve) prints the expected cost only
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if "%VOICE_USD%"=="" set VOICE_USD=0.45
if "%REVIEW_USD%"=="" set REVIEW_USD=0.45
if "%TRIES%"=="" set TRIES=3
set BOOKS=
:loop
if "%~1"=="" goto run
set BOOKS=%BOOKS% --book "%~1"
shift
goto loop
:run
python tools\audiobook\book_pipeline.py %BOOKS% --voice-usd %VOICE_USD% --review-usd %REVIEW_USD% --tries %TRIES% --approve

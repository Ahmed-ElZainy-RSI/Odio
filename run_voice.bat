@echo off
rem THE FIXED WAY TO MAKE A BOOK with the chosen narrator (Puck, Fusha prompt, profile 2.3.0). No code changes needed.
rem   run_voice.bat <book name> <budget in USD>     e.g.   run_voice.bat الشجاعة 0.30
rem   run_voice.bat <book name>                     prints the expected cost only (free)
rem Paid step: Gemini TTS only. Stops before the run's actual spend passes the budget, and before the project cap.
rem Output: result\audiobook_v1\voice\<book>\book\<book>.html  and  dashboard\rsi-audiobook-dashboard.html
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if "%~2"=="" (
  python tools\audiobook\voice_books.py estimate --book "%~1"
) else (
  python tools\audiobook\voice_books.py run --book "%~1" --approve --budget-usd %2
)

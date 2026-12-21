@echo off
rem Gemini listens to a finished book and reports speed, narrator voice changes, wrong voices, pronunciation and
rem tashkeel mistakes, skipped/added words, glitches (tools\audiobook\review_book.py). PAID: user approval each run.
rem   run_review.bat <book> <budget in USD>     e.g.  run_review.bat الشجاعة 0.10
rem   run_review.bat <book>                     expected cost only (no request)
rem Report: Desktop\RSI Audiobooks\مراجعة السمع\<book>_مراجعة.html
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if "%~2"=="" (
  python tools\audiobook\review_book.py estimate --book "%~1"
) else (
  python tools\audiobook\review_book.py listen --book "%~1" --approve --budget-usd %2
)

@echo off
rem The 4 books left of the 8 (التسامح, الغيرة, حسن الخلق, الذكاء), through THE PIPELINE (run_pipeline.bat):
rem voice -> Gemini listening review -> fix -> approve (5/5) -> Desktop\الجديد. Run ONLY after the user approves.
chcp 65001 >nul
cd /d "%~dp0"
call run_pipeline.bat التسامح الغيرة "حسن الخلق" الذكاء

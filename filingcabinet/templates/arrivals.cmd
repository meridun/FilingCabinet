@echo off
rem Plans what has newly arrived in the inbox: ingest, OCR, then a plan for you to review.
rem It never files anything. Schedule it as README.md beside this script describes.
setlocal

rem Set this to a virtual environment's python.exe if FilingCabinet is installed in one.
set "PYTHON=python"

set "PYTHONIOENCODING=utf-8"
set "CONFIG=%~dp0config.toml"
set "LOG=%~dp0arrivals.log"

rem "call" returns here even when PYTHON is a batch-file shim.
echo arrivals: started %DATE% %TIME% >>"%LOG%"
call "%PYTHON%" -m filingcabinet --config "%CONFIG%" ingest --inbox >>"%LOG%" 2>&1 || (echo arrivals: ingest failed >>"%LOG%" & exit /b 1)
call "%PYTHON%" -m filingcabinet --config "%CONFIG%" ocr run --inbox >>"%LOG%" 2>&1 || (echo arrivals: ocr run failed >>"%LOG%" & exit /b 1)
call "%PYTHON%" -m filingcabinet --config "%CONFIG%" propose --inbox --skip-empty >>"%LOG%" 2>&1 || (echo arrivals: propose failed >>"%LOG%" & exit /b 1)
exit /b 0

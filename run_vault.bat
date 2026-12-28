@echo off
rem Yandex 360 Vault: запуск по расписанию (v1.36)
rem --yes: задача запускает полный список (guard >50 ящиков).
rem Интерпретатор: py -3 (Python launcher), иначе python из PATH.
rem Exit code передаётся планировщику (README: «Коды возврата»).
cd /d "%~dp0"
rem Ротация журнала планировщика: если vault_task.log больше 100 МБ,
rem переименовываем со случайным суффиксом (диск не переполняется).
if exist vault_task.log (
  for %%A in (vault_task.log) do (
    if %%~zA GTR 104857600 ren vault_task.log vault_task_old_%RANDOM%%RANDOM%.log
  )
)
where py >nul 2>nul
if not errorlevel 1 (
  py -3 y360_mail_vault.py --yes >> vault_task.log 2>&1
) else (
  python y360_mail_vault.py --yes >> vault_task.log 2>&1
)
exit /b %ERRORLEVEL%

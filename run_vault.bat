@echo off
rem Запуск бэкапа ящиков Яндекс 360 по расписанию
rem --yes: задача запускает полный список (guard >50 ящиков)
cd /d "%~dp0"
python y360_mail_vault.py --yes >> vault_task.log 2>&1

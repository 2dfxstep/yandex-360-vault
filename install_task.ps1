param(
    [string]$TaskName = 'Ya360MailVault',
    [string]$ScriptDir = 'C:\Scripts\y2v\MailVault',
    [string]$Time = '02:00',
    [string]$User = 'EXAMPLE\backup_user',
    [SecureString]$Password = $null,
    [int]$LimitDays = 3
)
# Установка задачи планировщика Windows для y360_mail_vault.py (v1.36).
#   -Password — SecureString (не передавать пароль открытым текстом в строке).
#   -LimitDays — настраиваемый лимит времени задачи (по умолчанию 3 дня:
#     полная первичная заливка ~1000 ящиков / 25-30 ТБ идёт сутками).
# UNC/SMB: для доступа к сетевым томам задача должна выполняться от учётной
# записи с сохранённым паролем (S4U/-LogonType без пароля сетевые диски
# не видит). Пароль хранится в хранилище учётных данных задачи, а не в скрипте.
$action  = New-ScheduledTaskAction -Execute "$ScriptDir\run_vault.bat" -WorkingDirectory $ScriptDir
$trigger = New-ScheduledTaskTrigger -Daily -At $Time
# Один экземпляр: пока идёт прогон (первичная заливка 12-20 ч), новый не
# стартует — два процесса конфликтуют за state (WinError 5). Дополнительно
# сам скрипт держит vault.lock (STATE_DIR).
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Days $LimitDays) -StartWhenAvailable
if ($User -and $Password) {
    # SecureString -> Credential: пароль не попадает в командную строку
    $cred = New-Object System.Management.Automation.PSCredential($User, $Password)
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -User $User -Password $cred.GetNetworkCredential().Password `
        -RunLevel Highest -Settings $settings -Force
} else {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -RunLevel Highest -Settings $settings -Force
}
Write-Host "Задача '$TaskName' создана: ежедневно в $Time, скрипт $ScriptDir, лимит $LimitDays дн."
Write-Host "UNC: задача должна выполняться от учётной записи с сохранённым паролем (см. выше)."

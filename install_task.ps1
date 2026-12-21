param(
    [string]$TaskName = 'Ya360MailVault',
    [string]$ScriptDir = 'C:\Scripts\y2v\MailVault',
    [string]$Time = '02:00',
    [string]$User = 'EXAMPLE\backup_user',
    [string]$Password = ''
)
$action  = New-ScheduledTaskAction -Execute "$ScriptDir\run_vault.bat" -WorkingDirectory $ScriptDir
$trigger = New-ScheduledTaskTrigger -Daily -At $Time
# Один экземпляр: пока идёт прогон (первичная заливка 12-20 ч),
# новый не стартует — два процесса конфликтуют за state (WinError 5)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Days 3) -StartWhenAvailable
if ($User -and $Password) {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -User $User -Password $Password -RunLevel Highest -Settings $settings -Force
} else {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -RunLevel Highest -Settings $settings -Force
}
Write-Host "Задача '$TaskName' создана: ежедневно в $Time, скрипт $ScriptDir"

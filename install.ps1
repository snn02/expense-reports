#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateSet('local', 'google')]
    [string]$Mode,
    [string]$GoogleFolderUrl,
    [string]$SmtpCredentialName,
    [ValidateSet('windows', 'env')]
    [string]$SmtpCredentialSource
)

$ErrorActionPreference = 'Stop'
$projectRoot = $PSScriptRoot
$configPath = Join-Path $projectRoot 'config.local.json'
$examplePath = Join-Path $projectRoot 'config.example.json'
$oldConfig = if (Test-Path -LiteralPath $configPath) {
    Get-Content -LiteralPath $configPath -Encoding utf8 -Raw | ConvertFrom-Json
} else {
    Get-Content -LiteralPath $examplePath -Encoding utf8 -Raw | ConvertFrom-Json
}

Write-Host 'Агент авансовых отчётов'

if (-not $Mode) {
    Write-Host '  1 — хранить расходы и чеки на компьютере.'
    Write-Host '  2 — синхронизировать реестр и чеки через папку Google Drive.'
    do {
        $selection = Read-Host 'Выберите режим [1/2]'
        if ($null -eq $selection) { throw 'Ввод прерван. Запустите установщик и выберите режим.' }
        switch ($selection.Trim().ToLowerInvariant()) {
            { $_ -in @('1', 'local') } { $Mode = 'local' }
            { $_ -in @('2', 'google') } { $Mode = 'google' }
            default { Write-Host 'Введите 1 или 2.' }
        }
    } until ($Mode)
}

$python = Get-Command python.exe -ErrorAction Stop
& $python.Source -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'
if ($LASTEXITCODE -ne 0) { throw 'Установите Python версии 3.11 или новее.' }

if ($Mode -eq 'google' -and -not $GoogleFolderUrl) {
    $prompt = 'Ссылка на папку Google Drive'
    if ($oldConfig.google_folder_url) { $prompt += ' [Enter — использовать прежнюю папку]' }
    $selection = [string](Read-Host $prompt)
    $GoogleFolderUrl = if ($selection.Trim()) { $selection.Trim() } else { $oldConfig.google_folder_url }
}
if ($Mode -eq 'google' -and $GoogleFolderUrl -cnotmatch '\Ahttps://drive\.google\.com/drive/(u/\d+/)?folders/[A-Za-z0-9_-]+/?(\?[^#\s]*)?\z') {
    throw 'Укажите ссылку на папку Google Drive вида https://drive.google.com/drive/folders/...'
}
if ($Mode -eq 'local' -and -not $GoogleFolderUrl) { $GoogleFolderUrl = $oldConfig.google_folder_url }
if (-not $SmtpCredentialName) {
    $SmtpCredentialName = if ($oldConfig.smtp.credential_name) { $oldConfig.smtp.credential_name } else { 'EXPENSE_REPORTS_SMTP' }
}
if (-not $SmtpCredentialSource) {
    $SmtpCredentialSource = if ($oldConfig.smtp.credential_source) { $oldConfig.smtp.credential_source } else { 'env' }
}
$SmtpCredentialSource = $SmtpCredentialSource.ToLowerInvariant()
if ($SmtpCredentialSource -eq 'env' -and $SmtpCredentialName -cnotmatch '\A[A-Z][A-Z0-9_]*\z') {
    throw 'Для источника env используйте имя вида EXPENSE_REPORTS_SMTP.'
}
if ($SmtpCredentialSource -eq 'windows' -and (
    $SmtpCredentialName -cne $SmtpCredentialName.Trim() -or $SmtpCredentialName.Contains([char]0)
)) {
    throw 'Укажите точное имя общей записи Windows без пробелов по краям.'
}
$newConfig = [ordered]@{
    mode = $Mode
    google_folder_url = $GoogleFolderUrl
    smtp = [ordered]@{
        server = $oldConfig.smtp.server
        port = $oldConfig.smtp.port
        credential_source = $SmtpCredentialSource
        credential_name = $SmtpCredentialName
    }
}
if ($oldConfig.PSObject.Properties['agent_mail']) {
    $newConfig['agent_mail'] = $oldConfig.agent_mail
}
$temporary = Join-Path $projectRoot ('.config-' + [guid]::NewGuid().ToString('N') + '.tmp')
try {
    [IO.File]::WriteAllText($temporary, ($newConfig | ConvertTo-Json -Depth 5), [Text.UTF8Encoding]::new($false))
    Push-Location -LiteralPath $projectRoot
    try {
        & $python.Source -m expense_agent --config $temporary migrate
        if ($LASTEXITCODE -ne 0) { throw 'Не удалось подготовить локальный реестр расходов.' }
    } finally {
        Pop-Location
    }
    Move-Item -LiteralPath $temporary -Destination $configPath -Force
} finally {
    if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary }
}

Write-Host "Выбран режим $Mode."
Write-Host 'Откройте проект в Codex. Пользовательские сценарии описаны в docs/user-guide.md.'
Write-Host 'Подключение Google и SMTP описано в docs/setup.md.'

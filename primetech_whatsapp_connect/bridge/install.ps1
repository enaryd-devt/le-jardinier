# Installe ou met à jour le connecteur WhatsApp Web (Node.js) de PrimeTech WhatsApp Connect sous Windows.
# À lancer dans PowerShell « en tant qu'administrateur » (ou par l'assistant d'Odoo si Odoo tourne
# en service Windows) :
#   powershell -ExecutionPolicy Bypass -File <module>\bridge\install.ps1 -BridgeDir C:\ProgramData\primetech_whatsapp_bridge -Service primetech-whatsapp-bridge -Port 3010
param(
    [string]$BridgeDir = "$env:ProgramData\primetech_whatsapp_bridge",
    [string]$Service = "primetech-whatsapp-bridge",
    [int]$Port = 3010,
    [string]$NodeMajor = "22",
    [string]$Nssm = ""
)
# « Continue » : sous Windows PowerShell 5.1, les avertissements écrits par npm/nssm sur la sortie
# d'erreur deviendraient sinon des erreurs bloquantes. Chaque étape vérifie son propre résultat.
$ErrorActionPreference = "Continue"
$ProgressPreference = "SilentlyContinue"
$MinNode = 20
$Source = $PSScriptRoot

function Step($message) { Write-Output ""; Write-Output "==> $message" }
function Fail($message, $code) { Write-Output "ERREUR : $message"; exit $code }

$identity = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Fail "lancez PowerShell en tant qu'administrateur." 10
}
if (-not (Test-Path "$Source\server.js") -or -not (Test-Path "$Source\package.json")) {
    Fail "fichiers du connecteur introuvables dans $Source." 14
}
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Find-Node {
    $command = Get-Command node -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    $default = Join-Path $env:ProgramFiles "nodejs\node.exe"
    if (Test-Path $default) { return $default }
    return $null
}
function Node-Major($exe) {
    if (-not $exe) { return 0 }
    return [int](& $exe -p "process.versions.node.split('.')[0]")
}

# Ce que le module a lui-même installé (relu par uninstall.ps1) : rien n'est retiré s'il était déjà là.
$StateFile = Join-Path $BridgeDir "install-state.json"
$NodeByModule = $false
if (Test-Path $StateFile) { $NodeByModule = [bool](Get-Content $StateFile -Raw | ConvertFrom-Json).NodeByModule }

$node = Find-Node
if ((Node-Major $node) -ge $MinNode) { Write-Output "Déjà présent : Node.js $(& $node --version) (pas de réinstallation)." }
if ((Node-Major $node) -lt $MinNode) {
    Step "Installation de Node.js $NodeMajor (nodejs.org)"
    try {
        $release = (Invoke-RestMethod "https://nodejs.org/dist/index.json" -ErrorAction Stop) | Where-Object { $_.version -like "v$NodeMajor.*" } | Select-Object -First 1
        if (-not $release) { Fail "version Node.js $NodeMajor introuvable sur nodejs.org." 20 }
        $arch = if ([Environment]::Is64BitOperatingSystem) { "x64" } else { "x86" }
        $msi = Join-Path $env:TEMP "node-$($release.version)-$arch.msi"
        Invoke-WebRequest "https://nodejs.org/dist/$($release.version)/node-$($release.version)-$arch.msi" -OutFile $msi -UseBasicParsing -ErrorAction Stop
    } catch { Fail "téléchargement de Node.js impossible : $($_.Exception.Message)" 20 }
    $setup = Start-Process msiexec.exe -ArgumentList "/i `"$msi`" /qn /norestart" -Wait -PassThru
    if ($setup.ExitCode -ne 0 -and $setup.ExitCode -ne 3010) { Fail "l'installation de Node.js a échoué (code $($setup.ExitCode))." 20 }
    $node = Join-Path $env:ProgramFiles "nodejs\node.exe"
    $NodeByModule = $true
}
if ((Node-Major $node) -lt $MinNode) { Fail "Node.js >= $MinNode n'a pas pu être installé." 20 }
$npm = Join-Path (Split-Path $node) "npm.cmd"
if (-not (Test-Path $npm)) { Fail "npm est introuvable à côté de $node." 21 }
Write-Output "Node.js $(& $node --version) · npm $(& $npm --version)"

Step "Copie du connecteur dans $BridgeDir"
try {
    New-Item -ItemType Directory -Force -Path $BridgeDir, (Join-Path $BridgeDir "sessions") -ErrorAction Stop | Out-Null
    Copy-Item -Force "$Source\server.js", "$Source\package.json" $BridgeDir -ErrorAction Stop
} catch { Fail "copie impossible dans $BridgeDir : $($_.Exception.Message)" 15 }
@{ NodeByModule = $NodeByModule; Service = $Service } | ConvertTo-Json | Set-Content -Encoding UTF8 $StateFile

Step "Installation des dépendances Node (npm install)"
$env:npm_config_cache = Join-Path $BridgeDir ".npm"
Push-Location $BridgeDir
# Via cmd.exe : la sortie de npm (avertissements compris) reste du texte, pas des erreurs PowerShell.
cmd.exe /c "call `"$npm`" install --omit=dev --no-audit --no-fund --loglevel=error 2>&1"
$npmCode = $LASTEXITCODE
Pop-Location
if ($npmCode -ne 0) { Fail "npm install a échoué (code $npmCode)." 22 }

Step "Service Windows $Service (port $Port)"
if (-not $Nssm -or -not (Test-Path $Nssm)) {
    $found = Get-Command nssm -ErrorAction SilentlyContinue
    $Nssm = if ($found) { $found.Source } else { "" }
}
if ($Nssm) {
    # NSSM (livré avec Odoo pour Windows) transforme node.exe en service Windows.
    & $Nssm stop $Service 2>&1 | Out-Null
    & $Nssm remove $Service confirm 2>&1 | Out-Null
    & $Nssm install $Service $node (Join-Path $BridgeDir "server.js") 2>&1 | Out-Null
    & $Nssm set $Service AppDirectory $BridgeDir 2>&1 | Out-Null
    & $Nssm set $Service AppEnvironmentExtra "NODE_ENV=production" "PORT=$Port" "WA_SESSION_DIR=$(Join-Path $BridgeDir 'sessions')" 2>&1 | Out-Null
    & $Nssm set $Service AppStdout (Join-Path $BridgeDir "bridge.log") 2>&1 | Out-Null
    & $Nssm set $Service AppStderr (Join-Path $BridgeDir "bridge.log") 2>&1 | Out-Null
    & $Nssm set $Service Description "PrimeTech WhatsApp Web bridge (Odoo)" 2>&1 | Out-Null
    & $Nssm set $Service Start SERVICE_AUTO_START 2>&1 | Out-Null
    & $Nssm start $Service 2>&1 | Out-Null
    Write-Output "Service Windows créé avec NSSM ($Nssm)."
} else {
    # Sans NSSM : tâche planifiée lancée au démarrage du serveur, sous le compte SYSTEM.
    $launcher = Join-Path $BridgeDir "start-bridge.cmd"
    Set-Content -Encoding ASCII -Path $launcher -Value @(
        "@echo off", "cd /d `"$BridgeDir`"", "set NODE_ENV=production", "set PORT=$Port",
        "set WA_SESSION_DIR=$(Join-Path $BridgeDir 'sessions')", "`"$node`" server.js >> bridge.log 2>&1"
    )
    schtasks /End /TN $Service 2>&1 | Out-Null
    schtasks /Create /F /TN $Service /SC ONSTART /RU SYSTEM /RL HIGHEST /TR "`"$launcher`"" | Out-Null
    schtasks /Run /TN $Service | Out-Null
    Write-Output "NSSM introuvable : tâche planifiée « $Service » créée (démarrage automatique)."
}

Step "Vérification du connecteur sur http://127.0.0.1:$Port"
for ($i = 0; $i -lt 30; $i++) {
    try {
        $health = Invoke-RestMethod "http://127.0.0.1:$Port/health" -TimeoutSec 2
        Write-Output ($health | ConvertTo-Json -Compress)
        Write-Output "Installation terminée : le connecteur WhatsApp fonctionne."
        exit 0
    } catch { Start-Sleep -Seconds 1 }
}
if (Test-Path (Join-Path $BridgeDir "bridge.log")) { Get-Content (Join-Path $BridgeDir "bridge.log") -Tail 20 }
Fail "le connecteur ne répond pas sur le port $Port (voir le journal ci-dessus)." 30

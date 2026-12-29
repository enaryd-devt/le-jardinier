# Retire du serveur Windows ce que PrimeTech WhatsApp Connect y a installé (PowerShell administrateur) :
#   powershell -ExecutionPolicy Bypass -File uninstall.ps1 -BridgeDir C:\ProgramData\primetech_whatsapp_bridge -Service primetech-whatsapp-bridge [-RemoveNode]
# Node.js n'est retiré que si -RemoveNode est indiqué ET s'il avait été installé par le module.
param(
    [string]$BridgeDir = "$env:ProgramData\primetech_whatsapp_bridge",
    [string]$Service = "primetech-whatsapp-bridge",
    [string]$Nssm = "",
    [switch]$RemoveNode
)
$ErrorActionPreference = "Continue"
function Step($message) { Write-Output ""; Write-Output "==> $message" }

$identity = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Output "ERREUR : lancez PowerShell en tant qu'administrateur."; exit 10
}
$NodeByModule = $false
$StateFile = Join-Path $BridgeDir "install-state.json"
if (Test-Path $StateFile) { $NodeByModule = [bool](Get-Content $StateFile -Raw | ConvertFrom-Json).NodeByModule }

Step "Arrêt et suppression du service $Service"
if (Get-Service -Name $Service -ErrorAction SilentlyContinue) {
    if (-not $Nssm -or -not (Test-Path $Nssm)) {
        $found = Get-Command nssm -ErrorAction SilentlyContinue
        $Nssm = if ($found) { $found.Source } else { "" }
    }
    if ($Nssm) { & $Nssm stop $Service 2>&1 | Out-Null; & $Nssm remove $Service confirm 2>&1 | Out-Null }
    else { Stop-Service $Service -Force -ErrorAction SilentlyContinue; sc.exe delete $Service | Out-Null }
    Write-Output "Service supprimé."
} elseif ($null -ne (schtasks /Query /TN $Service 2>$null)) {
    schtasks /End /TN $Service 2>&1 | Out-Null
    schtasks /Delete /F /TN $Service | Out-Null
    Write-Output "Tâche planifiée supprimée."
} else {
    Write-Output "Aucun service $Service."
}
# Le connecteur arrêté peut garder ses fichiers ouverts quelques secondes.
Start-Sleep -Seconds 2

Step "Suppression du connecteur et des sessions WhatsApp ($BridgeDir)"
if ((Split-Path $BridgeDir -Leaf) -notmatch "whatsapp") { Write-Output "ERREUR : dossier refusé : $BridgeDir"; exit 15 }
if (Test-Path $BridgeDir) { Remove-Item -Recurse -Force $BridgeDir; Write-Output "Dossier supprimé." } else { Write-Output "Dossier absent." }

if ($RemoveNode) {
    Step "Node.js"
    if ($NodeByModule) {
        $keys = Get-ChildItem "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall" -ErrorAction SilentlyContinue
        $entry = $keys | Get-ItemProperty | Where-Object { $_.DisplayName -eq "Node.js" } | Select-Object -First 1
        if ($entry) {
            Start-Process msiexec.exe -ArgumentList "/x $($entry.PSChildName) /qn /norestart" -Wait
            Write-Output "Node.js désinstallé."
        } else {
            Write-Output "Node.js introuvable dans les programmes installés."
        }
    } else {
        Write-Output "Node.js n'a pas été installé par le module : conservé (d'autres programmes peuvent l'utiliser)."
    }
}
Write-Output ""
Write-Output "Désinstallation système terminée."
exit 0

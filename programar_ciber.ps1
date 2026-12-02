<#
Programa ciber_lotes.py en el Programador de tareas de Windows.

    .\programar_ciber.ps1                    # todos los dias a las 7:00
    .\programar_ciber.ps1 -Hora 18:30        # todos los dias a otra hora
    .\programar_ciber.ps1 -CadaHoras 6       # cada 6 horas desde ahora
    .\programar_ciber.ps1 -CadaHoras 1 -ConAgente   # cada hora; si hay novedades, alerta del agente
    .\programar_ciber.ps1 -Quitar            # elimina la tarea

-ConAgente solo gasta creditos de Anthropic cuando el lote trae novedades.
Corre con tu usuario y solo mientras tengas la sesion abierta; si el computador estaba
apagado a la hora programada, la tarea corre apenas se encienda.
La salida de cada lote queda en salidas\ciber\lotes.log.
#>
param(
    [string]$Hora = "07:00",
    [int]$CadaHoras = 0,
    [switch]$ConAgente,
    [switch]$Quitar
)

$Nombre = "Ciberinteligencia datos.gov.co"
$Carpeta = $PSScriptRoot

if ($Quitar) {
    Unregister-ScheduledTask -TaskName $Nombre -Confirm:$false -ErrorAction SilentlyContinue
    Write-Output "Tarea '$Nombre' eliminada."
    return
}

$uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
if (-not $uv) {
    Write-Error "No se encontro uv. Cierra y abre de nuevo la terminal, o instala uv (ver README)."
    return
}

$argumentos = "run ciber_lotes.py"
if ($ConAgente) { $argumentos += " --con-agente" }
$accion = New-ScheduledTaskAction -Execute $uv -Argument $argumentos -WorkingDirectory $Carpeta
if ($CadaHoras -gt 0) {
    $disparador = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
        -RepetitionInterval (New-TimeSpan -Hours $CadaHoras)
    $cuando = "cada $CadaHoras horas"
} else {
    $disparador = New-ScheduledTaskTrigger -Daily -At $Hora
    $cuando = "todos los dias a las $Hora"
}
$ajustes = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries `
    -AllowStartIfOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30)

Register-ScheduledTask -TaskName $Nombre -Action $accion -Trigger $disparador -Settings $ajustes `
    -Description "Trae las novedades de ciberseguridad de datos.gov.co y regenera el dashboard." -Force | Out-Null

Write-Output "Tarea '$Nombre' programada $cuando$(if ($ConAgente) { ', con alerta del agente cuando haya novedades' })."
Write-Output "Probarla ya:   Start-ScheduledTask -TaskName '$Nombre'"
Write-Output "Ver la bitacora: Get-Content '$Carpeta\salidas\ciber\lotes.log' -Tail 20"

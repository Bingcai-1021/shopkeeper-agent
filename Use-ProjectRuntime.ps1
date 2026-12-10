# Apply runtime paths to this PowerShell session and the processes it starts.
$projectRuntime = Join-Path $PSScriptRoot '.runtime'
$projectDrive = [System.IO.Path]::GetPathRoot($projectRuntime)
$runtimePaths = [ordered]@{
    TEMP = 'tmp'
    TMP = 'tmp'
    PIP_CACHE_DIR = 'cache\pip'
    UV_CACHE_DIR = 'cache\uv'
    NPM_CONFIG_CACHE = 'cache\npm'
    RUFF_CACHE_DIR = 'cache\ruff'
    PRE_COMMIT_HOME = 'cache\pre-commit'
    HF_HUB_CACHE = 'cache\huggingface\hub'
    HF_ASSETS_CACHE = 'cache\huggingface\assets'
    HF_XET_CACHE = 'cache\huggingface\xet'
    TORCH_HOME = 'cache\torch'
}

foreach ($entry in $runtimePaths.GetEnumerator()) {
    $directory = [Environment]::GetEnvironmentVariable($entry.Key, 'User')
    if (-not $directory -or [System.IO.Path]::GetPathRoot($directory) -ne $projectDrive) {
        $directory = Join-Path $projectRuntime $entry.Value
    }
    [System.IO.Directory]::CreateDirectory($directory) | Out-Null
    [Environment]::SetEnvironmentVariable($entry.Key, $directory, 'Process')
}

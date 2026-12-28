<#
巴哈抢车号 Windows 入口。拖入 PDF 建索引，拖入图片只切片。
仅在用户选择导入或 OCR 并确认后，向项目内的 .venv 安装缺少的依赖。
#>
param(
    [switch]$Demo,
    [switch]$Ocr,
    [Parameter(Position=0, ValueFromRemainingArguments=$true)]
    [string[]]$Files
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$env:PYTHONUTF8 = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
$VenvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$QueryTool = Join-Path $PSScriptRoot 'q.py'
$Slicer = Join-Path $PSScriptRoot 'slice_img.ps1'

# 先找已有的 Python，避免误触 Windows 的商店占位程序。优先选择有识图依赖的 3.12。
function Find-BajaPython {
    if (Test-Path -LiteralPath $VenvPython) { return $VenvPython }
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        $env:PYLAUNCHER_ALLOW_INSTALL = $null
        # Windows PowerShell 5.1 会把探测时的 stderr 视作异常。这里允许未装的版本继续往下找。
        $ErrorActionPreference = 'Continue'
        foreach ($version in @('-3.12','-V:Astral/CPython3.12','-3.11','-3')) {
            $path = & py.exe $version -c 'import sys; print(sys.executable)' 2>$null
            if ($LASTEXITCODE -eq 0 -and $path) { return $path }
        }
    }
    $python = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($python -and $python.Source -notlike '*\WindowsApps\python.exe') { return $python.Source }
}

# 只在依赖缺失时联网。OCR 使用单一 DirectML 运行库，避免 CPU 版覆盖同名模块。
function Initialize-BajaPython([switch]$WithOcr) {
    $python = Find-BajaPython
    if (-not $python) { throw '未找到 Python。请安装 64 位 Python 3.12 后再试，纯切片不需要安装。' }
    $check = 'import pypdf'
    $feature = 'PDF 导入'
    if ($WithOcr) {
        $check = 'import cv2, numpy, rapidocr_onnxruntime, onnxruntime'
        $feature = '可选的离线 OCR'
    }
    if (Test-Path -LiteralPath $VenvPython) {
        $ErrorActionPreference = 'Continue'
        & $VenvPython -B -c $check 2>$null
        $ready = ($LASTEXITCODE -eq 0)
        $ErrorActionPreference = 'Stop'
        if ($ready) { return }
    }
    Write-Host "首次使用 $feature 需要联网下载依赖。安装目录为 $PSScriptRoot\.venv"
    if ((Read-Host '确认安装请输入 Y，其他输入取消') -ne 'Y') { throw '已取消安装。' }
    $tempDir = Join-Path $PSScriptRoot '.tmp'
    [IO.Directory]::CreateDirectory($tempDir) | Out-Null
    $env:TEMP = $env:TMP = $env:TMPDIR = $tempDir
    $env:PIP_DISABLE_PIP_VERSION_CHECK = '1'
    $env:PIP_NO_CACHE_DIR = '1'
    if (-not (Test-Path -LiteralPath $VenvPython)) {
        & $python -B -m venv (Join-Path $PSScriptRoot '.venv')
        if ($LASTEXITCODE -ne 0) { throw '创建 .venv 失败，请检查 Python 版本和项目目录写权限。' }
    }
    if ($WithOcr) {
        & $VenvPython -m pip install --only-binary=:all: -r (Join-Path $PSScriptRoot 'requirements-ocr.txt')
        if ($LASTEXITCODE -ne 0) { throw 'OCR 依赖安装失败。请检查网络并使用 Windows x64 Python 3.12。' }
        & $VenvPython -m pip install --only-binary=:all: --no-deps 'rapidocr-onnxruntime==1.4.4'
    } else {
        & $VenvPython -m pip install --only-binary=:all: -r (Join-Path $PSScriptRoot 'requirements.txt')
    }
    if ($LASTEXITCODE -ne 0) { throw '下载或安装失败，请检查网络和 Python 版本。' }
    & $VenvPython -B -c $check
    if ($LASTEXITCODE -ne 0) { throw '依赖自检失败，请查看上方错误。' }
}

# 单独选择 OCR 才会运行。练习图和正式图的清单、结果、索引相互独立。
function Invoke-BajaOcr([switch]$Practice) {
    $extra = @()
    if ($Practice) {
        $extra = @('--demo')
    } elseif (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'slices\manifest.txt'))) {
        throw '请先把长截图拖到「开始.cmd」完成切片。'
    } elseif (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'data\rules.json'))) {
        throw '请先把规则 PDF 拖到「开始.cmd」建立索引。'
    }
    Initialize-BajaPython -WithOcr
    # 推理库把进度写到标准错误流，真正的失败由进程退出码判断。
    $ErrorActionPreference = 'Continue'
    & $VenvPython -B (Join-Path $PSScriptRoot 'ocr_prep.py') @extra
    $ErrorActionPreference = 'Stop'
    if ($LASTEXITCODE -ne 0) { throw '未完成识图。请按清单检查原始切片。' }
}

# 每轮只调用一次批量检索，用户输入会作为普通字符串参数交给 Python。
function Start-BajaSearch {
    $python = Find-BajaPython
    if (-not $python) { throw '查条需要 Python，请先安装 64 位 Python 3.12。' }
    if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'data\rules.json'))) {
        throw '请先把规则 PDF 拖到「开始.cmd」建立索引。'
    }
    Write-Host '空格分开多条查询，+ 表示同页。示例  B.4.3 绝缘+电池箱 F.1.3.2'
    while ($true) {
        $query = Read-Host '输入关键词或条号，直接回车结束'
        if ([string]::IsNullOrWhiteSpace($query)) { return }
        $terms = $query.Trim() -split '\s+'
        & $python -B $QueryTool m @terms
        if ($LASTEXITCODE -ne 0) { throw '检索未完成，请检查本地索引。' }
    }
}

try {
    if ($Files) {
        $pdfs = @($Files | Where-Object { [IO.Path]::GetExtension($_) -eq '.pdf' })
        if ($pdfs.Count -gt 0) {
            if ($Files.Count -ne 1) { throw '请单独拖入一本 PDF，截图另拖一次。' }
            if (-not (Test-Path -LiteralPath $Files[0] -PathType Leaf)) { throw '找不到这份 PDF。' }
            Initialize-BajaPython
            & $VenvPython -B (Join-Path $PSScriptRoot 'rulebook.py') $Files[0]
            if ($LASTEXITCODE -ne 0) { throw '规则导入未完成，请检查 PDF。' }
            Write-Host '再次打开「开始.cmd」选 3 即可查条。'
        } else {
            & $Slicer -InputFiles $Files
            if (-not $?) { throw '切片失败。' }
            if ($Ocr) { Invoke-BajaOcr }
        }
        return
    }
    if (-not ($Demo -or $Ocr)) {
        Write-Host '截图极速答题助手  |  资料检索与长图切片' -ForegroundColor Cyan
        Write-Host '把 PDF 或长截图直接拖到「开始.cmd」上即可导入或切图。'
        Write-Host '1  试跑自编练习题（不需要 PDF）'
        Write-Host '2  从剪贴板读取长图并切片'
        Write-Host '3  批量查规则'
        Write-Host '4  识别最近一次切片（可选 OCR）'
        Write-Host '5  在自编练习上试用 OCR'
        switch (Read-Host '请选择 1 至 5，回车退出') {
            '1' { $Demo = $true }
            '2' { & $Slicer; if (-not $?) { throw '切片失败。' }; return }
            '3' { Start-BajaSearch; return }
            '4' { $Ocr = $true }
            '5' { $Demo = $true; $Ocr = $true }
            default { return }
        }
    }
    if ($Demo) {
        & $Slicer -Demo
        if (-not $?) { throw '练习图切片失败。' }
        Write-Host '自编练习，请对照 demo-slices 中的两张图和 examples\practice.txt。'
        $python = Find-BajaPython
        if ($python) {
            & $python -B $QueryTool --demo m '工具箱+27' 归还 记录卡
            if ($LASTEXITCODE -ne 0) { throw '练习查条未完成，请确认 Python 版本。' }
        } else {
            Write-Host '未找到 Python，已完成切片。可直接打开 examples\practice.txt 核对练习。'
        }
        Write-Host '自检答案为 1 B，2 AC，3 D（6 × 4 = 24）。' -ForegroundColor Cyan
    }
    if ($Ocr) { Invoke-BajaOcr -Practice:$Demo }
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 1
}

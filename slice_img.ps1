# -*- coding: utf-8 -*-
<#
.SYNOPSIS
    长截图无损自动切片工具（支持拖拽图片文件 + 无参读取剪贴板图片/文件）。
.DESCRIPTION
    保留原始宽度，将切片与坐标写入本项目独立目录。只处理图像，不启动 OCR。
    -Demo 读取自编练习图，单独输出到 demo-slices，避免覆盖自己的截图。
#>
param(
    [switch]$Demo,
    [Parameter(Position=0,ValueFromRemainingArguments=$true)]
    [string[]]$InputFiles
)

$ErrorActionPreference = 'Stop'

# 加载 Windows 原生图形与剪贴板组件（零第三方依赖）
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Windows.Forms

$OutDir = Join-Path $PSScriptRoot 'slices'
if ($Demo) {
    $InputFiles = @(Join-Path $PSScriptRoot 'examples\practice.png')
    $OutDir = Join-Path $PSScriptRoot 'demo-slices'
}
# 只在本脚本创建的专用文件夹中轮换数字切片。不跟随链接，不清空用户指定的目录。
if (-not (Test-Path -LiteralPath $OutDir)) {
    New-Item -ItemType Directory -Path $OutDir | Out-Null
}
if ((Get-Item -LiteralPath $OutDir).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw "输出目录不能是链接。请移走链接后重试。"
}
$marker = Join-Path $OutDir '.baja-output'
if (-not (Test-Path -LiteralPath $marker -PathType Leaf)) {
    if (Get-ChildItem -LiteralPath $OutDir -Force) {
        throw "目标目录已有其他文件，未作改动。请先移走 $OutDir 再运行。"
    }
    [IO.File]::WriteAllText($marker, 'baja-qiang-che-hao')
}
# 失效旧清单后才尝试读输入，即使拖错图片也不会留下可误用的清单。
foreach ($name in @('manifest.txt','bundle.txt','bundle.txt.tmp')) {
    $old = Join-Path $OutDir $name
    if (Test-Path -LiteralPath $old -PathType Leaf) {
        Remove-Item -LiteralPath $old -ErrorAction Stop
    }
}

# 短图原样保留。长图切成重叠条带，清单中的纵坐标用于还原重叠范围。
function Save-SlicedImage {
    param(
        [System.Drawing.Image]$Img,
        [string]$SourceLabel,
        [int]$ImgIndex,
        [ref]$ManifestLines,
        [ref]$TotalSlices,
        [ref]$CreatedPngs
    )

    $w = $Img.Width
    $h = $Img.Height
    $ratio = [double]$h / [double]$w

    # 清晰度预警：如果原图宽度太窄，提醒用户可能复制了微信缩略图而非原图
    if ($w -lt 450) {
        Write-Host "[警告] 图片 #$ImgIndex 宽度仅 $w px（高 $h px），可能不是原图！建议在微信点开「查看原图」后再复制或保存。" -ForegroundColor Yellow
    }

    # 若高宽比 <= 1.6，属于普通清晰短图，直接原样输出为单张 PNG
    if ($ratio -le 1.6) {
        $TotalSlices.Value++
        $fileName = ('{0:D2}.png' -f $TotalSlices.Value)
        $savePath = Join-Path $OutDir $fileName
        $Img.Save($savePath, [System.Drawing.Imaging.ImageFormat]::Png)
        $CreatedPngs.Value += $fileName
        $ManifestLines.Value += "$fileName | 来源: $SourceLabel | 原图 ${w}x${h} | 未切片(直接保留原画质)"
        Write-Host "  -> $fileName (${w}x${h}, 原图直出)" -ForegroundColor Green
        return
    }

    # 长图智能切片：每片高约为宽度的 1.15 倍，上下保留重叠防腰斩文字行
    $sliceH = [int][Math]::Round($w * 1.15)
    if ($sliceH -lt 600) { $sliceH = 600 }
    if ($sliceH -gt 1500) { $sliceH = 1500 }

    $overlap = [int][Math]::Round($w * 0.14)
    if ($overlap -lt 90) { $overlap = 90 }
    if ($overlap -gt 200) { $overlap = 200 }

    $step = $sliceH - $overlap
    $y = 0
    $part = 0

    while ($y -lt $h) {
        $part++
        $curH = [Math]::Min($sliceH, $h - $y)

        # 若最后剩余不足片高的 30%，直接回拉起点使末片更饱满，避免产生极窄尾片
        if ($y -gt 0 -and $curH -lt [int]($sliceH * 0.30)) {
            $y = [Math]::Max(0, $h - [int]($sliceH * 0.65))
            $curH = $h - $y
        }

        $bmp = New-Object System.Drawing.Bitmap($w, $curH, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
        try {
            $g = [System.Drawing.Graphics]::FromImage($bmp)
            try {
                $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
                $g.CompositingQuality = [System.Drawing.Drawing2D.CompositingQuality]::HighQuality
                $srcRect = New-Object System.Drawing.Rectangle(0, $y, $w, $curH)
                $dstRect = New-Object System.Drawing.Rectangle(0, 0, $w, $curH)
                $g.DrawImage($Img, $dstRect, $srcRect, [System.Drawing.GraphicsUnit]::Pixel)
            } finally {
                $g.Dispose()
            }

            $TotalSlices.Value++
            $fileName = ('{0:D2}.png' -f $TotalSlices.Value)
            $savePath = Join-Path $OutDir $fileName
            $bmp.Save($savePath, [System.Drawing.Imaging.ImageFormat]::Png)
            $CreatedPngs.Value += $fileName
            $yEnd = $y + $curH
            $ManifestLines.Value += "$fileName | 来源: $SourceLabel | 原图 ${w}x${h} | 第${part}片 y=${y}..${yEnd} (${w}x${curH})"
            Write-Host "  -> $fileName (y=${y}..${yEnd}, ${w}x${curH})" -ForegroundColor Green
        } finally {
            $bmp.Dispose()
        }

        if (($y + $curH) -ge $h) {
            break
        }
        $y += $step
    }
}

$manifest = @()
$manifest += "生成时间: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')"
$createdPngs = @()
$totalSlices = 0
$imgIdx = 0

# 先校验并把全部输入图片解码克隆到内存，确认 100% 有效后再清空旧切片，防止无效拖拽回退旧剪贴板或误删源图
$loadedImgs = New-Object System.Collections.Generic.List[object]

try {
    if ($InputFiles -and $InputFiles.Count -gt 0) {
        Write-Host "模式：文件拖拽（共 $($InputFiles.Count) 个参数）" -ForegroundColor Cyan
        $invalidFiles = @()
        $fileQueue = New-Object System.Collections.Generic.List[string]
        foreach ($f in $InputFiles) {
            if ($f -and (Test-Path -LiteralPath $f -PathType Leaf)) {
                $fileQueue.Add($f)
            } else {
                $invalidFiles += $f
            }
        }
        if ($invalidFiles.Count -gt 0 -or $fileQueue.Count -eq 0) {
            Write-Host "[错误] 拖入的文件路径无效或不存在：$($invalidFiles -join ', ')" -ForegroundColor Red
            Write-Host "[保护] 已拒绝回退读取旧剪贴板，且已撤下旧清单！" -ForegroundColor Yellow

            exit 1
        }
        foreach ($filePath in $fileQueue) {
            if ([IO.Path]::GetDirectoryName((Get-Item -LiteralPath $filePath).FullName) -eq $OutDir) {
                throw "请把输入图片放到输出目录外再处理。"
            }
            $rawImg = $null
            try {
                $rawImg = [System.Drawing.Image]::FromFile($filePath)
                $clone = New-Object System.Drawing.Bitmap($rawImg)
                $loadedImgs.Add(@{ Img = $clone; Label = "File$($loadedImgs.Count + 1)" })
            } catch {
                Write-Host "[错误] 无法解码图片文件：$filePath ($($_.Exception.Message))" -ForegroundColor Red

                exit 1
            } finally {
                if ($rawImg) { $rawImg.Dispose() }
            }
        }
    } else {
        # 无参双击模式：检查剪贴板是“图片”还是“复制的图片文件”
        if ([System.Windows.Forms.Clipboard]::ContainsImage()) {
            Write-Host "模式：读取剪贴板图片" -ForegroundColor Cyan
            $clipImg = [System.Windows.Forms.Clipboard]::GetImage()
            if ($null -eq $clipImg) {
                Write-Host "[错误] 剪贴板图片读取失败，请重新复制原图后重试。" -ForegroundColor Red

                exit 1
            }
            try {
                $clone = New-Object System.Drawing.Bitmap($clipImg)
                $loadedImgs.Add(@{ Img = $clone; Label = 'ClipboardImage' })
            } finally {
                $clipImg.Dispose()
            }
        } elseif ([System.Windows.Forms.Clipboard]::ContainsFileDropList()) {
            $drops = [System.Windows.Forms.Clipboard]::GetFileDropList()
            $validExts = @('.png', '.jpg', '.jpeg', '.bmp', '.gif', '.tif', '.tiff')
            $fileQueue = New-Object System.Collections.Generic.List[string]
            foreach ($d in $drops) {
                if ((Test-Path -LiteralPath $d -PathType Leaf) -and ($validExts -contains ([System.IO.Path]::GetExtension($d).ToLower()))) {
                    $fileQueue.Add($d)
                }
            }
            if ($fileQueue.Count -eq 0) {
                Write-Host "[错误] 剪贴板中是文件，但不是受支持的常见图片格式。" -ForegroundColor Red

                exit 2
            }
            Write-Host "模式：读取剪贴板复制的图片文件（共 $($fileQueue.Count) 个）" -ForegroundColor Cyan
            foreach ($filePath in $fileQueue) {
                if ([IO.Path]::GetDirectoryName((Get-Item -LiteralPath $filePath).FullName) -eq $OutDir) {
                    throw "请把输入图片放到输出目录外再处理。"
                }
                $rawImg = $null
                try {
                    $rawImg = [System.Drawing.Image]::FromFile($filePath)
                    $clone = New-Object System.Drawing.Bitmap($rawImg)
                    $loadedImgs.Add(@{ Img = $clone; Label = "File$($loadedImgs.Count + 1)" })
                } catch {
                    Write-Host "[错误] 无法解码剪贴板图片文件：$filePath ($($_.Exception.Message))" -ForegroundColor Red

                    exit 1
                } finally {
                    if ($rawImg) { $rawImg.Dispose() }
                }
            }
        } else {
            Write-Host "[错误] 未拖入图片，且剪贴板里当前没有图片！" -ForegroundColor Red
            Write-Host "用法1：直接把长截图文件拖到「开始.cmd」上" -ForegroundColor Yellow
            Write-Host "用法2：在微信/QQ/截屏里复制原图后，双击「开始.cmd」并选择剪贴板切片" -ForegroundColor Yellow

            exit 1
        }
    }

    # 只轮换本工具的数字文件。发现其他 PNG 时不删它，也不把它混进本轮。
    $oldImages = @(Get-ChildItem -LiteralPath $OutDir -Filter '*.png' -File -Force)
    foreach ($old in $oldImages) {
        if ($old.Name -notmatch '^\d{2,}\.png$' -or ($old.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "发现其他图片或链接，请先移出输出目录。$($old.Name)"
        }
    }
    foreach ($old in $oldImages) {
        Remove-Item -LiteralPath $old.FullName -ErrorAction Stop
    }

    foreach ($entry in $loadedImgs) {
        $imgIdx++
        Save-SlicedImage -Img $entry.Img -SourceLabel $entry.Label -ImgIndex $imgIdx -ManifestLines ([ref]$manifest) -TotalSlices ([ref]$totalSlices) -CreatedPngs ([ref]$createdPngs)
    }
} finally {
    foreach ($entry in $loadedImgs) {
        if ($entry.Img) { $entry.Img.Dispose() }
    }
}

$manifest += "总切片数: $totalSlices"
$manifestPath = Join-Path $OutDir 'manifest.txt'

# 严格核验目录内实际 PNG 集合与 manifest 记录的新增切片完全一致，防止残留旧 PNG 混入 OCR
$actualPngs = @(Get-ChildItem -LiteralPath $OutDir -Filter '*.png' -File -ErrorAction Stop | ForEach-Object { $_.Name } | Sort-Object)
$expectedPngs = @($createdPngs | Sort-Object)
if ($actualPngs.Count -ne $expectedPngs.Count -or (($actualPngs -join '|') -ne ($expectedPngs -join '|'))) {
    throw "磁盘图片与本次清单不一致，已停止发布。"
}

# 最后生成清单。只有看到成功提示后才能使用本次结果。
[System.IO.File]::WriteAllLines($manifestPath, $manifest, (New-Object System.Text.UTF8Encoding($false)))
Write-Host "已生成 $totalSlices 张切片。清单见 $manifestPath" -ForegroundColor Green

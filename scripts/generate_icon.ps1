# Generates high-DPI vector-rendered assets\shadowvault.png and multi-size assets\shadowvault.ico
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Drawing

$repoRoot = Split-Path -Parent $PSScriptRoot
$assetsDir = Join-Path $repoRoot "assets"
New-Item -ItemType Directory -Path $assetsDir -Force | Out-Null

function New-RoundedRectPath([float]$x, [float]$y, [float]$w, [float]$h, [float]$r) {
    $path = New-Object System.Drawing.Drawing2D.GraphicsPath
    $d = $r * 2
    $path.AddArc($x, $y, $d, $d, 180, 90)
    $path.AddArc($x + $w - $d, $y, $d, $d, 270, 90)
    $path.AddArc($x + $w - $d, $y + $h - $d, $d, $d, 0, 90)
    $path.AddArc($x, $y + $h - $d, $d, $d, 90, 90)
    $path.CloseFigure()
    return $path
}

function New-ShieldPath([float]$cx, [float]$cy, [float]$w, [float]$h) {
    $path = New-Object System.Drawing.Drawing2D.GraphicsPath
    $left = $cx - ($w / 2.0)
    $right = $cx + ($w / 2.0)
    $top = $cy - ($h / 2.0)
    $midY = $cy + ($h * 0.04)
    $bot = $cy + ($h / 2.0)

    $pts = @(
        (New-Object System.Drawing.PointF($cx, $top)),
        (New-Object System.Drawing.PointF($right, ($top + $h * 0.16))),
        (New-Object System.Drawing.PointF($right, $midY)),
        (New-Object System.Drawing.PointF($cx, $bot)),
        (New-Object System.Drawing.PointF($left, $midY)),
        (New-Object System.Drawing.PointF($left, ($top + $h * 0.16)))
    )
    $path.AddLine($pts[0], $pts[1])
    $path.AddLine($pts[1], $pts[2])
    $path.AddBezier(
        $pts[2],
        (New-Object System.Drawing.PointF($right, ($midY + $h * 0.24))),
        (New-Object System.Drawing.PointF(($cx + $w * 0.22), ($bot - $h * 0.06))),
        $pts[3]
    )
    $path.AddBezier(
        $pts[3],
        (New-Object System.Drawing.PointF(($cx - $w * 0.22), ($bot - $h * 0.06))),
        (New-Object System.Drawing.PointF($left, ($midY + $h * 0.24))),
        $pts[4]
    )
    $path.AddLine($pts[4], $pts[5])
    $path.CloseFigure()
    return $path
}

function Render-ShadowVaultIcon([int]$size) {
    $bmp = New-Object System.Drawing.Bitmap($size, $size, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $g.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality
    $g.Clear([System.Drawing.Color]::Transparent)

    $s = [float]$size
    $pad = $s * 0.055
    $tileSize = $s - ($pad * 2.0)
    $radius = $tileSize * 0.22

    # 1. Rounded dark obsidian-slate tile background
    $tilePath = New-RoundedRectPath $pad $pad $tileSize $tileSize $radius
    $bgBrush = New-Object System.Drawing.Drawing2D.LinearGradientBrush(
        (New-Object System.Drawing.PointF(0, 0)),
        (New-Object System.Drawing.PointF($s, $s)),
        [System.Drawing.Color]::FromArgb(255, 15, 23, 42),   # #0F172A
        [System.Drawing.Color]::FromArgb(255, 30, 41, 59)    # #1E293B
    )
    $g.FillPath($bgBrush, $tilePath)

    # Subtle cyan border glow on tile
    $borderPen = New-Object System.Drawing.Pen([System.Drawing.Color]::FromArgb(95, 56, 189, 248), [Math]::Max(1.0, $s * 0.018))
    $g.DrawPath($borderPen, $tilePath)

    # 2. Translucent "Shadow Copy" reflection shield offset behind main shield
    $shadowShield = New-ShieldPath ($s * 0.565) ($s * 0.455) ($s * 0.50) ($s * 0.56)
    $shadowBrush = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(55, 56, 189, 248))
    $g.FillPath($shadowBrush, $shadowShield)
    $shadowPen = New-Object System.Drawing.Pen([System.Drawing.Color]::FromArgb(110, 56, 189, 248), [Math]::Max(1.0, $s * 0.016))
    $g.DrawPath($shadowPen, $shadowShield)

    # 3. Primary Vault Shield (electric cyan -> deep sky blue gradient)
    $mainShield = New-ShieldPath ($s * 0.465) ($s * 0.515) ($s * 0.52) ($s * 0.58)
    $shieldBrush = New-Object System.Drawing.Drawing2D.LinearGradientBrush(
        (New-Object System.Drawing.PointF(($s * 0.20), ($s * 0.20))),
        (New-Object System.Drawing.PointF(($s * 0.75), ($s * 0.85))),
        [System.Drawing.Color]::FromArgb(255, 56, 189, 248),  # #38BDF8
        [System.Drawing.Color]::FromArgb(255, 2, 132, 199)    # #0284C7
    )
    $g.FillPath($shieldBrush, $mainShield)

    # Inner dark vault cutout
    $innerShield = New-ShieldPath ($s * 0.465) ($s * 0.515) ($s * 0.41) ($s * 0.46)
    $innerBrush = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(235, 11, 18, 32))
    $g.FillPath($innerBrush, $innerShield)

    # 4. Stacked SSD / Drive layers inside the vault shield
    $barW = $s * 0.24
    $barH = $s * 0.068
    $barX = ($s * 0.465) - ($barW / 2.0)
    $barR = $barH * 0.35

    $barBrush1 = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(255, 125, 211, 252))
    $barBrush2 = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(255, 56, 189, 248))
    $barBrush3 = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(255, 14, 165, 233))

    $b1 = New-RoundedRectPath $barX ($s * 0.385) $barW $barH $barR
    $b2 = New-RoundedRectPath $barX ($s * 0.480) $barW $barH $barR
    $b3 = New-RoundedRectPath $barX ($s * 0.575) $barW $barH $barR
    $g.FillPath($barBrush1, $b1)
    $g.FillPath($barBrush2, $b2)
    $g.FillPath($barBrush3, $b3)

    # Activity LED dots on the right end of each drive layer
    if ($size -ge 32) {
        $dotSize = [Math]::Max(2.0, $s * 0.028)
        $dotX = $barX + $barW - ($dotSize * 1.9)
        $ledGreen = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(255, 34, 197, 94))
        $ledDark = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(255, 15, 23, 42))
        $g.FillEllipse($ledGreen, $dotX, ($s * 0.385 + ($barH - $dotSize) / 2.0), $dotSize, $dotSize)
        $g.FillEllipse($ledDark, $dotX, ($s * 0.480 + ($barH - $dotSize) / 2.0), $dotSize, $dotSize)
        $g.FillEllipse($ledDark, $dotX, ($s * 0.575 + ($barH - $dotSize) / 2.0), $dotSize, $dotSize)
        $ledGreen.Dispose(); $ledDark.Dispose()
    }

    $g.Dispose()
    $bgBrush.Dispose(); $borderPen.Dispose(); $shadowBrush.Dispose(); $shadowPen.Dispose()
    $shieldBrush.Dispose(); $innerBrush.Dispose(); $barBrush1.Dispose(); $barBrush2.Dispose(); $barBrush3.Dispose()
    return $bmp
}

# Save 256x256 master PNG
$masterPngPath = Join-Path $assetsDir "shadowvault.png"
$masterBmp = Render-ShadowVaultIcon 256
$masterBmp.Save($masterPngPath, [System.Drawing.Imaging.ImageFormat]::Png)
$masterBmp.Dispose()

# Build multi-resolution Windows ICO (16, 32, 48, 64, 128, 256) with embedded PNG frames
$sizes = @(16, 32, 48, 64, 128, 256)
$pngBlobs = @()
foreach ($sz in $sizes) {
    $b = Render-ShadowVaultIcon $sz
    $ms = New-Object System.IO.MemoryStream
    $b.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
    $pngBlobs += ,($ms.ToArray())
    $ms.Dispose()
    $b.Dispose()
}

$icoPath = Join-Path $assetsDir "shadowvault.ico"
$fs = [System.IO.File]::Create($icoPath)
$bw = New-Object System.IO.BinaryWriter($fs)
# ICONDIR header: reserved=0 (2), type=1 (2), count (2)
$bw.Write([uint16]0)
$bw.Write([uint16]1)
$bw.Write([uint16]$sizes.Count)

$offset = 6 + (16 * $sizes.Count)
for ($i = 0; $i -lt $sizes.Count; $i++) {
    $sz = $sizes[$i]
    $blob = $pngBlobs[$i]
    $dimByte = if ($sz -ge 256) { [byte]0 } else { [byte]$sz }
    $bw.Write($dimByte)            # width
    $bw.Write($dimByte)            # height
    $bw.Write([byte]0)             # color count
    $bw.Write([byte]0)             # reserved
    $bw.Write([uint16]1)           # planes
    $bw.Write([uint16]32)          # bit count
    $bw.Write([uint32]$blob.Length)
    $bw.Write([uint32]$offset)
    $offset += $blob.Length
}
foreach ($blob in $pngBlobs) {
    $bw.Write($blob)
}
$bw.Flush()
$bw.Dispose()
$fs.Dispose()

Write-Output "Generated: $masterPngPath"
Write-Output "Generated: $icoPath ($((Get-Item $icoPath).Length) bytes)"

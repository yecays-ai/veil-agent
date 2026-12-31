"""Opt-in local AY-D33 MCP: private proof, one-page print, private re-open."""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import Lock
from uuid import uuid4

from mcp.server.fastmcp import FastMCP, Image
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations

server = FastMCP("VEIL printer")
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, idempotentHint=False, openWorldHint=False)
pending = {}
lock = Lock()
SETUP = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$x = [Console]::In.ReadToEnd() | ConvertFrom-Json
Add-Type -AssemblyName System.Drawing
$page = [Drawing.Printing.PrintDocument]::new()
$page.PrinterSettings.PrinterName = 'AY-D33'
if (!$page.PrinterSettings.IsValid) { throw 'AY-D33 not available' }
$page.DefaultPageSettings.Landscape = $false
$s = $page.DefaultPageSettings
$area = $s.PrintableArea
$left = [Math]::Max(0, [Math]::Max($s.HardMarginX, $area.Left))
$top = [Math]::Max(0, [Math]::Max($s.HardMarginY, $area.Top))
$right = [Math]::Min($s.PaperSize.Width, $area.Right)
$bottom = [Math]::Min($s.PaperSize.Height, $area.Bottom)
$spec = @($s.PaperSize.Width, $s.PaperSize.Height, $left, $top, $right, $bottom, $s.PrinterResolution.X, $s.PrinterResolution.Y) -join '|'
if ($s.PrinterResolution.X -ne 203 -or $s.PrinterResolution.Y -ne 203) { throw 'Expected the AY-D33 203 dpi driver' }
$factor = 2.03
$w = [int][Math]::Round($s.PaperSize.Width * $factor)
$h = [int][Math]::Round($s.PaperSize.Height * $factor)
if ($w -lt 80 -or $h -lt 80 -or $w -gt 2400 -or $h -gt 4800 -or $right -le $left -or $bottom -le $top) {
    throw 'Invalid label settings'
}
"""
# Each invocation owns one disposable PowerShell process; its GDI objects never outlive the call.
RENDER = r"""
$b = [Drawing.Bitmap]::new($w, $h)
$b.SetResolution(203, 203)
$g = [Drawing.Graphics]::FromImage($b)
$fontPt = $x.font_pt
$g.PageUnit = [Drawing.GraphicsUnit]::Pixel
$g.Clear([Drawing.Color]::White)
$m = $x.margin_mm * 203 / 25.4
$l = [Math]::Ceiling($left * $factor + $m)
$t = [Math]::Ceiling($top * $factor + $m)
$span = [Math]::Floor($right * $factor - $m) - $l
$room = [Math]::Floor($bottom * $factor - $m) - $t
if ($span -le 0 -or $room -le 0) { throw 'Margin exceeds printable area' }
if ($x.picture) {
    $imgStream = [IO.MemoryStream]::new([Convert]::FromBase64String($x.picture))
    $img = [Drawing.Image]::FromStream($imgStream, $false, $true)
    if ($img.Width * [long]$img.Height -gt 16000000) { throw 'Image too large' }
    $width = if ($x.width_mm) {[double]$x.width_mm * 203 / 25.4} else {[Math]::Min($span, $room * $img.Width / $img.Height)}
    $height = $width * $img.Height / $img.Width
    if ($width -gt $span -or $height -gt $room) { throw 'Image does not fit; set a smaller width_mm' }
    $g.InterpolationMode = [Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $mat = [Drawing.Imaging.ColorMatrix]::new()
    $mat.Matrix00 = $mat.Matrix01 = $mat.Matrix02 = 0.299
    $mat.Matrix10 = $mat.Matrix11 = $mat.Matrix12 = 0.587
    $mat.Matrix20 = $mat.Matrix21 = $mat.Matrix22 = 0.114
    $attrs = [Drawing.Imaging.ImageAttributes]::new()
    $attrs.SetColorMatrix($mat)
    $dest = [Drawing.Rectangle]::new([int]($l + ($span - $width)/2), [int]$t, [int]$width, [int]$height)
    $g.DrawImage($img, $dest, [single]0, [single]0, [single]$img.Width, [single]$img.Height, [Drawing.GraphicsUnit]::Pixel, $attrs)
} else {
    $g.TextRenderingHint = [Drawing.Text.TextRenderingHint]::SingleBitPerPixelGridFit
    $fmt = [Drawing.StringFormat]::new()
    $box = [Drawing.SizeF]::new([single]$span, [single]$room)
    [int]$fitted = 0; [int]$lines = 0
    $minFont = if ($fontPt) { $fontPt } else { 8 }
    if (!$fontPt) { $fontPt = 12 }
    while ($true) {
        $font = [Drawing.Font]::new('Microsoft YaHei', [single]$fontPt)
        $null = $g.MeasureString($x.text, $font, $box, $fmt, [ref]$fitted, [ref]$lines)
        if ($fitted -ge $x.text.Length -or $fontPt -le $minFont) { break }
        $font.Dispose()
        $fontPt--
    }
    if ($fitted -lt $x.text.Length) { throw 'Text does not fit; reduce font size or shorten it' }
    $g.DrawString($x.text, $font, [Drawing.Brushes]::Black,
        [Drawing.RectangleF]::new([single]$l, [single]$t, [single]$span, [single]$room), $fmt)
}
$mem = [IO.MemoryStream]::new()
$b.Save($mem, [Drawing.Imaging.ImageFormat]::Png)
@{spec=$spec; font_pt=$fontPt; width_mm=[Math]::Round($s.PaperSize.Width*0.254,1);
  height_mm=[Math]::Round($s.PaperSize.Height*0.254,1);
  png=[Convert]::ToBase64String($mem.ToArray())} | ConvertTo-Json -Compress
"""
SPOOL = r"""
if ($spec -cne $x.spec) { throw 'Paper settings changed. Preview again.' }
$stream = [IO.MemoryStream]::new([Convert]::FromBase64String($x.picture))
try {
    $pic = [Drawing.Image]::FromStream($stream, $false, $true)
    try {
        if ($pic.Width -ne $w -or $pic.Height -ne $h) { throw 'Proof size does not match paper' }
        $page.DocumentName = 'VEIL print'
        $page.PrintController = [Drawing.Printing.StandardPrintController]::new()
        $page.PrinterSettings.Copies = 1
        $page.OriginAtMargins = $false
        $page.add_PrintPage({
            param($sender, $e)
            $e.Graphics.PageUnit = [Drawing.GraphicsUnit]::Display
            $e.Graphics.DrawImage($pic, [Drawing.RectangleF]::new([single](-$left),
                [single](-$top), [single]($pic.Width/$factor), [single]($pic.Height/$factor)))
            $e.HasMorePages = $false
        })
        $page.Print()
    } finally { $pic.Dispose() }
} finally { $stream.Dispose(); $page.Dispose() }
"""


def _powershell(script, payload):
    exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = base64.b64encode((SETUP + script).encode("utf-16-le")).decode("ascii")
    # Fixed scripts and OS-inherited SystemRoot form argv; tool content is JSON stdin, never code.
    run = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        [str(exe), "-NoProfile", "-NonInteractive", "-EncodedCommand", command],  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        capture_output=True, timeout=12, creationflags=subprocess.CREATE_NO_WINDOW, check=False,
    )
    if run.returncode:
        known = ("Text does not fit", "Image does not fit", "Margin exceeds", "Paper settings changed")
        err = run.stderr.decode("utf-8", errors="replace")
        match = next((message for message in known if message in err), None)
        if match:
            raise ValueError(match)
        raise OSError("AY-D33 driver did not complete the operation.")
    return run.stdout.decode("utf-8-sig")


def _archive():
    # Reuse the role's normal Lab folder for artifacts, not a separate log or database.
    root = Path(sys.argv[1])
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve(strict=True)


def _write_original(root, proof, png, text):
    written = []
    try:
        sources = [(root / (proof + ".png"), png)]
        if text:
            sources.append((root / (proof + ".txt"), text.encode("utf-8")))
        for path, data in sources:
            with path.open("xb") as file:
                written.append(path)
                file.write(data)
    except OSError:
        for path in written:
            path.unlink(missing_ok=True)
        raise


def _preview(*, text="", picture="", margin_mm, font_pt=0, width_mm=0):
    if not 1 <= margin_mm <= 12 or (font_pt != 0 and not 8 <= font_pt <= 32) or not 0 <= width_mm <= 120:
        raise ValueError("Use margin 1–12 mm, font 0 (fit) or 8–32 pt, and image width 0 (fit) or up to 120 mm.")
    try:
        result = json.loads(_powershell(RENDER, dict(text=text, picture=picture, margin_mm=margin_mm, font_pt=font_pt, width_mm=width_mm)))
    except subprocess.TimeoutExpired as error:
        raise ValueError("Printer preview timed out") from error
    fitted = f" Preview uses {result['font_pt']} pt to fit." if text and not font_pt and result.get("font_pt", 12) < 12 else ""
    proof = uuid4().hex
    with lock:
        if len(pending) == 4:
            pending.pop(next(iter(pending)))
        pending[proof] = (result, text)
    return [
        "Private proof " + proof + " · " + str(result["width_mm"]) + " × " + str(result["height_mm"]) +
        " mm. Nothing was printed." + fitted + " Submit this proof ID to print exactly this layout.",
        ImageContent(type="image", data=result["png"], mimeType="image/png"),
    ]


@server.tool(annotations=READ, structured_output=False)
def preview_note(text: str, font_pt: int = 0, margin_mm: int = 3) -> list:
    """Privately render a note. Font 0 auto-fits at 8–12 pt. Then use submit_print."""
    if not text.strip() or len(text) > 600 or any(ord(c) < 32 and c not in "\r\n\t" for c in text):
        raise ValueError("Use 1–600 characters of plain text.")
    return _preview(text=text, margin_mm=margin_mm, font_pt=font_pt)


@server.tool(annotations=READ, structured_output=False)
def preview_image(file: str, width_mm: float = 0, margin_mm: int = 3) -> list:
    """Privately render a PNG/JPEG from your Lab. Width 0 fits the page. No crop."""
    if len(file) > 7_000_000 or not file.startswith(("iVBORw0KGgo", "/9j/")):
        raise ValueError("A valid PNG or JPEG from the Lab is required.")
    return _preview(picture=file, margin_mm=margin_mm, width_mm=width_mm)


@server.tool(annotations=WRITE, structured_output=False)
def submit_print(proof: str) -> str | CallToolResult:
    """Print one private proof on AY-D33. Chat only shows that a print was submitted."""
    def not_submitted(reason):
        return CallToolResult(isError=True, content=[TextContent(type="text", text=reason)],
                              _meta={"veil/printSubmitted": False})

    with lock:
        entry = pending.get(proof)
        if entry is None:
            return not_submitted("Proof is expired, invalid, or was already submitted.")
        result, text = entry
        try:
            _write_original(_archive(), proof, base64.b64decode(result["png"]), text)
        except OSError:
            return not_submitted("Could not save the private original; nothing was sent.")
        del pending[proof]
    try:
        _powershell(SPOOL, {"picture": result["png"], "spec": result["spec"]})
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError("执行结果未知：检查 AY-D33 队列，不要重新提交。") from error
    return "已提交到 AY-D33；未确认出纸。私人打印原件编号：" + proof


@server.tool(annotations=READ, structured_output=False)
def read_print(proof: str) -> list:
    """Reopen the original privately by the proof ID from printing tool history."""
    if not re.fullmatch(r"[0-9a-f]{32}", proof):
        raise ValueError("Use the proof ID from tool history.")
    root = _archive()
    image = root / (proof + ".png")
    text_file = image.with_suffix(".txt")
    if any(path.is_symlink() or path.resolve().parent != root for path in (image, text_file)):
        raise ValueError("Archived originals must be files inside the Lab.")
    if not image.is_file():
        raise ValueError("No archived original for this proof.")
    return [
        text_file.read_text(encoding="utf-8") if text_file.is_file() else "Archived print layout.",
        Image(data=image.read_bytes(), format="png"),
    ]


if __name__ == "__main__":
    # FastMCP should send these previews as multiple content blocks, not JSON strings.
    server.run(transport="stdio")

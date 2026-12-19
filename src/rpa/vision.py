"""Read only calibrated crops of a window. Pixel coordinates start at the top left."""

from collections.abc import Callable
from io import BytesIO

from PIL import Image, ImageChops


class DesktopBlocked(RuntimeError):
    """A visual or window identity check could not prove it was safe to act."""


class LowConfidence(DesktopBlocked):
    """Vision returned text below the confidence floor; a different scale may still read it.

    ``lines`` keeps the low-confidence reading itself. Only the title check may use it,
    and only for an exact match against the allow-listed title.
    """

    def __init__(self, message: str, lines: list[str] | None = None,
                 readings: list[list[str]] | None = None):
        super().__init__(message)
        self.lines = list(lines or [])
        self.readings = list(readings or [])


Recognizer = Callable[[Image.Image], list[str]]


def recognize(image: Image.Image) -> list[str]:
    """Use only each observation's first candidate, in reading order."""
    import Foundation
    import Vision

    png = BytesIO()
    image.save(png, format="PNG")
    data = Foundation.NSData.dataWithBytes_length_(png.getvalue(), png.tell())
    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setRecognitionLanguages_(["zh-Hans", "en-US"])
    request.setUsesLanguageCorrection_(False)
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, Foundation.NSDictionary.dictionary())
    ok, error = handler.performRequests_error_([request], None)
    if not ok or error:
        raise DesktopBlocked("Vision 无法读取截图")
    lines = []
    low = False
    for observation in request.results():
        candidates = observation.topCandidates_(1)
        if not candidates:
            raise LowConfidence("文字识别置信度过低")
        low = low or candidates[0].confidence() < 0.6
        box = observation.boundingBox()
        lines.append((-box.origin.y, box.origin.x, str(candidates[0].string())))
    ordered = [value for _, _, value in sorted(lines)]
    if low:
        raise LowConfidence("文字识别置信度过低", ordered)
    return ordered


def _read_scaled(image: Image.Image, reader: Recognizer, scales) -> list[str]:
    """Return the first confident, non-empty reading across scales.

    An empty or low-confidence reading falls back to the next scale: short names often
    vanish when enlarged and only read at original size. If every scale was low-confidence,
    the last LowConfidence is raised; any other failure propagates at once.
    """
    low: list[list[str]] = []
    for scale in scales:
        enlarged = (image if scale == 1 else image.resize(
            (image.width * scale, image.height * scale), Image.Resampling.LANCZOS
        ))
        try:
            lines = reader(enlarged)
        except LowConfidence as exc:
            low.append(exc.lines)
            continue
        if lines:
            return lines
    if low:
        raise LowConfidence("文字识别置信度过低", readings=low)
    return []


def read_exact(
    image: Image.Image, expected: str, reader: Recognizer = recognize, *, scales=(4, 2, 1)
) -> bool:
    """Never repair or trim a mismatched name: the first confident reading decides.

    Vision 对全角「～」等符号常给低置信度，即使逐字读对。所有尺度都偏低时，只有某个
    读数与 expected 逐字完全相同才算通过；一个都对不上，照旧以「置信度过低」拦截。
    """
    wanted = expected.split("\n")
    try:
        lines = _read_scaled(image, reader, scales)
    except LowConfidence as exc:
        if any(reading == wanted for reading in exc.readings):
            return True
        raise
    return bool(lines) and lines == wanted


def _title_matches(lines: list[str], expected: str) -> bool:
    """空白不参与比较：OCR 读不准空格。收件人核对同样按去空白后的名字查重。"""
    import re

    def squash(text: str) -> str:
        return re.sub(r"\s+", "", text)

    if [squash(line) for line in lines] == [squash(line) for line in expected.split("\n")]:
        return True
    if len(lines) == 1 and "\n" not in expected:
        m = re.match(r"^(.*?)\s*[(（]\d+[)）]$", lines[0])
        return bool(m) and squash(m.group(1)) == squash(expected)
    return False


def read_title(
    image: Image.Image, expected: str, reader: Recognizer = recognize, *, scales=(4, 2, 1)
) -> bool:
    """标题核对：群聊标题栏带尾部成员数「群名 (N)」。单行标题允许匹配 expected 或
    「expected (数字)」；其余一律精确匹配，绝不修整不相符的名字。

    任一尺度读出高置信度结果，就只按它判定。所有尺度都偏低时（Vision 对中文常给 0.3），
    低置信度读数只有与白名单标题完全一致才放行；一个都对不上就照旧以「置信度过低」拦截。
    """
    try:
        lines = _read_scaled(image, reader, scales)
    except LowConfidence as exc:
        if any(_title_matches(r, expected) for r in exc.readings if r):
            return True
        raise
    return bool(lines) and _title_matches(lines, expected)


def title_margins(image: Image.Image) -> bool:
    """A cropped prefix must not pass as a complete title. Require clear space on both sides."""
    w, h = image.size
    margin = max(2, min(w // 8, h // 3))
    if w <= 2 * margin:
        return False
    return all(blank_editor(image.crop(box)) for box in (
        (0, 0, margin, h), (w - margin, 0, w, h),
    ))


def green_button(image: Image.Image) -> bool:
    """Require WeChat green across the button interior, on both sides of its label."""
    if image.width < 12 or image.height < 8:
        return False
    rgb = image.convert("RGB")
    for x in (0.14, 0.20, 0.80, 0.86):
        for y in (0.35, 0.5, 0.65):
            r, g, b = rgb.getpixel((int(rgb.width * x), int(rgb.height * y)))
            if not (r <= 90 and 142 <= g <= 225 and 50 <= b <= 155
                    and g - r >= 65 and g - b >= 52):
                return False
    return True


# 输入框获得焦点但没有内容时，微信显示的灰色占位提示（不是草稿）。
# 文案随最近使用的指点设备变化：触控板或鼠标（程序的全局点击会让它显示「鼠标」）。
COMPOSER_PLACEHOLDERS = ("长按触控板 语音输入", "长按鼠标 语音输入")
# 占位提示是暗灰字（实测与背景亮度差约 45），正常文字约 224。超过此值一律视为真文字。
_PLACEHOLDER_MAX_CONTRAST = 120


def placeholder_only(
    image: Image.Image, caret_width: int = 0, reader: Recognizer = recognize,
    placeholders: tuple[str, ...] = COMPOSER_PLACEHOLDERS,
) -> bool:
    """输入框里只有微信的灰色占位提示（可带一根闪烁光标）时返回 True。

    两个条件同时满足才算空：除光标外没有任何高对比度像素；读出的文字去掉空格后
    与某条占位提示完全一致。低置信度读数同样只接受完全一致。
    """
    rgb = image.convert("RGB")
    background = rgb.getpixel((rgb.width - 1, rgb.height - 1))
    diff = ImageChops.difference(rgb, Image.new("RGB", rgb.size, background)).convert("L")
    bright = diff.point(lambda v: 255 if v > _PLACEHOLDER_MAX_CONTRAST else 0).getbbox()
    if bright is not None:
        if bright[2] - bright[0] > caret_width:
            return False
        rgb = rgb.copy()
        rgb.paste(background, bright)
    if diff.getbbox() is None:
        return False
    wanted = {p.replace(" ", "") for p in placeholders}

    def matches(lines: list[str]) -> bool:
        return len(lines) == 1 and lines[0].replace(" ", "") in wanted

    try:
        return matches(_read_scaled(rgb, reader, (4, 2, 1)))
    except LowConfidence as exc:
        return any(matches(r) for r in exc.readings if r)


def blank_editor(image: Image.Image, caret_width: int = 0) -> bool:
    """Require a plain, empty editor. Frames, thumbnails and existing text block input."""
    rgb = image.convert("RGB")
    if all(high - low <= 4 for low, high in rgb.getextrema()):
        return True
    if not caret_width:
        return False
    background = Image.new("RGB", rgb.size, rgb.getpixel((rgb.width - 1, rgb.height - 1)))
    marks = ImageChops.difference(rgb, background).getbbox()
    return marks is not None and marks[2] - marks[0] <= caret_width

"""Read only calibrated crops of a window. Pixel coordinates start at the top left."""

from collections.abc import Callable
from io import BytesIO

from PIL import Image, ImageChops


class DesktopBlocked(RuntimeError):
    """A visual or window identity check could not prove it was safe to act."""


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
    for observation in request.results():
        candidates = observation.topCandidates_(1)
        if not candidates or candidates[0].confidence() < 0.6:
            raise DesktopBlocked("文字识别置信度过低")
        box = observation.boundingBox()
        lines.append((-box.origin.y, box.origin.x, str(candidates[0].string())))
    return [value for _, _, value in sorted(lines)]


def read_exact(
    image: Image.Image, expected: str, reader: Recognizer = recognize, *, scales=(4, 2, 1)
) -> bool:
    """Only an empty reading permits fallback. Never repair or trim a mismatched name."""
    for scale in scales:
        enlarged = (image if scale == 1 else image.resize(
            (image.width * scale, image.height * scale), Image.Resampling.LANCZOS
        ))
        lines = reader(enlarged)
        if lines:
            return lines == expected.split("\n")
    return False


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

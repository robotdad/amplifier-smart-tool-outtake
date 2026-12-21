"""Local printed-word recognition, similarity tracking and paper restoration."""

from fractions import Fraction

import av
from PIL import Image, ImageDraw, ImageFont

from .media import FORMATS
from .models import OuttakeError


def dependencies():
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise OuttakeError(
            "MISSING_PREREQUISITE",
            "Surface tracking needs the surface extra.",
            "Install outtake[surface].",
        ) from exc
    return cv2, np


def frames(path, stream_info, begin, end, budget):
    options = {"protocol_whitelist": "file", "format_whitelist": FORMATS}
    with av.open(str(path), options=options) as container:
        stream = container.streams[stream_info["index"]]
        container.seek(int(begin / float(stream.time_base)), stream=stream)
        for frame in container.decode(stream):
            budget.check()
            if frame.pts is None:
                continue
            at = float(frame.pts * frame.time_base)
            if at + 1e-7 < begin:
                continue
            if at + 1e-7 >= end:
                break
            if frame.rotation:
                raise OuttakeError(
                    "SURFACE_UNSUPPORTED",
                    "Rotated source metadata is unsupported.",
                    "Use upright footage.",
                )
            yield at, frame


def fail(message):
    raise OuttakeError(
        "SURFACE_UNCERTAIN", message, "Choose a shorter shot or name the printed word."
    )


def recognize(images, original, budget):
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as exc:
        raise OuttakeError(
            "MISSING_PREREQUISITE",
            "Local word recognition is unavailable.",
            "Install outtake[surface].",
        ) from exc

    cv, np = dependencies()
    reader = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
    found = {}
    observations = {}
    # Several moments cover reveals without attempting OCR on every frame.
    for idx in sorted(set(np.linspace(0, len(images) - 1, min(9, len(images)), dtype=int))):
        budget.check()
        gray = cv.imdecode(images[idx], cv.IMREAD_GRAYSCALE)
        rows, _ = reader(cv.cvtColor(gray, cv.COLOR_GRAY2BGR))
        seen = set()
        for corners, word, score in rows or []:
            word = word.strip()
            key = word.casefold()
            if not word or score < 0.85 or (original and key != original.casefold()):
                continue
            if key in seen:
                fail("The same word appears in two places.")
            seen.add(key)
            observations.setdefault(key, []).append(idx)
            points = np.float32(corners)
            area = abs(cv.contourArea(points))
            if key not in found or area > found[key][0]:
                found[key] = area, idx, points, word
    if len(found) != 1:
        names = ", ".join(value[3] for value in list(found.values())[:6])
        fail("Which printed word? I could read " + names if names else "I couldn't read that word.")
    key, detection = next(iter(found.items()))
    return *detection[1:], observations[key]


def track(path, info, plan, original, text, budget):
    cv, np = dependencies()
    from .media import video_stream

    if plan.end - plan.start > 12.001:
        fail("Choose up to twelve seconds for a moving word.")
    stream = video_stream(info)
    origin = float(stream.get("start_time", 0))
    images, times = [], []
    total_bytes = 0
    for at, frame in frames(path, stream, origin + plan.start, origin + plan.end, budget):
        width = min(960, frame.width)
        height = round(frame.height * width / frame.width)
        gray = frame.reformat(width=width, height=height, format="gray").to_ndarray()
        encoded = cv.imencode(".jpg", gray, [cv.IMWRITE_JPEG_QUALITY, 92])[1]
        total_bytes += encoded.nbytes
        if len(images) >= 750 or total_bytes > min(96 << 20, budget.limits.max_temporary_bytes):
            fail("This shot has too many frames to track.")
        images.append(encoded)
        times.append(round(at - origin, 7))
    if len(images) < 2:
        fail("The shot needs at least two frames.")
    anchor, corners, word, observations = recognize(images, original, budget)
    reference = cv.imdecode(images[anchor], cv.IMREAD_GRAYSCALE)
    x, y, w, h = cv.boundingRect(corners)
    patch = reference[y : y + h, x : x + w]
    # OCR boxes include generous margins. Tighten around dark ink on light stock.
    _, ink = cv.threshold(patch, 0, 255, cv.THRESH_BINARY_INV | cv.THRESH_OTSU)
    if not 0.025 < np.mean(ink > 0) < 0.55:
        fail("The lettering needs a plain, light background.")
    dx, dy, iw, ih = cv.boundingRect(ink)
    cx, cy = x + dx + iw / 2, y + dy + ih / 2
    w, h = iw + 6, ih + 6
    template = cv.getRectSubPix(reference, (w, h), (cx, cy))
    samples = {}

    def save(i, px, py, scale, angle):
        samples[i] = dict(
            time=times[i],
            x=px / width,
            y=py / height,
            width=w * scale / width,
            height=h * scale / height,
            angle=angle,
        )

    save(anchor, cx, cy, 1, 0)
    for direction in (-1, 1):
        px, py, scale, angle = cx, cy, 1.0, 0.0
        for i in range(anchor + direction, len(images) if direction > 0 else -1, direction):
            budget.check()
            gray = cv.imdecode(images[i], cv.IMREAD_GRAYSCALE)
            radius = int(max(50, height * 0.12, w * scale))
            left, top = max(0, int(px - radius)), max(0, int(py - radius))
            search = gray[top : int(py + radius) + 1, left : int(px + radius) + 1]
            best = None
            for size in np.clip(scale * np.array([0.88, 1, 1.13]), 0.22, 3):
                for tilt in (angle - 5, angle, angle + 5):
                    if abs(tilt) > 65:
                        continue
                    matrix = cv.getRotationMatrix2D(((w - 1) / 2, (h - 1) / 2), tilt, size)
                    bw = max(4, int(abs(matrix[0, 0]) * w + abs(matrix[0, 1]) * h))
                    bh = max(4, int(abs(matrix[0, 1]) * w + abs(matrix[0, 0]) * h))
                    if bw >= search.shape[1] or bh >= search.shape[0]:
                        continue
                    matrix[:, 2] += [(bw - w) / 2, (bh - h) / 2]
                    ref = cv.warpAffine(template, matrix, (bw, bh), borderMode=cv.BORDER_REPLICATE)
                    _, score, _, loc = cv.minMaxLoc(
                        cv.matchTemplate(search, ref, cv.TM_CCOEFF_NORMED)
                    )
                    if best is None or score > best[0]:
                        best = score, left + loc[0] + bw / 2, top + loc[1] + bh / 2, size, tilt
            if best is None or best[0] < 0.52:
                break
            _, px, py, scale, angle = best
            save(i, px, py, scale, angle)
    if not all(idx in samples for idx in observations) or len(samples) < min(5, len(images)):
        fail("I could read the word but couldn't follow its motion.")
    return dict(
        source_sha256=plan.source.sha256,
        original=word,
        text=text,
        samples=[samples[i] for i in sorted(samples)],
    )


def paint(rgb, sample, text):
    cv, np = dependencies()
    height, width = rgb.shape[:2]
    w, h = sample.width * width, sample.height * height
    # The tracked ink rectangle is the known printable area on a moving surface.
    pw, ph = 256, 96
    scale = h / 32
    erase = min(220, max(4, round(w / scale)))
    matrix = cv.getRotationMatrix2D((pw / 2, ph / 2), sample.angle, scale)
    matrix[:, 2] += [sample.x * width - pw / 2, sample.y * height - ph / 2]
    patch = cv.warpAffine(
        rgb,
        matrix,
        (pw, ph),
        flags=cv.INTER_LINEAR | cv.WARP_INVERSE_MAP,
        borderMode=cv.BORDER_REPLICATE,
    )
    x = (pw - erase) // 2
    y = (ph - 32) // 2
    left = np.median(patch[y : y + 32, x - 3 : x], axis=1)
    right = np.median(patch[y : y + 32, x + erase : x + erase + 3], axis=1)
    alpha = np.linspace(0, 1, erase)[None, :, None]
    patch[y : y + 32, x : x + erase] = left[:, None] * (1 - alpha) + right[:, None] * alpha
    mask = Image.new("L", (pw, ph))
    ImageDraw.Draw(mask).rectangle((x, y, x + erase - 1, y + 31), fill=255)
    image = Image.fromarray(patch)
    draw = ImageDraw.Draw(mask)
    for size in range(42, 5, -1):
        font = ImageFont.load_default(size=size)
        ink_left, ink_top, ink_right, ink_bottom = draw.textbbox((0, 0), text, font=font)
        if ink_right - ink_left <= erase - 2 and ink_bottom - ink_top <= 30:
            break
    else:
        fail("That replacement is too long to read on the surface.")
    center = (round((pw - ink_left - ink_right) / 2), round((ph - ink_top - ink_bottom) / 2))
    for plane, fill in ((image, (24, 21, 22)), (mask, 255)):
        ImageDraw.Draw(plane).text(center, text, fill=fill, font=font)
    # Premultiply before resampling to preserve soft boundaries.
    opacity = np.asarray(mask, dtype=np.float32) / 255
    color = np.asarray(image) * opacity[:, :, None]
    corners = np.float32([[[0, 0], [pw, 0], [pw, ph], [0, ph]]])
    x, y, bw, bh = cv.boundingRect(cv.transform(corners, matrix))
    left, top = max(0, x - 1), max(0, y - 1)
    region = rgb[top : min(height, y + bh + 1), left : min(width, x + bw + 1)]
    if region.size:
        matrix[:, 2] -= [left, top]
        size = region.shape[1], region.shape[0]
        a = cv.warpAffine(opacity, matrix, size)[:, :, None]
        layer = cv.warpAffine(color, matrix, size)
        region[:] = np.clip(region * (1 - a) + layer, 0, 255)
    return rgb


def composite_video(path, stream, plan, first, origin, target, budget):
    import bisect

    surface = plan.surface_text
    times = [s.time for s in surface.samples]
    with av.open(str(target), "w", format="nut") as output:
        dest = output.add_stream("ffv1", rate=Fraction(stream["avg_frame_rate"]))
        dest.width, dest.height = stream["width"], stream["height"]
        dest.pix_fmt = "bgr0"
        dest.codec_context.time_base = Fraction(1, 1000000)
        for at, frame in frames(path, stream, first, plan.end + origin, budget):
            budget.check(target.parent)
            t = at - origin
            idx = bisect.bisect_left(times, t - 1e-6)
            if idx < len(times) and abs(times[idx] - t) < 1e-5:
                rgb = paint(frame.to_ndarray(format="rgb24"), surface.samples[idx], surface.text)
                frame = av.VideoFrame.from_ndarray(rgb, format="rgb24")
            frame.pts = round((at - first) * 1000000)
            frame.time_base = Fraction(1, 1000000)
            for packet in dest.encode(frame):
                output.mux(packet)
            if plan.format == "png":
                break
        for packet in dest.encode():
            output.mux(packet)

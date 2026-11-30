import hashlib
import io
import math
import os
import shutil
import tempfile
from functools import lru_cache
from pathlib import Path
from threading import Lock
from urllib.request import urlopen


FLOW_LOGO_RATIOS = {"16:9": (16, 9), "9:16": (9, 16)}
FLOW_LOGO_REGIONS = {
    "16:9": (1222 / 1376, 614 / 768, 1273 / 1376, 665 / 768),
    "9:16": (614 / 768, 1222 / 1376, 665 / 768, 1273 / 1376),
}
# Contour measured from the bundled Flow logo samples on a 51-pixel grid.
FLOW_STAR_OUTLINE = (
    (25, 0), (27, 4), (29, 8), (32, 12), (35, 16), (41, 20),
    (50, 24), (50, 26), (45, 28), (38, 32), (33, 36), (30, 40),
    (28, 44), (26, 50), (24, 50), (22, 44), (20, 40), (17, 36),
    (12, 32), (5, 28), (0, 26), (0, 24), (10, 20), (15, 16),
    (19, 12), (21, 8), (23, 4),
)
MODEL_URL = "https://github.com/Sanster/models/releases/download/add_big_lama/big-lama.pt"
MODEL_MD5 = "e3aa4aaa15225a33ec84f9f4bc47e500"
model_load_lock = Lock()


def valid_region(region):
    if not isinstance(region, (list, tuple)) or len(region) != 4:
        return False
    if not all(type(value) in (int, float) and 0 <= value <= 1 for value in region):
        return False
    left, top, right, bottom = region
    return right - left >= 0.002 and bottom - top >= 0.002


@lru_cache(maxsize=1)
def load_model():
    import torch

    if not torch.cuda.is_available():
        raise RuntimeError("Xóa logo cần GPU NVIDIA và PyTorch CUDA. Python hiện chưa nhận CUDA.")
    device = torch.device("cuda")
    custom_model = os.environ.get("LAMA_MODEL")
    checkpoint = Path(custom_model) if custom_model else Path(torch.hub.get_dir()) / "checkpoints" / "big-lama.pt"
    if custom_model and not checkpoint.is_file():
        raise FileNotFoundError(f"Không tìm thấy model LaMa: {checkpoint}")
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    if not checkpoint.is_file():
        with tempfile.NamedTemporaryFile(dir=checkpoint.parent, suffix=".partial", delete=False) as handle:
            temporary = Path(handle.name)
        try:
            with urlopen(MODEL_URL, timeout=30) as response, temporary.open("wb") as handle:
                shutil.copyfileobj(response, handle)
            with temporary.open("rb") as handle:
                if hashlib.file_digest(handle, "md5").hexdigest() != MODEL_MD5:
                    raise RuntimeError("File model LaMa tải về không hợp lệ")
            temporary.replace(checkpoint)
        finally:
            temporary.unlink(missing_ok=True)
    return torch.jit.load(str(checkpoint), map_location=device).eval(), device


def ratio_matches(width, height, ratio):
    rw, rh = FLOW_LOGO_RATIOS[ratio]
    return abs(width * rh / (height * rw) - 1) <= 0.01


def clean_image_bytes(image_data, regions, jpeg=False):
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(image_data)) as original:
        image = ImageOps.exif_transpose(original).convert("RGB")
    ratio = next((ratio for ratio in FLOW_LOGO_RATIOS if ratio_matches(*image.size, ratio)), None)
    region = regions.get(ratio, FLOW_LOGO_REGIONS.get(ratio))
    if not valid_region(region):
        return None
    result = io.BytesIO()
    fill_logo_region(image, region).save(result, format="JPEG" if jpeg else "PNG")
    return result.getvalue()


def clean_image(source, destination, ratio, region, model_state=None):
    from PIL import Image, ImageOps

    with Image.open(source) as original:
        image = ImageOps.exif_transpose(original).convert("RGB")
    width, height = image.size
    if not ratio_matches(width, height, ratio):
        raise ValueError(f"Ảnh Flow {width}×{height} không đúng tỷ lệ {ratio}")
    image = fill_logo_region(image, region, model_state)
    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".tmp", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        image.save(temporary, format="JPEG" if destination.suffix.lower() == ".jpg" else "PNG")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def flow_star_mask(size, region):
    from PIL import Image, ImageDraw, ImageFilter

    width, height = size
    left, top, right, bottom = region
    ratio = next((ratio for ratio in FLOW_LOGO_RATIOS if ratio_matches(width, height, ratio)), None)
    if ratio is None:
        raise ValueError("Mặt nạ ngôi sao chỉ hỗ trợ ảnh 16:9 và 9:16")
    sample_left, sample_top, sample_right, sample_bottom = FLOW_LOGO_REGIONS[ratio]
    if left <= sample_left and top <= sample_top and right >= sample_right and bottom >= sample_bottom:
        left, top, right, bottom = FLOW_LOGO_REGIONS[ratio]

    scale = min(width, height) / 768
    star_width = max(1, round(min((right - left) * width, 51 * scale)))
    star_height = max(1, round(min((bottom - top) * height, 51 * scale)))
    x = round(((left + right) * width - star_width) / 2)
    y = round(((top + bottom) * height - star_height) / 2)
    margin = max(1, math.ceil(2 * scale))
    tile = Image.new("L", (star_width + 2 * margin, star_height + 2 * margin))
    points = [
        (margin + round(px * (star_width - 1) / 50), margin + round(py * (star_height - 1) / 50))
        for px, py in FLOW_STAR_OUTLINE
    ]
    ImageDraw.Draw(tile).polygon(points, fill=255)
    mask = Image.new("L", size)
    mask.paste(tile.filter(ImageFilter.MaxFilter(2 * margin + 1)), (x - margin, y - margin))
    return mask


def fill_logo_region(image, region, model_state=None):
    import numpy as np
    import torch
    from PIL import Image

    width, height = image.size
    mask = flow_star_mask(image.size, region)
    pad = ((0, -height % 8), (0, -width % 8))
    pixels = np.pad(np.asarray(image), (*pad, (0, 0)), mode="symmetric")
    mask_pixels = np.pad(np.asarray(mask), pad, mode="symmetric")
    if model_state is None:
        with model_load_lock:
            model_state = load_model()
    model, device = model_state
    with torch.inference_mode():
        image_tensor = torch.from_numpy(pixels).permute(2, 0, 1)[None].to(device).float() / 255
        mask_tensor = torch.from_numpy(mask_pixels)[None, None].to(device).float() / 255
        prediction = model(image_tensor, mask_tensor)[0, :, :height, :width]
        fill = Image.fromarray(prediction.permute(1, 2, 0).mul(255).clamp(0, 255).byte().cpu().numpy())
    image.paste(fill, mask=mask)
    return image

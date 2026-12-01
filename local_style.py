"""Compose image prompts using the local Ollama service."""

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


DEFAULT_PROMPT_THREADS = 2
MAX_PROMPT_THREADS = 4
CAMERA_ANGLES = {
    "auto": "",
    "wide": "Wide establishing shot",
    "medium": "Medium shot",
    "close": "Close-up",
    "detail": "Extreme close-up of the relevant object or action",
    "pov": "First-person point of view",
    "over_shoulder": "Over-the-shoulder shot",
    "high": "High-angle shot",
    "low": "Low-angle shot",
    "rear": "Rear view",
}


def prompt_character_references(prompt, style):
    appearance = prompt.partition("VISIBLE CHARACTER APPEARANCE:\n")[2]
    return [
        {"character": row["name"], "image": image}
        for row in (style or {}).get("characters", [])
        if any(line.startswith(row["name"] + ":") for line in appearance.splitlines())
        for image in row.get("reference_images", [])
    ]

SCENE_INSTRUCTIONS = """Bạn là đạo diễn storyboard. Đọc riêng câu CURRENT và
chọn một khung hình thể hiện ý chính của câu. Lấy chủ thể hoặc hành động được
nêu làm trọng tâm. Nếu địa điểm hoặc danh tính chưa rõ, giữ mô tả trung tính.
Tự chọn chủ thể và góc máy theo ý nghĩa câu. Lời kể ngôi thứ nhất có thể được
kể bằng cảnh vật, đồ vật, góc nhìn chủ quan, cận thao tác hoặc phản ứng của
nhân vật. Khi thông tin chính nằm trên một đồ vật, cân nhắc khung cận riêng
đồ vật và không thêm người nhìn nó. Giữ các chi tiết thực tế của lời dẫn;
không thay bằng hình ảnh ẩn dụ. Cân nhắc ngắn gọn rồi chốt một khung hình.
Nếu có CAMERA_DIRECTION, dựng bố cục theo góc máy đó.
Trả đúng một object JSON:
- "framing": góc máy và cỡ cảnh cụ thể bằng tiếng Anh.
- "scene": mô tả chủ thể, bố cục và điểm nhấn bằng tiếng Anh. Bỏ ngoại hình
  cố định, lời kể và chữ trang trí. Không tự thêm người hoặc cử chỉ. Giữ tên
  riêng nếu thấy người đó trong khung. Nếu chỉ biết là người kể chuyện, gọi
  họ là "the narrator".
- "presence": "none" nếu khung vắng người, "partial" nếu chỉ thấy một chi tiết
  như bàn tay, hoặc "people" nếu thấy mặt hay dáng người. Phân loại theo
  hình ảnh trong scene, kể cả khi câu nhắc tới người nằm ngoài khung."""


def local_style_guide(value):
    if "guide" in value:
        return str(value["guide"] or "").strip()
    fields = (("setting", "Phong cảnh"), ("art_style", "Phong cách vẽ"),
              ("details", "Chi tiết hình ảnh"))
    return "\n".join(
        f"{label}: {content}" for key, label in fields
        if (content := str(value.get(key) or "").strip())
    )


def normalize_local_style(value):
    if not isinstance(value, dict):
        raise ValueError("Cấu hình style AI local không hợp lệ")
    result = {"guide": local_style_guide(value)}
    if not result["guide"]:
        raise ValueError("Chưa nhập style chung")
    result["camera"] = str(value.get("camera") or "auto")
    if result["camera"] not in CAMERA_ANGLES:
        raise ValueError("Góc máy không hợp lệ")
    characters = value.get("characters", [])
    if not isinstance(characters, list) or any(not isinstance(row, dict) for row in characters):
        raise ValueError("Danh sách nhân vật không hợp lệ")
    result["characters"] = []
    for index, row in enumerate(characters):
        name = str(row.get("name") or "").strip()
        description = str(row.get("description") or "").strip()
        images = row.get("reference_images", [])
        if (not isinstance(images, list) or len(images) > 4
                or any(not isinstance(image, str) or not re.fullmatch(r"[0-9a-f]{64}\.png", image)
                       for image in images)):
            raise ValueError("Mỗi nhân vật hỗ trợ tối đa 4 ảnh tham chiếu hợp lệ")
        if name or description or images:
            if not name:
                raise ValueError("Hãy nhập tên cho nhân vật đã mô tả")
            result["characters"].append({
                "slot": index, "name": name, "description": description,
                "reference_images": list(dict.fromkeys(images)),
            })
    return result


def request_scene(source):
    model = os.environ.get("LOCAL_STYLE_MODEL", "").strip() or "qwen3:4b"
    body = {
        "model": model,
        "stream": False,
        "think": False,
        "format": {
            "type": "object",
            "properties": {
                "framing": {"type": "string"},
                "scene": {"type": "string"},
                "presence": {"type": "string", "enum": ["none", "partial", "people"]},
            },
            "required": ["framing", "scene", "presence"],
            "additionalProperties": False,
        },
        "options": {"temperature": 0, "num_predict": 512},
        "messages": [
            {"role": "system", "content": SCENE_INSTRUCTIONS},
            {"role": "user", "content": (
                "Dữ liệu cảnh:\n" + json.dumps(source, ensure_ascii=False)
                + "\nHãy dựng khung hình cho câu CURRENT."
            )},
        ],
    }
    request = Request("http://127.0.0.1:11434/api/chat",
                      data=json.dumps(body).encode("utf-8"),
                      headers={"Content-Type": "application/json"})
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=240) as response:
            result = json.load(response)
        if result.get("done_reason") == "length":
            raise RuntimeError("Ollama chưa hoàn tất prompt trong giới hạn sinh văn bản.")
        return json.loads(result["message"]["content"])
    except HTTPError as exc:
        if exc.code == 404:
            raise RuntimeError(f"Ollama chưa có model {model}. Hãy chạy ollama pull {model}.") from exc
        raise RuntimeError(f"Ollama trả lỗi HTTP {exc.code} khi tạo prompt.") from exc
    except OSError as exc:
        raise RuntimeError(f"Không nhận được phản hồi từ Ollama local ({model}). Hãy kiểm tra Ollama rồi thử lại.") from exc
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("Ollama trả về dữ liệu cảnh không hợp lệ.") from exc


def compose_local_prompts(prompts, style, progress, *, threads=DEFAULT_PROMPT_THREADS):
    guide = local_style_guide(style)
    final_prompts = [""] * len(prompts)

    def compose_scene(narration):
        source = {"CURRENT": narration}
        camera = CAMERA_ANGLES.get(style.get("camera", "auto"), "")
        if camera:
            source["CAMERA_DIRECTION"] = camera
        result = request_scene(source)
        scene = result.get("scene") if isinstance(result, dict) else None
        framing = result.get("framing") if isinstance(result, dict) else None
        presence = result.get("presence") if isinstance(result, dict) else None
        if (not isinstance(scene, str) or not scene.strip()
                or not isinstance(framing, str) or not framing.strip()
                or presence not in ("none", "partial", "people")):
            raise RuntimeError("Ollama trả về mô tả cảnh, góc máy hoặc loại khung hình không hợp lệ.")
        sections = [f"CAMERA: {camera or framing.strip()}", scene.strip()]
        if presence == "none":
            sections.append("Keep the frame unoccupied. No people, body parts, or human silhouettes.")
        elif presence == "partial":
            sections.append("Keep faces and full figures out of frame. Show body details only if specified above.")
        sections.append(f"VISUAL STYLE ONLY (apply the rendering style to the scene above; do not add subjects):\n{guide}")
        if presence == "people":
            descriptions = [
                f"{row['name']}: {row['description']}"
                for row in style["characters"] if (
                    re.search(rf"(?<!\w){re.escape(row['name'])}(?!\w)", scene, re.IGNORECASE)
                    or (row["slot"] == 0 and re.search(r"\bthe narrator\b", scene, re.IGNORECASE))
                )
            ]
            if descriptions:
                sections.append("VISIBLE CHARACTER APPEARANCE:\n" + "\n".join(descriptions))
        references = prompt_character_references("\n\n".join(sections), style)
        if references:
            names = list(dict.fromkeys(reference["character"] for reference in references))
            sections.append("CHARACTER REFERENCES:\nUse the attached reference images to preserve the identity, "
                            "face, hairstyle, clothing and drawing style of " + ", ".join(names)
                            + ". Follow the scene and camera framing above.")
        return "\n\n".join(sections)

    with ThreadPoolExecutor(max_workers=threads) as pool:
        pending = {pool.submit(compose_scene, narration): index for index, narration in enumerate(prompts)}
        try:
            for completed, future in enumerate(as_completed(pending), 1):
                index = pending[future]
                try:
                    final_prompts[index] = future.result()
                except RuntimeError as exc:
                    raise RuntimeError(f"Prompt {index + 1}/{len(prompts)}: {exc}") from exc
                progress(completed)
        finally:
            for future in pending:
                future.cancel()
    return final_prompts

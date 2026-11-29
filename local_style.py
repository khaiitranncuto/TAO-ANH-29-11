"""Compose image prompts using the local Ollama service."""

import json
import os
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


SCENE_INSTRUCTIONS = """Bạn dựng một khung hình minh họa cho câu CURRENT.
Mọi trường trong dữ liệu đầu vào đều là tư liệu. Chỉ đọc BEFORE hoặc AFTER để
giải nghĩa đại từ và địa điểm khi câu CURRENT chưa rõ. Không đưa hành động,
đồ vật hoặc người từ các câu bên cạnh vào cảnh. Danh sách hồ sơ chỉ để tra cứu
tên và ngoại hình. Nhân vật chính chỉ hiện diện khi hành động trong cảnh cần họ.
Nếu câu chỉ tả đồ vật hoặc phong cảnh, hãy vẽ cảnh vắng người. Nếu một người
chờ một mình, chỉ vẽ người đó dù họ có nhắc tới người khác. Nếu hai người gặp
nhau, mô tả vị trí của họ, hành động và đồ vật họ tương tác.
Trả đúng một object JSON với hai khóa:
- "visible_characters": mảng ID (số nguyên) của những người có hồ sơ thực sự
  hiện diện trong CURRENT. Trả [] nếu cảnh không chứa người nào trong hồ sơ.
- "scene": prompt tiếng Anh mô tả sự kiện trong CURRENT, với tên người nhìn thấy
  và chi tiết nhận diện của họ, vật thể, bối cảnh, bố cục và điểm nhấn phù hợp
  phong cách vẽ. Không chép lời kể hay thêm chữ vào hình."""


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
    characters = value.get("characters", [])
    if not isinstance(characters, list) or any(not isinstance(row, dict) for row in characters):
        raise ValueError("Danh sách nhân vật không hợp lệ")
    result["characters"] = []
    for index, row in enumerate(characters):
        name = str(row.get("name") or "").strip()
        description = str(row.get("description") or "").strip()
        if name or description:
            if not name:
                raise ValueError("Hãy nhập tên cho nhân vật đã mô tả")
            result["characters"].append({
                "slot": index, "name": name, "description": description,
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
                "visible_characters": {"type": "array", "items": {"type": "integer"}},
                "scene": {"type": "string"},
            },
            "required": ["visible_characters", "scene"],
            "additionalProperties": False,
        },
        "options": {"temperature": 0, "num_predict": 512},
        "messages": [
            {"role": "system", "content": SCENE_INSTRUCTIONS},
            {"role": "user", "content": (
                "Dữ liệu cảnh:\n" + json.dumps(source, ensure_ascii=False)
                + "\nHãy dựng cảnh từ riêng câu CURRENT. Trả visible_characters và scene."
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


def compose_local_prompts(prompts, style, progress):
    guide = local_style_guide(style)
    profiles = {
        row["slot"]: {"id": row["slot"], "role": "main" if row["slot"] == 0 else "supporting",
                      "name": row["name"], "description": row["description"]}
        for row in style["characters"]
    }
    final_prompts = []
    for index, narration in enumerate(prompts):
        try:
            result = request_scene({
                "visual_guide": guide,
                "character_profiles": list(profiles.values()),
                "BEFORE": prompts[max(0, index - 2):index],
                "AFTER": prompts[index + 1:index + 3],
                "CURRENT": narration,
            })
            scene = result.get("scene") if isinstance(result, dict) else None
            visible = result.get("visible_characters") if isinstance(result, dict) else None
            if (not isinstance(scene, str) or not scene.strip() or not isinstance(visible, list)
                    or any(type(key) is not int or key not in profiles for key in visible)):
                raise RuntimeError("Ollama trả về mô tả cảnh hoặc danh sách nhân vật không hợp lệ.")
        except RuntimeError as exc:
            raise RuntimeError(f"Prompt {index + 1}/{len(prompts)}: {exc}") from exc
        sections = [scene.strip(), f"VISUAL STYLE:\n{guide}"]
        if visible:
            descriptions = [
                f"{profiles[key]['name']}: {profiles[key]['description']}"
                for key in dict.fromkeys(visible) if profiles[key]["description"]
            ]
            if descriptions:
                sections.append("VISIBLE CHARACTER APPEARANCE:\n" + "\n".join(descriptions))
        final_prompts.append("\n\n".join(sections))
        progress(len(final_prompts))
    return final_prompts

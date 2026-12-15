"""通用 AI 對話助手的核心邏輯（不依賴 Streamlit，方便測試）：
讀檔（PDF / Word / Excel / PowerPoint / CSV / 文字 / 圖片）、資料檢索、Groq 呼叫、語音。"""
import base64
import csv
import io
import re

DEFAULT_MODELS = ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
VISION_DEFAULT = "qwen/qwen3.8-27b"  # llama-4-scout 已於 2026-07 下線，qwen3.8 是目前可讀圖的模型
VISION_HINTS = ("scout", "maverick", "vision", "llama-4", "llava", "pixtral", "-vl", "qwen3.8")

IMG_EXT = {"png", "jpg", "jpeg", "webp", "gif", "bmp"}
MAX_STORE_CHARS = 600_000        # 單一檔案最多保留的文字量
MAX_IMAGES = 3                   # 每次最多送給視覺模型的圖片數（qwen3.8 上限 3 張）

DEFAULT_PROMPT = """你是一位友善、博學、細心的 AI 助手。使用繁體中文（台灣用語），像朋友一樣自然對話，回答清楚、有條理，需要時舉例說明。
我可能會附上文件、表格、程式碼或圖片：請認真閱讀，回答時指出依據來自哪個檔案（以及頁碼或段落）；資料裡沒寫的內容要誠實說「資料中沒有」，不要編造。與附件無關的一般問題，可以直接用你的知識回答。不確定的事就說不確定。"""


def is_vision_model(name):
    return any(h in name.lower() for h in VISION_HINTS)


def order_models(models):
    """把推薦模型排前面，避免下拉選單預設選到字母排序第一個的冷門/企業版模型。"""
    preferred = [m for m in DEFAULT_MODELS if m in models]
    rest = [m for m in models if m not in preferred]
    return preferred + rest


# ───────── 讀檔 ─────────
def decode_bytes(data):
    for enc in ("utf-8-sig", "utf-8", "cp950", "big5", "utf-16"):
        try: return data.decode(enc)
        except Exception: pass
    return data.decode("latin-1", errors="replace")


def _result(kind, segments=None, images=None, note=""):
    kept, total = [], 0
    for lab, t in (segments or []):
        if not t or not t.strip() or total >= MAX_STORE_CHARS:
            continue
        t = t[:MAX_STORE_CHARS - total]
        kept.append((lab, t)); total += len(t)
    return {"kind": kind, "segments": kept, "images": images or [], "note": note,
            "chars": total}


def read_pdf(data):
    import pdfplumber
    segs, pages = [], 0
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        pages = len(pdf.pages)
        for i, p in enumerate(pdf.pages, 1):
            segs.append((f"第 {i} 頁", p.extract_text() or ""))
        if sum(len(t.strip()) for _, t in segs) < 30:        # 掃描型 PDF：轉成圖片交給視覺模型
            imgs = []
            for p in pdf.pages[:MAX_IMAGES]:
                buf = io.BytesIO(); p.to_image(resolution=110).original.convert("RGB").save(buf, "JPEG", quality=85)
                imgs.append(buf.getvalue())
            return _result("pdf", [], imgs, f"沒有可擷取的文字（掃描檔？），已把前 {len(imgs)} 頁轉成圖片，需要視覺模型才讀得懂。")
    return _result("pdf", segs, note=f"{pages} 頁")


def read_docx(data):
    from docx import Document
    doc = Document(io.BytesIO(data))
    paras = [p.text for p in doc.paragraphs if p.text.strip()]
    segs = [("內文", "\n".join(paras))]
    for n, t in enumerate(doc.tables, 1):
        rows = [" | ".join(c.text.strip().replace("\n", " ") for c in r.cells) for r in t.rows]
        segs.append((f"表格 {n}", "\n".join(rows)))
    return _result("docx", segs)


def read_xlsx(data, max_rows=300, max_cols=30):
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    segs, cut = [], False
    for ws in wb.worksheets:
        lines = []
        for r, row in enumerate(ws.iter_rows(values_only=True), 1):
            if r > max_rows: cut = True; break
            cells = ["" if v is None else str(v) for v in row[:max_cols]]
            if any(cells): lines.append("\t".join(cells))
        segs.append((f"工作表「{ws.title}」", "\n".join(lines)))
    return _result("xlsx", segs, note=f"每個工作表只讀前 {max_rows} 列" if cut else "")


def read_pptx(data):
    from pptx import Presentation
    segs = []
    for i, s in enumerate(Presentation(io.BytesIO(data)).slides, 1):
        texts = [sh.text_frame.text for sh in s.shapes if getattr(sh, "has_text_frame", False) and sh.text_frame.text.strip()]
        segs.append((f"投影片 {i}", "\n".join(texts)))
    return _result("pptx", segs)


def read_csv(data, delim=",", max_rows=300):
    text = decode_bytes(data)
    rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    body = "\n".join(delim.join(r) for r in rows[:max_rows + 1])
    return _result("csv", [("表格", body)], note=f"共 {len(rows)} 列，只讀前 {max_rows} 列" if len(rows) > max_rows + 1 else f"共 {len(rows)} 列")


def read_text(data):
    text = decode_bytes(data)
    if "\x00" in text[:2000] or sum(c.isprintable() or c in "\n\r\t" for c in text[:2000]) < 0.9 * max(1, len(text[:2000])):
        return _result("binary", note="無法辨識的二進位格式，沒有讀取")
    return _result("text", [("內容", text)])


def read_file(name, data):
    """依副檔名讀取任何檔案。回傳 {kind, segments[(標籤, 文字)], images[bytes], note, chars}。讀取失敗不會丟例外。"""
    ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
    try:
        if ext in IMG_EXT:
            from PIL import Image
            Image.open(io.BytesIO(data)).verify()
            return _result("image", images=[data])
        if ext == "pdf": return read_pdf(data)
        if ext == "docx": return read_docx(data)
        if ext in ("xlsx", "xlsm"): return read_xlsx(data)
        if ext == "pptx": return read_pptx(data)
        if ext == "csv": return read_csv(data)
        if ext == "tsv": return read_csv(data, "\t")
        if ext in ("doc", "xls", "ppt"): return _result("binary", note=f"舊版 .{ext} 格式不支援，請另存成 .{ext}x")
        return read_text(data)
    except Exception as e:
        return _result("error", note=f"讀取失敗：{type(e).__name__}: {str(e)[:120]}")


# ───────── 圖片 ─────────
def prep_image(data, max_side=1280):
    """縮小並轉成 JPEG（Groq 對圖片大小有限制），回傳 bytes。"""
    from PIL import Image
    im = Image.open(io.BytesIO(data))
    if getattr(im, "is_animated", False): im.seek(0)
    im = im.convert("RGB"); im.thumbnail((max_side, max_side))
    for q in (85, 70, 55):
        buf = io.BytesIO(); im.save(buf, "JPEG", quality=q)
        if buf.tell() < 3_000_000: break
    return buf.getvalue()


def image_part(data):
    return {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(data).decode()}}


# ───────── 檢索 / 組裝資料 ─────────
def split_chunks(text, size=800):
    parts = [p.strip() for p in re.split(r"(?<=[。！？!?；;])|\n+", text) if p and p.strip()]
    chunks, buf = [], ""
    for p in (x[i:i + size] for x in parts for i in range(0, len(x), size)):
        if buf and len(buf) + len(p) + 1 > size: chunks.append(buf); buf = ""
        buf = f"{buf}\n{p}" if buf else p
    return chunks + ([buf] if buf else [])


def build_context(docs, query, budget=8000):
    """docs: [{name, segments}]。資料不超過 budget 就全帶；超過就先挑和問題最相關的段落，再用各檔案的開頭補滿。
    回傳 (文字, 帶入段數, 總段數, 來源清單[{label, text}])。"""
    items = []                              # (doc序, 段序, 標籤, 文字)
    for di, d in enumerate(docs):
        k = 0
        for lab, t in d["segments"]:
            for c in split_chunks(t):
                items.append((di, k, f"{d['name']}・{lab}", c)); k += 1
    total = len(items)
    if not items: return "", 0, 0, []
    if sum(len(x[3]) for x in items) <= budget:
        chosen = list(range(total))
    else:
        chosen, used = [], 0
        try:
            from sklearn.feature_extraction.text import TfidfVectorizer
            vec = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 3), sublinear_tf=True)
            mat = vec.fit_transform([x[3] for x in items])
            sc = (mat @ vec.transform([query or ""]).T).toarray().ravel()
            ranked = [int(i) for i in sc.argsort()[::-1] if sc[int(i)] > 0]
        except Exception:
            ranked = []
        for i in ranked:                    # 先放最相關的，最多佔 65%
            if used + len(items[i][3]) > budget * 0.65: continue
            chosen.append(i); used += len(items[i][3])
        firsts = {}                         # 再由各檔案的開頭補滿
        for i, x in enumerate(items): firsts.setdefault(x[0], []).append(i)
        queue = [lst for lst in firsts.values()]
        while queue and used < budget:
            for lst in list(queue):
                if not lst: queue.remove(lst); continue
                i = lst.pop(0)
                if i in chosen: continue
                if used + len(items[i][3]) > budget: queue.remove(lst); continue
                chosen.append(i); used += len(items[i][3])
        chosen.sort()
    out, sources = [], []
    for i in chosen:
        di, _, lab, text = items[i]
        out.append(f"[{lab}]\n{text}")
        sources.append({"label": lab, "text": text})
    return "\n\n".join(out), len(chosen), total, sources


# ───────── API Key（客戶自帶，BYOK）─────────
def clean_api_key(raw):
    """去除貼上時常見的空白與引號。"""
    return (raw or "").strip().strip('"').strip("'").strip()


def validate_api_key_format(key):
    """回傳錯誤訊息或 None。只做格式檢查，不連網。"""
    if not key:
        return "請先貼上你的 Groq API Key。"
    if not key.startswith("gsk_") or len(key) < 20:
        return "格式不對：Groq API Key 以 gsk_ 開頭，請確認有完整複製。"
    if any(c.isspace() for c in key):
        return "Key 裡面有空白，請重新複製一次。"
    return None


def redact_secrets(text):
    """顯示或記錄錯誤前，遮掉任何疑似 API Key 的字串。"""
    t = str(text or "")
    t = re.sub(r"gsk_[A-Za-z0-9_\-]+", "gsk_***", t)
    t = re.sub(r"AIza[0-9A-Za-z_\-]{20,}", "AIza***", t)
    t = re.sub(r"AQ\.[A-Za-z0-9_\-]{20,}", "AQ.***", t)
    t = re.sub(r"sk-or-[A-Za-z0-9_\-]+", "sk-or-***", t)
    return t


def friendly_error(e, model="", provider="groq"):
    """把 API 例外翻成客戶看得懂的提示，不外洩原始例外內容。provider 決定訊息裡的供應商名字。"""
    status = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
    name = type(e).__name__
    label = PROVIDERS.get(provider, {}).get("label", provider) if "PROVIDERS" in globals() else provider
    if status in (401, 403) or "Authentication" in name or "Permission" in name:
        return f"你的 {label} API Key 無效或已被撤銷。請確認 Key 是否貼錯供應商，或建立一支新的 Key 再貼上。"
    if status == 429 or "RateLimit" in name:
        if provider == "gemini":
            return "Gemini 免費額度已達上限（每分鐘或每天請求數）。請稍後再試，或改用 Groq。"
        if provider == "openrouter":
            return "OpenRouter 免費模型目前被限流（上游暫時拒絕）。請稍後再試，或改用 Groq。"
        return "你的 Groq 帳號已達速率或額度上限。請稍後再試，或到 Groq Console 查看用量。"
    if isinstance(e, UnicodeEncodeError):
        return "請求標頭含有非 ASCII 字元，請求還沒送出就失敗了。請更新到最新版 App（已修正標頭）再試。"
    msg = str(e).lower()
    if "decommission" in msg or "model_not_found" in msg or "does not exist" in msg:
        return "這個模型已下線或你的帳號不能用。請在左側換一個模型（建議 openai/gpt-oss-20b）。"
    if status == 413 or "too large" in msg or "context" in msg and "length" in msg:
        return "這次帶入的資料太長，超過模型或免費額度上限。請把左側「每次帶入的資料量」調低再試。"
    if status == 402:
        return "OpenRouter 帳戶餘額異常（可能為負數），免費模型也無法使用。請到 OpenRouter 檢查餘額。"
    if status == 404:
        return "模型不存在或已下線。請在左側換一個模型。"
    if status == 400 or "BadRequest" in name:
        return "請求被模型拒絕（可能是模型不支援圖片，或內容太長）。請換一個模型或縮短資料後再試。"
    if status and status >= 500:
        if provider == "gemini":
            return "Gemini 服務目前過載（503），請稍後再試，或改用 Groq。你的訊息已保留，不用重打。"
        return f"{label}服務暫時異常，請稍後再試。你的訊息已保留，不用重打。"
    if "Timeout" in name or "Connection" in name:
        return ("連線逾時或網路異常（該供應商回應太慢）。你的訊息已保留，不用重打；"
                "若只有 Gemini 逾時，改用 Groq 通常能馬上回答。")
    return "發生未預期的錯誤，請再試一次；若持續發生，請更換 Key 或模型。"


def error_detail(e, model=""):
    """給使用者截圖回報用的錯誤細節（已遮掉 Key）。"""
    status = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
    return redact_secrets(f"model={model} status={status} {type(e).__name__}: {str(e)[:300]}")


# ───────── 供應商（Groq / Gemini / OpenRouter，皆為 OpenAI 相容 API）─────────
PROVIDERS = {
    "groq": {
        "label": "Groq（免費、免卡）",
        "base_url": "https://api.groq.com/openai/v1",
        "key_prefix": "gsk_",
        "key_url": "https://console.groq.com/keys",
        "key_hint": "gsk_...",
        "text_models": ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"],
        "vision_models": ["qwen/qwen3.8-27b"],
        "default_budget": 3000, "max_images": 3,
        "privacy": "免費額度：每分鐘約 8000 token、每天 1000 次請求。",
    },
    "gemini": {
        "label": "Gemini（Google AI Studio 免費層、免卡）",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "key_prefix": "AQ.",
        "key_url": "https://aistudio.google.com/app/apikey",
        "key_hint": "AQ.Ab...（新版）或 AIza...（舊版）",
        "text_models": ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3-flash-preview"],
        "vision_models": ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3-flash-preview"],
        "default_budget": 6000, "max_images": 4,
        "privacy": "免費層內容可能被 Google 用來改善產品，敏感文件請改用其他供應商。",
    },
    "openrouter": {
        "label": "OpenRouter（免費 :free 模型、免卡）",
        "base_url": "https://openrouter.ai/api/v1",
        "key_prefix": "sk-or-",
        "key_url": "https://openrouter.ai/keys",
        "key_hint": "sk-or-v1-...",
        "text_models": ["google/gemma-4-31b-it:free", "nvidia/nemotron-3-ultra-550b-a55b:free", "openrouter/free"],
        "vision_models": ["nvidia/nemotron-3.5-super-vl:free", "google/gemma-4-31b-it:free"],
        "default_budget": 6000, "max_images": 4,
        "privacy": "免費模型每天 50 次請求（曾買過 10 美元額度則 1000 次/日）；部分免費模型可能記錄內容。",
    },
}


OPENROUTER_KNOWN_FREE = {
    "nvidia/nemotron-3-ultra-550b-a55b:free", "nvidia/nemotron-3.5-lightning:free",
    "nvidia/nemotron-3.5-super-vl:free", "google/gemma-4-31b-it:free",
    "google/gemma-4-26b-a4b-it:free", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
    "openrouter/free", "recursive/flint-v1.1:free", "particle-ai/particle-1:free",
    "liquid/lfm-3-1.7b:free",
}


def validate_provider_key(provider, key):
    """回傳錯誤訊息或 None。"""
    cfg = PROVIDERS[provider]
    if not key:
        return f"請先貼上你的 {cfg['label']} API Key。"
    if provider == "gemini":
        if key.startswith("ya29."):
            return "你貼的是 OAuth 存取權杖（ya29. 開頭），不是 API Key。請到 AI Studio 建立 API Key。"
        if key.startswith("AQ."):
            if len(key) < 40:
                return f"Gemini Key 太短：AQ. 開頭的新版 Key 約 53 個字元，你貼的是 {len(key)} 個字元，請確認有完整複製。"
            return None
        if key.startswith("AIza"):
            if len(key) != 39:
                return f"Gemini Key 長度不對：AIza 開頭的舊版 Key 應為 39 個字元，你貼的是 {len(key)} 個字元，請確認有完整複製。"
            return None
        return "格式不對：Gemini Key 以 AQ.（新版）或 AIza（舊版）開頭，請確認有完整複製。"
    if not key.startswith(cfg["key_prefix"]) or len(key) < 20:
        return f"格式不對：{cfg['label']} 的 Key 以 {cfg['key_prefix']} 開頭，請確認有完整複製。"
    if any(c.isspace() for c in key):
        return "Key 裡面有空白，請重新複製一次。"
    return None


def verify_key(provider, api_key):
    """連線驗證：回傳 (models 或 None, 錯誤訊息或 None)。"""
    import requests
    if provider == "gemini":
        try:
            r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                             headers={"x-goog-api-key": api_key}, timeout=15)
            if r.status_code in (400, 401, 403):
                return None, ("Gemini Key 無效或權限不足。請確認是 AI Studio 建立的 Key（AQ. 新版或 AIza 舊版），"
                              "而不是 OAuth 權杖（ya29. 開頭）。")
            r.raise_for_status()
            pref = PROVIDERS["gemini"]["text_models"]
            try:
                avail = [m.get("name", "").removeprefix("models/")
                         for m in r.json().get("models", [])
                         if "generateContent" in (m.get("supportedGenerationMethods") or [])]
                live = [m for m in pref if m in avail] + [m for m in avail if m not in pref]
                return (live or pref), None
            except Exception:
                return pref, None
        except requests.RequestException as e:
            return None, friendly_error(e, provider=provider)
    if provider == "openrouter":
        try:
            r = requests.get("https://openrouter.ai/api/v1/auth/key",
                             headers={"Authorization": f"Bearer {api_key}"}, timeout=15)
            if r.status_code in (401, 403):
                return None, "OpenRouter Key 無效。請到 openrouter.ai/keys 重新建立一支。"
            r.raise_for_status()
            return None, None
        except requests.RequestException as e:
            return None, friendly_error(e, provider=provider)
    # Groq：用模型列表驗證
    try:
        return LLM(api_key, provider="groq").list_models(), None
    except Exception as e:
        return None, friendly_error(e, provider=provider)


# ───────── Groq ─────────
def strip_think(chunks):
    """串流時濾掉 <think>…</think>。"""
    buf, inside = "", False
    for c in chunks:
        buf += c; out = ""
        while buf:
            if inside:
                j = buf.find("</think>")
                if j == -1:
                    buf = buf[-7:]; break
                buf, inside = buf[j + 8:], False
            else:
                i = buf.find("<think>")
                if i == -1:
                    cut = len(buf)
                    for k in range(min(6, len(buf)), 0, -1):
                        if "<think>".startswith(buf[-k:]): cut = len(buf) - k; break
                    out += buf[:cut]; buf = buf[cut:]; break
                out += buf[:i]; buf, inside = buf[i + 7:], True
        if out: yield out
    if buf and not inside: yield buf


def _gemini_contents(messages):
    """把 OpenAI 格式訊息轉成 Gemini 原生格式。回傳 (system_text, contents)。"""
    system, contents = "", []
    for m in messages:
        role = m.get("role")
        content = m.get("content", "")
        if role == "system":
            system += (content if isinstance(content, str) else
                       "\n".join(p.get("text", "") for p in content if p.get("type") == "text"))
            continue
        parts = []
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        for b in blocks:
            if b.get("type") == "text":
                parts.append({"text": b.get("text", "")})
            elif b.get("type") == "image_url":
                url = b.get("image_url", {}).get("url", "")
                if url.startswith("data:image/jpeg;base64,"):
                    parts.append({"inline_data": {"mime_type": "image/jpeg",
                                                  "data": url.split(",", 1)[1]}})
        if parts:
            contents.append({"role": "model" if role == "assistant" else "user", "parts": parts})
    return system, contents


class LLM:
    def __init__(self, api_key="", client=None, provider="groq"):
        self.provider = provider
        self.api_key = api_key
        # Gemini 不走 OpenAI 相容端點：AQ. 新版 Key 用 Bearer 送過去會被拒絕，
        # 必須用原生端點 + x-goog-api-key 標頭。
        if client is None and provider == "gemini":
            self.client = None
            return
        if client is None:
            from openai import OpenAI
            cfg = PROVIDERS[provider]
            extra = {}
            if provider == "openrouter":
                extra = {"default_headers": {"HTTP-Referer": "https://streamlit.io",
                                             "X-Title": "AI Teaching Assistant"}}  # HTTP 標頭只能是 ASCII，中文會導致 UnicodeEncodeError
            client = OpenAI(api_key=api_key, base_url=cfg["base_url"],
                            timeout=60.0, max_retries=0, **extra)
        self.client = client

    def _kw(self, model, messages, max_tokens, temp, stream):
        kw = dict(model=model, messages=messages, temperature=temp, max_completion_tokens=max_tokens, stream=stream)
        extras = {}
        if self.provider == "openrouter" and "nemotron-3-ultra" in model:
            kw["max_completion_tokens"] = max(max_tokens * 4, 4096)  # 推理模型：思考也計入輸出額度
        if self.provider != "groq":
            return kw, extras  # Gemini / OpenRouter 不用 Groq 專屬參數
        if "gpt-oss" in model:
            kw["max_completion_tokens"] = max(max_tokens * 2, 1024)   # 推理 token 也計入上限
            extras["reasoning_effort"] = "low"
        elif "qwen" in model:
            extras["reasoning_format"] = "hidden"
        return kw, extras

    def _create(self, kw, extras):
        try:
            return self.client.chat.completions.create(**kw, **extras)
        except Exception as e:
            status = getattr(e, "status_code", None)
            if not extras or status != 400: raise
            return self.client.chat.completions.create(**kw)      # 參數不支援（400）才拿掉再試一次

    def _stream_gemini(self, model, messages, max_tokens, temp):
        import json as _json
        import requests
        system, contents = _gemini_contents(messages)
        body = {"contents": contents,
                "generationConfig": {"temperature": temp, "maxOutputTokens": max_tokens}}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        url = (f"https://generativelanguage.googleapis.com/v1beta/models/{model}"
               f":streamGenerateContent?alt=sse")
        r = requests.post(url, json=body,
                          headers={"x-goog-api-key": self.api_key,
                                   "Content-Type": "application/json"},
                          timeout=(10, 45), stream=True)  # 連線 10 秒、等首字 45 秒：逾時就交給備援供應商
        if r.status_code != 200:
            try:
                detail = r.json().get("error", {}).get("message", r.text[:200])
            except Exception:
                detail = r.text[:200]
            e = Exception(f"Gemini API error {r.status_code}: {detail}")
            e.status_code = r.status_code
            raise e
        # Gemini SSE 回應的 Content-Type 通常不帶 charset，requests 會預設
        # ISO-8859-1 解碼，UTF-8 中文就會變亂碼。強制用 UTF-8 解碼。
        r.encoding = "utf-8"
        for line in r.iter_lines(decode_unicode=True):
            if not line or not line.startswith("data:"):
                continue
            try:
                data = _json.loads(line[5:].strip())
            except Exception:
                continue
            for cand in data.get("candidates", []):
                for part in cand.get("content", {}).get("parts", []):
                    if part.get("thought"):
                        continue
                    if part.get("text"):
                        yield part["text"]

    def complete(self, model, messages, max_tokens=1200, temp=0.4):
        if self.provider == "gemini":
            return "".join(self._stream_gemini(model, messages, max_tokens, temp)).strip()
        kw, ex = self._kw(model, messages, max_tokens, temp, False)
        r = self._create(kw, ex)
        return re.sub(r"<think>.*?</think>", "", r.choices[0].message.content or "", flags=re.S).strip()

    def stream(self, model, messages, max_tokens=1200, temp=0.4):
        if self.provider == "gemini":
            yield from self._stream_gemini(model, messages, max_tokens, temp)
            return
        kw, ex = self._kw(model, messages, max_tokens, temp, True)

        def raw():
            for ch in self._create(kw, ex):
                if ch.choices and ch.choices[0].delta and ch.choices[0].delta.content: yield ch.choices[0].delta.content
        yield from strip_think(raw())

    def list_models(self):
        cfg = PROVIDERS[self.provider]
        if self.provider == "groq":
            ids = [m.id for m in self.client.models.list().data if getattr(m, "active", True) is not False]
            ids = [i for i in ids if not any(s in i.lower() for s in
                   ("whisper", "tts", "orpheus", "guard", "playai", "safeguard", "prompt-guard"))]
            return order_models(sorted(ids))
        if self.provider == "openrouter":
            try:
                import requests
                r = requests.get("https://openrouter.ai/api/v1/models", timeout=15)
                r.raise_for_status()
                live = [m["id"] for m in r.json().get("data", [])
                        if m.get("id", "") in OPENROUTER_KNOWN_FREE]
                if live:
                    pref = cfg["text_models"] + cfg["vision_models"]
                    return pref + [m for m in live if m not in pref]
            except Exception:
                pass
            return cfg["text_models"] + cfg["vision_models"]
        return list(cfg["text_models"])  # Gemini：用內建清單（OpenAI 相容端點無模型列表）


def provider_vision_models(provider, models):
    """從模型清單挑視覺模型；挑不到就用內建預設。"""
    if provider == "gemini":
        return PROVIDERS["gemini"]["vision_models"]
    if provider == "openrouter":
        vis = [m for m in models if m in PROVIDERS["openrouter"]["vision_models"]
               or "super-vl" in m or "gemma-4" in m or "nano-omni" in m]
        return vis or PROVIDERS["openrouter"]["vision_models"]
    return [m for m in models if is_vision_model(m)] or PROVIDERS["groq"]["vision_models"]


# ───────── 對話匯出 ─────────
def export_markdown(messages):
    out = ["# AI 對話紀錄\n"]
    for m in messages:
        who = "我" if m["role"] == "user" else "AI"
        files = f"（附件：{'、'.join(m['files'])}）" if m.get("files") else ""
        out.append(f"## {who}{files}\n\n{m['content']}\n")
        if m.get("sources"):
            out.append("引用來源：" + "、".join(x["label"] for x in m["sources"]) + "\n")
    return "\n".join(out)


# ───────── 語音朗讀（edge-tts）─────────
VOICES = {"曉臻（台灣女聲）": "zh-TW-HsiaoChenNeural", "曉雨（台灣女聲）": "zh-TW-HsiaoYuNeural", "雲哲（台灣男聲）": "zh-TW-YunJheNeural"}
RATES = {"慢": "-20%", "正常": "+0%", "快": "+25%"}


def speech_text(t):
    """朗讀前清理：移除引用標記、Markdown 符號、程式碼區塊與表情符號。"""
    t = re.sub(r"```.*?```", "（程式碼省略）", t or "", flags=re.S)
    t = re.sub(r"\[[^\]]{1,60}・[^\]]{1,40}\]", "", t)                 # [檔名・第 3 頁] 這類引用標記
    t = re.sub(r"^\s*[-•·]\s+", "", t, flags=re.M)
    t = re.sub(r"[*#`>_~|]", "", t)
    t = re.sub(r"[\U00010000-\U0010ffff\u2600-\u27bf\u2b50\ufe0f]", "", t)
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\n{2,}", "\n", t).strip()


def split_speech(t, size=260):
    sents = [x.strip() for x in re.split(r"(?<=[。！？!?；;])|\n+", t) if x and x.strip()]
    segs, buf = [], ""
    for p in (x[i:i + size] for x in sents for i in range(0, len(x), size)):
        if buf and len(buf) + len(p) + 1 > size: segs.append(buf); buf = ""
        buf = f"{buf} {p}" if buf else p
    return segs + ([buf] if buf else [])


def tts_mp3(text, voice=None, rate="+0%", max_chars=3000):
    """把文字合成為 mp3 bytes。需要連網（使用 Microsoft Edge 的線上語音）。"""
    import asyncio
    import edge_tts
    from concurrent.futures import ThreadPoolExecutor
    voice = voice or list(VOICES.values())[0]
    segs = split_speech(speech_text(text)[:max_chars])
    if not segs: raise ValueError("沒有可朗讀的文字")

    async def one(seg):
        buf = bytearray()
        async for ch in edge_tts.Communicate(seg, voice, rate=rate).stream():
            if ch["type"] == "audio": buf += ch["data"]
        if not buf: raise RuntimeError("沒有收到語音資料")
        return bytes(buf)

    async def run():
        sem = asyncio.Semaphore(3)

        async def guarded(seg):
            async with sem: return await one(seg)
        return b"".join(await asyncio.gather(*[guarded(x) for x in segs]))

    with ThreadPoolExecutor(1) as ex:
        return ex.submit(lambda: asyncio.run(run())).result()

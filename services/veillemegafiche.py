import asyncio
import base64
import html
import io
import json
import os
import re
from urllib.parse import urlparse
import traceback
import httpx
import trafilatura
import yt_dlp
from pypdf import PdfReader
from google import genai
from google.genai import types
import tempfile
import uuid
from playwright.async_api import async_playwright

JS_BLOCK_MARKERS = (
    "javascript is disabled",
    "enable javascript",
    "désactivation de javascript",
    "activer javascript",
    "please enable js",
)

MIME_BY_EXT = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


DEFAULT_BOT_TOKEN = os.getenv("VEILLEMEGAFICHE_BOT_TOKEN", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_KEY", "")

MODEL_NAME = "gemini-3.5-flash-lite"
client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

INSTAGRAM_COOKIES_TXT = os.getenv("INSTAGRAM_COOKIES_TXT", "")
SUPABASE_IMAGE_BUCKET = os.getenv("SUPABASE_IMAGE_BUCKET", "veille-images")

async def upload_veille_image(image_bytes: bytes, mime_type: str = "image/jpeg") -> str | None:
    if not SUPABASE_URL or not SUPABASE_KEY or not image_bytes:
        return None

    ext = "png" if "png" in mime_type else "webp" if "webp" in mime_type else "jpg"
    object_path = f"{uuid.uuid4().hex}.{ext}"
    upload_url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_IMAGE_BUCKET}/{object_path}"

    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": mime_type,
        "x-upsert": "true",
    }

    async with httpx.AsyncClient(timeout=20.0) as http_client:
        resp = await http_client.post(upload_url, headers=headers, content=image_bytes)
        if resp.status_code not in (200, 201):
            print(f"⚠️ Échec upload image Supabase ({resp.status_code}): {resp.text}", flush=True)
            return None

    return f"{SUPABASE_URL}/storage/v1/object/public/{SUPABASE_IMAGE_BUCKET}/{object_path}"
def _looks_like_js_block(text: str | None) -> bool:
    if not text:
        return False
    low = text.lower()
    return any(m in low for m in JS_BLOCK_MARKERS)


async def fetch_rendered_html(url: str) -> str:
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )
            await page.goto(url, wait_until="networkidle", timeout=25000)
            await page.wait_for_timeout(1500)
            return await page.content()
        finally:
            await browser.close()


async def _extract_og_image(http_client: httpx.AsyncClient, html_text: str) -> bytes | None:
    og_img = re.search(
        r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        html_text,
        re.IGNORECASE,
    )
    if not og_img:
        return None
    img_url = html.unescape(og_img.group(1)).strip()
    if not img_url.startswith(("http://", "https://")):
        return None
    img_resp = await http_client.get(img_url, timeout=15.0)
    if img_resp.status_code == 200 and img_resp.content:
        return img_resp.content
    return None

def _get_cookiefile_path() -> str | None:
    raw = INSTAGRAM_COOKIES_TXT or ""
    if not raw.strip():
        print("🍪 INSTAGRAM_COOKIES_TXT vide ou absente", flush=True)
        return None

    lines = raw.splitlines()
    ig_lines = [ln for ln in lines if "instagram.com" in ln and not ln.lstrip().startswith("#")]
    has_header = any("Netscape HTTP Cookie File" in ln or "HTTP Cookie File" in ln for ln in lines[:5])

    path = os.path.join(tempfile.gettempdir(), "veille_ig_cookies.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(raw)
    os.chmod(path, 0o600)

    size_bytes = os.path.getsize(path)
    print(
        f"🍪 Cookies écrits dans {path} | taille={size_bytes}o | lignes={len(lines)} | header_netscape={has_header} | lignes_ig={len(ig_lines)}",
        flush=True,
    )
    return path

def extract_urls(text: str) -> list[str]:
    if not text:
        return []
    return re.findall(r"https?://[^\s<>()\"']+", text)

def detect_source_type(url: str | None, has_doc: bool, has_video: bool, has_text: bool) -> str:
    if has_doc:
        return "document"
    if has_video:
        return "video"
    if url:
        host = urlparse(url).netloc.lower()
        if "instagram.com" in host or "instagr.am" in host:
            return "instagram"
        if any(d in host for d in ("youtube.com", "youtu.be", "tiktok.com", "vimeo.com")):
            return "video"
        return "article"
    if has_text:
        return "texte"
    return "autre"

def _extract_ytdlp_sync(url: str) -> dict:
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": False,
    }
    cookiefile = _get_cookiefile_path()
    if cookiefile:
        ydl_opts["cookiefile"] = cookiefile
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        return {
            "title": info.get("title") or "",
            "description": info.get("description") or "",
            "thumbnail": info.get("thumbnail"),
        }


async def fetch_instagram_data(url: str) -> tuple[str, bytes | None, str]:
    """Cascade d'extraction Instagram : yt-dlp -> thumbnail -> repli."""
    cookiefile = _get_cookiefile_path()
    try:
        info = await asyncio.to_thread(_extract_ytdlp_sync, url)
        caption = f"{info.get('title', '')}\n{info.get('description', '')}".strip()
        thumb_bytes = None
        if info.get("thumbnail"):
            async with httpx.AsyncClient(timeout=15.0) as http_client:
                r = await http_client.get(info["thumbnail"])
                if r.status_code == 200:
                    thumb_bytes = r.content
        if caption or thumb_bytes:
            return caption, thumb_bytes, "ok"
    except Exception:
        pass
    finally:
        if cookiefile and os.path.exists(cookiefile):
            try:
                os.remove(cookiefile)
            except OSError:
                pass
    return "", None, "lien_seul"

async def fetch_article_text(url: str) -> tuple[str, bytes | None, str]:
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as http_client:
            resp = await http_client.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; VeilleBot/1.0)"},
            )
            resp.raise_for_status()
            html_text = resp.text

            extracted = await asyncio.to_thread(trafilatura.extract, html_text)
            if _looks_like_js_block(extracted):
                extracted = None

            image_bytes = await _extract_og_image(http_client, html_text)

            if not extracted or len(extracted.strip()) <= 100:
                rendered_html = await fetch_rendered_html(url)
                rendered_extracted = await asyncio.to_thread(trafilatura.extract, rendered_html)
                if _looks_like_js_block(rendered_extracted):
                    rendered_extracted = None

                if not image_bytes:
                    image_bytes = await _extract_og_image(http_client, rendered_html)

                if rendered_extracted and len(rendered_extracted.strip()) > 100:
                    return rendered_extracted.strip(), image_bytes, "ok"
                if image_bytes:
                    return "", image_bytes, "partiel"
                return "", None, "lien_seul"

            return extracted.strip(), image_bytes, "ok"
    except Exception:
        pass
    return "", None, "lien_seul"
def _parse_gemini_json(raw_text: str) -> dict:
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return {}
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    cleaned = re.sub(r",\s*([}\]])", r"\1", cleaned)
    return json.loads(cleaned)


async def upload_veille_file(file_bytes: bytes, filename: str | None = None) -> str | None:
    if not SUPABASE_URL or not SUPABASE_KEY or not file_bytes:
        return None

    clean_name = os.path.basename(filename or "document.bin")
    _, ext = os.path.splitext(clean_name.lower())
    if not ext or len(ext) > 10:
        ext = ".bin"

    object_path = f"docs/{uuid.uuid4().hex}{ext}"
    upload_url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_IMAGE_BUCKET}/{object_path}"
    content_type = MIME_BY_EXT.get(ext, "application/octet-stream")

    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": content_type,
        "x-upsert": "true",
    }

    async with httpx.AsyncClient(timeout=30.0) as http_client:
        resp = await http_client.post(upload_url, headers=headers, content=file_bytes)
        if resp.status_code not in (200, 201):
            print(f"⚠️ Échec upload fichier Supabase ({resp.status_code}): {resp.text}", flush=True)
            return None

    return f"{SUPABASE_URL}/storage/v1/object/public/{SUPABASE_IMAGE_BUCKET}/{object_path}"

async def summarize_with_gemini(
    source_type: str,
    url: str | None,
    content: str,
    image_bytes: bytes | None = None,
    mime_type: str = "image/jpeg",
) -> dict:
    if client is None:
        raise RuntimeError("GEMINI_API_KEY manquante")

    prompt = f"""Tu es un assistant de veille documentaire.
Analyse la ressource partagée (type : {source_type}) et retourne UNIQUEMENT un objet JSON valide avec exactement deux clés :
- "titre" : un titre court, clair et informatif (maximum 10 mots)
- "resume" : une synthèse factuelle et détaillée (environ 55 à 95 mots, 3 à 5 phrases courtes ou points denses).
Règles strictes :
- Garde impérativement tous les chiffres clés, statistiques, pourcentages, montants, dates et données chiffrées présents dans le texte ou l'image.
- Évite de trop compacter : privilégie la précision chiffrée et les faits concrets plutôt qu'une reformulation vague.
- Ignore les hashtags, formules promotionnelles ou appels à l'abonnement.
- N'invente aucun chiffre ni information absente du contenu fourni.

URL : {url or "aucune"}
Contenu / contexte disponible :
{content[:25000] if content else "Aucun texte extrait, base-toi uniquement sur l'URL et l'éventuelle image."}
"""

    contents: list = [prompt]
    if image_bytes:
        contents.append(types.Part.from_bytes(data=image_bytes, mime_type=mime_type))

    response = await client.aio.models.generate_content(
        model=MODEL_NAME,
        contents=contents,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
        ),
    )

    return _parse_gemini_json(response.text or "{}")
async def url_exists(url: str) -> bool:
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(
            f"{SUPABASE_URL}/rest/v1/veille_items",
            headers=headers,
            params={"url": f"eq.{url}", "select": "id"},
        )
        resp.raise_for_status()
        return len(resp.json()) > 0


async def save_item(row: dict) -> None:
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            f"{SUPABASE_URL}/rest/v1/veille_items",
            headers=headers,
            json=row,
        )
        resp.raise_for_status()


async def download_tg_file(bot_token: str, file_id: str) -> bytes:
    async with httpx.AsyncClient(timeout=25.0) as client:
        info_resp = await client.get(
            f"https://api.telegram.org/bot{bot_token}/getFile",
            params={"file_id": file_id},
        )
        info_resp.raise_for_status()
        file_path = info_resp.json()["result"]["file_path"]
        file_resp = await client.get(
            f"https://api.telegram.org/file/bot{bot_token}/{file_path}"
        )
        file_resp.raise_for_status()
        return file_resp.content


async def send_tg_reply(
    bot_token: str, chat_id: int | str, text: str, reply_to_message_id: int | None = None
) -> None:
    payload: dict = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_to_message_id:
        payload["reply_to_message_id"] = reply_to_message_id

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            json=payload,
        )
        resp.raise_for_status()
async def process_veille_message(message: dict, bot_token: str | None = None) -> None:
    try:
        token = bot_token or DEFAULT_BOT_TOKEN
        chat_id = message.get("chat", {}).get("id")
        message_id = message.get("message_id")
        if not chat_id:
            return

        raw_text = message.get("text") or message.get("caption") or ""
        urls = extract_urls(raw_text)
        url = urls[0] if urls else None
        doc = message.get("document")
        video = message.get("video")
        photos = message.get("photo") or []

        has_doc = doc is not None
        has_video = video is not None
        has_photo = len(photos) > 0
        has_text = bool(raw_text.strip())

        if not url and not has_doc and not has_video and not has_photo and len(raw_text.strip()) < 25:
            return

        if url and await url_exists(url):
            await send_tg_reply(token, chat_id, "Déjà enregistré dans la veille.", message_id)
            return

        source_type = detect_source_type(url, has_doc, has_video, has_text)
        extracted_text = raw_text
        image_bytes = None
        doc_url = None
        statut = "ok"

        if has_photo and token:
            image_bytes = await download_tg_file(token, photos[-1]["file_id"])

        if has_doc and token:
            fname = (doc.get("file_name") or "document").lower()
            file_bytes = await download_tg_file(token, doc["file_id"])
            doc_url = await upload_veille_file(file_bytes, doc.get("file_name"))

            if fname.endswith(".pdf"):
                reader = PdfReader(io.BytesIO(file_bytes))
                pdf_text = "\n".join(page.extract_text() or "" for page in reader.pages[:15])
                extracted_text = f"{raw_text}\n\n{pdf_text}".strip()
            elif fname.endswith((".txt", ".md", ".csv")):
                extracted_text = f"{raw_text}\n\n{file_bytes.decode('utf-8', errors='ignore')}".strip()

        if url:
            if source_type == "instagram":
                insta_caption, insta_thumb, statut = await fetch_instagram_data(url)
                if insta_caption:
                    extracted_text = f"{raw_text}\n\nLégende Instagram :\n{insta_caption}".strip()
                elif raw_text.strip() != url:
                    statut = "partiel"
                if not image_bytes and insta_thumb:
                    image_bytes = insta_thumb
            elif source_type == "article":
                article_text, article_img, statut = await fetch_article_text(url)
                if article_text:
                    extracted_text = f"{raw_text}\n\nContenu article :\n{article_text}".strip()
                elif raw_text.strip() != url:
                    statut = "partiel"
                if not image_bytes and article_img:
                    image_bytes = article_img

        summary = await summarize_with_gemini(source_type, url, extracted_text, image_bytes)
        titre = summary.get("titre", "Sans titre")
        resume = summary.get("resume", "")

        from_user = message.get("from") or {}
        auteur = from_user.get("username") or from_user.get("first_name")

        image_url = None
        if image_bytes:
            image_url = await upload_veille_image(image_bytes, mime_type="image/jpeg")

        final_url = url or doc_url

        await save_item({
            "url": final_url,
            "source_type": source_type,
            "statut_extraction": statut,
            "titre": titre,
            "resume": resume,
            "image_url": image_url,
            "auteur_tg": auteur,
            "message_brut": raw_text[:2000],
        })

        badge = " <i>(statut partiel : lien seul)</i>" if statut == "lien_seul" else ""
        reply_html = f"<b>{html.escape(titre)}</b>{badge}\n{html.escape(resume)}"
        if token:
            await send_tg_reply(token, chat_id, reply_html, message_id)
    except Exception:
        print("❌ Erreur dans process_veille_message :", flush=True)
        traceback.print_exc()
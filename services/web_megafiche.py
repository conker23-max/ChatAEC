import html
import os
import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI()

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_KEY"]


def _safe_http_url(raw: str | None) -> str:
    val = (raw or "").strip()
    return val if val.startswith(("http://", "https://")) else ""


@app.get("/", response_class=HTMLResponse)
async def index():
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{SUPABASE_URL}/rest/v1/veille_items",
            headers=headers,
            params={"select": "*", "order": "created_at.desc", "limit": "200"},
        )
        resp.raise_for_status()
        items = resp.json()

    cards = []
    for it in items:
        titre = html.escape(it.get("titre") or "Sans titre")
        resume = html.escape(it.get("resume") or "")
        src = html.escape(it.get("source_type") or "")
        date_str = html.escape((it.get("created_at") or "")[:10])

        safe_url = _safe_http_url(it.get("url"))
        link_html = (
            f'<p style="margin-top:0.5rem;">'
            f'<a href="{html.escape(safe_url)}" target="_blank" rel="noopener noreferrer">'
            f"Voir le post / la source d'origine ↗</a></p>"
            if safe_url
            else ""
        )

        safe_img = _safe_http_url(it.get("image_url"))
        img_html = (
            f'<div style="margin:0.5rem 0 0.75rem;">'
            f'<img src="{html.escape(safe_img)}" alt="{titre}" '
            f'style="max-width:100%;max-height:380px;object-fit:contain;border-radius:8px;display:block;" '
            f'loading="lazy">'
            f"</div>"
            if safe_img
            else ""
        )

        cards.append(f"""
        <article class="card">
          <div class="meta"><span>{src}</span> · <span>{date_str}</span></div>
          <h2>{titre}</h2>
          <p>{resume}</p>
          {img_html}
          {link_html}
        </article>
        """)

    return f"""<!doctype html>
<html lang="fr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Veille Telegram</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 780px; margin: 2rem auto; padding: 0 1rem; background: #f8fafc; color: #0f172a; }}
    .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 1rem 1.25rem; margin-bottom: 1rem; }}
    .meta {{ font-size: 0.8rem; color: #64748b; text-transform: uppercase; letter-spacing: .04em; }}
    h2 {{ margin: 0.35rem 0 0.5rem; font-size: 1.1rem; }}
    p {{ margin: 0 0 0.6rem; line-height: 1.45; color: #334155; }}
    a {{ font-size: 0.9rem; color: #2563eb; text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
  </style>
</head>
<body>
  <h1>Synthèse de veille ({len(items)})</h1>
  {''.join(cards)}
</body>
</html>"""
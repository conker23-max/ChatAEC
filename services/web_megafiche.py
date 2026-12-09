import html
import os
import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI()

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_KEY"]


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
        url = it.get("url")
        link_html = (
            f'<a href="{html.escape(url)}" target="_blank" rel="noopener">Ouvrir la source ↗</a>'
            if url
            else ""
        )
        cards.append(f"""
        <article class="card">
          <div class="meta"><span>{src}</span> · <span>{date_str}</span></div>
          <h2>{titre}</h2>
          <p>{resume}</p>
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
  </style>
</head>
<body>
  <h1>Synthèse de veille ({len(items)})</h1>
  {''.join(cards)}
</body>
</html>"""
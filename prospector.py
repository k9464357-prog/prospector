#!/usr/bin/env python3
"""
Prospector: acha empresas sem website no Google Maps, enriquece com redes sociais
e avaliações, pontua, gera mensagem personalizada com Claude e organiza o envio.

Fluxo (estados do lead):
    new -> enriched -> scored -> drafted -> approved -> sent   (ou skipped)

Uso rápido:
    python prospector.py run "barbearia" "Campinas, SP" --draft 15
    python prospector.py approve
    python prospector.py send
"""
import argparse
import csv
import json
import os
import re
import sqlite3
import sys
import time
import webbrowser
from urllib.parse import quote, urlparse

import requests
from dotenv import load_dotenv

load_dotenv()

# ----------------------------------------------------------------------------
# Configuração (via .env)
# ----------------------------------------------------------------------------
PLACES_KEY = os.getenv("GOOGLE_PLACES_API_KEY", "")
SERPAPI_KEY = os.getenv("SERPAPI_KEY", "")
MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
MY_NAME = os.getenv("MY_NAME", "")
MY_SERVICE = os.getenv("MY_SERVICE", "criação de sites para pequenos negócios")
MY_SITE_URL = os.getenv("MY_SITE_URL", "")
DAILY_LIMIT = int(os.getenv("DAILY_LIMIT", "25"))
MIN_SCORE = int(os.getenv("MIN_SCORE", "6"))
DB_PATH = os.getenv("DB_PATH", "leads.db")

PLACES_URL = "https://places.googleapis.com/v1/places:searchText"
SOCIAL_HOSTS = (
    "instagram.com", "facebook.com", "fb.com", "linktr.ee", "linktree.com",
    "wa.me", "whatsapp.com", "api.whatsapp.com", "beacons.ai", "bio.link",
    "ifood.com.br", "tiktok.com", "youtube.com", "twitter.com", "x.com",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    place_id TEXT PRIMARY KEY,
    name TEXT, address TEXT, phone TEXT, whatsapp TEXT,
    rating REAL, reviews_count INTEGER, maps_url TEXT,
    niche TEXT, city TEXT,
    instagram TEXT, facebook TEXT, review_snippets TEXT,
    score INTEGER DEFAULT 0,
    message TEXT,
    state TEXT DEFAULT 'new',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    sent_at TEXT
);
CREATE TABLE IF NOT EXISTS optout (phone TEXT PRIMARY KEY);
"""


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


# ----------------------------------------------------------------------------
# Utilidades
# ----------------------------------------------------------------------------
def host_of(url):
    try:
        h = urlparse(url).netloc.lower()
        return h[4:] if h.startswith("www.") else h
    except Exception:
        return ""


def is_social_or_link_hub(url):
    h = host_of(url)
    return any(h == s or h.endswith("." + s) for s in SOCIAL_HOSTS)


def to_whatsapp(intl_phone):
    """Retorna número no formato 55DDD9XXXXXXXX se for celular brasileiro, senão ''."""
    digits = re.sub(r"\D", "", intl_phone or "")
    if digits.startswith("55") and len(digits) == 13 and digits[4] == "9":
        return digits
    return ""


# ----------------------------------------------------------------------------
# Etapa 1: coleta no Google Places API (New)
# ----------------------------------------------------------------------------
def collect(niche, city, max_pages=3, with_reviews=False):
    if not PLACES_KEY:
        sys.exit("Defina GOOGLE_PLACES_API_KEY no .env")

    fields = [
        "places.id", "places.displayName", "places.formattedAddress",
        "places.nationalPhoneNumber", "places.internationalPhoneNumber",
        "places.websiteUri", "places.rating", "places.userRatingCount",
        "places.googleMapsUri", "places.businessStatus",
    ]
    if with_reviews:
        fields.append("places.reviews")
    mask = "nextPageToken," + ",".join(fields)

    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": PLACES_KEY,
        "X-Goog-FieldMask": mask,
    }
    body = {
        "textQuery": f"{niche} em {city}",
        "languageCode": "pt-BR",
        "regionCode": "BR",
        "pageSize": 20,
    }

    conn = db()
    seen = added = 0
    for _ in range(max_pages):
        r = requests.post(PLACES_URL, headers=headers, json=body, timeout=30)
        if r.status_code != 200:
            sys.exit(f"Erro na Places API ({r.status_code}): {r.text[:300]}")
        data = r.json()

        for p in data.get("places", []):
            seen += 1
            if p.get("businessStatus", "OPERATIONAL") != "OPERATIONAL":
                continue

            website = p.get("websiteUri", "") or ""
            instagram = facebook = ""
            if website:
                if is_social_or_link_hub(website):
                    # Perfil social no lugar de site conta como "sem site"
                    if "instagram.com" in website:
                        instagram = website
                    elif "facebook.com" in website or "fb.com" in website:
                        facebook = website
                else:
                    continue  # tem site de verdade: descarta

            snippets = []
            for rv in p.get("reviews", []) or []:
                txt = (rv.get("text") or {}).get("text") or (rv.get("originalText") or {}).get("text")
                if txt:
                    snippets.append(txt[:200])
            snippets = snippets[:3]

            cur = conn.execute(
                """INSERT OR IGNORE INTO leads
                   (place_id, name, address, phone, whatsapp, rating, reviews_count,
                    maps_url, niche, city, instagram, facebook, review_snippets)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    p["id"],
                    (p.get("displayName") or {}).get("text", ""),
                    p.get("formattedAddress", ""),
                    p.get("nationalPhoneNumber", ""),
                    to_whatsapp(p.get("internationalPhoneNumber", "")),
                    p.get("rating"),
                    p.get("userRatingCount", 0),
                    p.get("googleMapsUri", ""),
                    niche, city, instagram, facebook,
                    json.dumps(snippets, ensure_ascii=False),
                ),
            )
            added += cur.rowcount
        conn.commit()

        token = data.get("nextPageToken")
        if not token:
            break
        body["pageToken"] = token
        time.sleep(1)

    print(f"[collect] {seen} empresas vistas, {added} novos leads sem site salvos.")


# ----------------------------------------------------------------------------
# Etapa 2: enriquecimento (Instagram / Facebook via SerpAPI)
# ----------------------------------------------------------------------------
IG_BLOCK = {"p", "reel", "reels", "explore", "stories", "tv", "accounts", "directory"}
FB_BLOCK = {"sharer", "sharer.php", "groups", "events", "public", "watch", "photo",
            "photos", "posts", "hashtag", "login", "marketplace", "reel", "story.php"}


def extract_social(links):
    ig = fb = ""
    for link in links:
        h = host_of(link)
        parts = [x for x in urlparse(link).path.split("/") if x]
        if not parts:
            continue
        if not ig and h.endswith("instagram.com") and parts[0].lower() not in IG_BLOCK and len(parts) == 1:
            ig = f"https://www.instagram.com/{parts[0]}/"
        if not fb and (h.endswith("facebook.com") or h.endswith("fb.com")):
            if parts[0].lower() not in FB_BLOCK and len(parts) <= 2:
                fb = f"https://www.facebook.com/{'/'.join(parts)}"
    return ig, fb


def serp_links(query):
    r = requests.get(
        "https://serpapi.com/search.json",
        params={"engine": "google", "q": query, "hl": "pt-br", "gl": "br",
                "num": 10, "api_key": SERPAPI_KEY},
        timeout=30,
    )
    r.raise_for_status()
    return [x.get("link", "") for x in r.json().get("organic_results", [])]


def enrich(limit=50):
    conn = db()
    rows = conn.execute("SELECT * FROM leads WHERE state='new' LIMIT ?", (limit,)).fetchall()
    for row in rows:
        ig, fb = row["instagram"] or "", row["facebook"] or ""
        if SERPAPI_KEY and not (ig and fb):
            try:
                links = serp_links(f'"{row["name"]}" {row["city"]} instagram facebook')
                found_ig, found_fb = extract_social(links)
                ig, fb = ig or found_ig, fb or found_fb
            except Exception as e:
                print(f"  [aviso] busca falhou para {row['name']}: {e}")
            time.sleep(0.5)
        conn.execute(
            "UPDATE leads SET instagram=?, facebook=?, state='enriched' WHERE place_id=?",
            (ig, fb, row["place_id"]),
        )
        conn.commit()
        print(f"  {row['name']}: IG={'sim' if ig else 'não'} FB={'sim' if fb else 'não'}")
    print(f"[enrich] {len(rows)} leads enriquecidos.")


# ----------------------------------------------------------------------------
# Etapa 3: pontuação
# ----------------------------------------------------------------------------
def compute_score(row):
    s = 0
    rating, count = row["rating"] or 0, row["reviews_count"] or 0
    s += 3 if rating >= 4.5 else 2 if rating >= 4.0 else 0
    s += 3 if count >= 100 else 2 if count >= 30 else 1 if count >= 10 else 0
    s += 2 if row["instagram"] else 0
    s += 1 if row["facebook"] else 0
    s += 3 if row["whatsapp"] else 0
    return s


def score():
    conn = db()
    rows = conn.execute("SELECT * FROM leads WHERE state IN ('enriched','scored')").fetchall()
    for row in rows:
        conn.execute("UPDATE leads SET score=?, state='scored' WHERE place_id=?",
                     (compute_score(row), row["place_id"]))
    conn.commit()
    good = conn.execute(
        "SELECT COUNT(*) FROM leads WHERE state='scored' AND score>=?", (MIN_SCORE,)
    ).fetchone()[0]
    print(f"[score] {len(rows)} leads pontuados, {good} com score >= {MIN_SCORE}.")


# ----------------------------------------------------------------------------
# Etapa 4: mensagem personalizada com Claude
# ----------------------------------------------------------------------------
SYSTEM_PROMPT = """Você escreve a primeira mensagem de WhatsApp de um profissional que cria sites \
para pequenos negócios locais no Brasil.

Regras:
- Português do Brasil, tom simpático, direto e humano. Nada de texto de robô ou de vendedor agressivo.
- No máximo 60 palavras. Sem emojis em excesso (no máximo 1).
- Cite UM detalhe real dos dados fornecidos (nota, quantidade de avaliações ou algo dos comentários). \
Nunca invente informação.
- Diga de forma natural que notou que a empresa ainda não tem site.
- Se houver link do site/portfólio, inclua-o. Termine com uma pergunta simples e fácil de responder.
- Responda SOMENTE com o texto da mensagem, sem aspas e sem explicações."""


TEMPLATES = [
    "Oi, tudo bem? Vi a {name} no Google{elogio}. Notei que vocês ainda não têm um site. "
    "{quem}Faço {servico} e posso te mostrar um exemplo de como ficaria o de vocês{link}. "
    "Posso te enviar?",
    "Olá! Encontrei a {name} no Google{elogio} e percebi que ainda não tem site próprio. "
    "{quem}Trabalho com {servico}{link}. "
    "Posso te mostrar uma ideia de como ficaria?",
    "Oi! Tudo bem? Pesquisando {nicho} em {cidade}, achei a {name}{elogio}. "
    "Vi que ainda não tem site, e isso faz diferença para quem procura no Google. "
    "{quem}Faço {servico}{link}. Quer ver um exemplo?",
]


def template_message(row):
    """Mensagem sem IA: escolhe um modelo (sempre o mesmo para o mesmo lead) e preenche."""
    rating, count = row["rating"], row["reviews_count"] or 0
    elogio = ""
    if rating and count >= 5:
        elogio = f", nota {str(rating).replace('.', ',')} com {count} avaliações, parabéns"
    quem = f"Sou {MY_NAME}. " if MY_NAME else ""
    link = f" (exemplo: {MY_SITE_URL})" if MY_SITE_URL else ""
    tpl = TEMPLATES[sum(ord(c) for c in row["place_id"]) % len(TEMPLATES)]
    return tpl.format(
        name=row["name"], elogio=elogio, quem=quem, servico=MY_SERVICE,
        link=link, nicho=row["niche"], cidade=row["city"],
    )


def ai_message(client, row):
    info = {
        "remetente": MY_NAME or "(não informado)",
        "servico": MY_SERVICE,
        "link_portfolio": MY_SITE_URL or None,
        "empresa": row["name"],
        "nicho": row["niche"],
        "cidade": row["city"],
        "nota_google": row["rating"],
        "qtd_avaliacoes": row["reviews_count"],
        "tem_instagram": bool(row["instagram"]),
        "trechos_de_avaliacoes": json.loads(row["review_snippets"] or "[]"),
    }
    resp = client.messages.create(
        model=MODEL,
        max_tokens=300,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": json.dumps(info, ensure_ascii=False)}],
    )
    return resp.content[0].text.strip()


def draft(limit=15):
    client = None
    if os.getenv("ANTHROPIC_API_KEY"):
        try:
            import anthropic
        except ImportError:
            sys.exit("Instale o SDK: pip install anthropic")
        client = anthropic.Anthropic()
    else:
        print("[draft] Sem ANTHROPIC_API_KEY: usando modelos de mensagem prontos (grátis).")

    conn = db()
    rows = conn.execute(
        "SELECT * FROM leads WHERE state='scored' AND score>=? ORDER BY score DESC LIMIT ?",
        (MIN_SCORE, limit),
    ).fetchall()

    for row in rows:
        text = template_message(row) if client is None else ai_message(client, row)
        text += "\n\nSe preferir não receber mais contato, é só me avisar."
        conn.execute("UPDATE leads SET message=?, state='drafted' WHERE place_id=?",
                     (text, row["place_id"]))
        conn.commit()
        print(f"  mensagem gerada para {row['name']}")
    print(f"[draft] {len(rows)} mensagens geradas.")


# ----------------------------------------------------------------------------
# Etapa 5: aprovação manual (terminal)
# ----------------------------------------------------------------------------
def approve():
    conn = db()
    rows = conn.execute("SELECT * FROM leads WHERE state='drafted' ORDER BY score DESC").fetchall()
    if not rows:
        print("Nada para aprovar.")
        return
    for i, row in enumerate(rows, 1):
        print("\n" + "=" * 60)
        print(f"[{i}/{len(rows)}] {row['name']}  (score {row['score']})")
        print(f"Nota {row['rating']} ({row['reviews_count']} avaliações) | Tel: {row['phone']}")
        print(f"Instagram: {row['instagram'] or '-'} | Facebook: {row['facebook'] or '-'}")
        print(f"Maps: {row['maps_url']}")
        print("-" * 60)
        print(row["message"])
        print("-" * 60)
        while True:
            a = input("[a]provar  [e]ditar  [p]ular  [q]sair > ").strip().lower()
            if a == "a":
                conn.execute("UPDATE leads SET state='approved' WHERE place_id=?", (row["place_id"],))
                break
            if a == "e":
                print("Digite a nova mensagem (termine com uma linha vazia):")
                lines = []
                while True:
                    ln = input()
                    if not ln:
                        break
                    lines.append(ln)
                if lines:
                    conn.execute("UPDATE leads SET message=?, state='approved' WHERE place_id=?",
                                 ("\n".join(lines), row["place_id"]))
                    break
            if a == "p":
                conn.execute("UPDATE leads SET state='skipped' WHERE place_id=?", (row["place_id"],))
                break
            if a == "q":
                conn.commit()
                return
        conn.commit()


# ----------------------------------------------------------------------------
# Etapa 6: envio assistido (abre o WhatsApp com a mensagem pronta; você clica enviar)
# ----------------------------------------------------------------------------
def send():
    conn = db()
    sent_today = conn.execute(
        "SELECT COUNT(*) FROM leads WHERE state='sent' AND date(sent_at)=date('now')"
    ).fetchone()[0]
    remaining = DAILY_LIMIT - sent_today
    if remaining <= 0:
        print(f"Limite diário ({DAILY_LIMIT}) atingido. Volte amanhã.")
        return

    optout = {r[0] for r in conn.execute("SELECT phone FROM optout")}
    rows = conn.execute(
        "SELECT * FROM leads WHERE state='approved' AND whatsapp!='' ORDER BY score DESC"
    ).fetchall()

    for row in rows:
        if remaining <= 0:
            print("Limite diário atingido.")
            break
        if row["whatsapp"] in optout:
            conn.execute("UPDATE leads SET state='skipped' WHERE place_id=?", (row["place_id"],))
            continue
        url = f"https://wa.me/{row['whatsapp']}?text={quote(row['message'])}"
        print(f"\n{row['name']} -> {url[:80]}...")
        webbrowser.open(url)
        a = input("Enviou? [s]im / [n]ão (volta pra fila) / [p]ular / [q]sair > ").strip().lower()
        if a == "s":
            conn.execute("UPDATE leads SET state='sent', sent_at=datetime('now') WHERE place_id=?",
                         (row["place_id"],))
            remaining -= 1
        elif a == "p":
            conn.execute("UPDATE leads SET state='skipped' WHERE place_id=?", (row["place_id"],))
        elif a == "q":
            conn.commit()
            break
        conn.commit()
    print("[send] fim.")


# ----------------------------------------------------------------------------
# Extras: opt-out, estatísticas, exportação
# ----------------------------------------------------------------------------
def optout(phone):
    digits = re.sub(r"\D", "", phone)
    if not digits.startswith("55"):
        digits = "55" + digits
    conn = db()
    conn.execute("INSERT OR IGNORE INTO optout VALUES (?)", (digits,))
    conn.commit()
    print(f"{digits} adicionado à lista de não contatar.")


def stats():
    conn = db()
    for state, n in conn.execute("SELECT state, COUNT(*) FROM leads GROUP BY state ORDER BY 2 DESC"):
        print(f"  {state:10s} {n}")


def export(path="leads.csv"):
    conn = db()
    rows = conn.execute("SELECT * FROM leads ORDER BY score DESC").fetchall()
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(rows[0].keys() if rows else [])
        for r in rows:
            w.writerow(list(r))
    print(f"[export] {len(rows)} leads em {path}")


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Prospecção de empresas sem website")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("collect", help="busca empresas sem site no Google Maps")
    c.add_argument("niche")
    c.add_argument("city")
    c.add_argument("--pages", type=int, default=3)
    c.add_argument("--reviews", action="store_true", help="traz trechos de avaliações (custa mais)")

    e = sub.add_parser("enrich", help="busca Instagram/Facebook")
    e.add_argument("--limit", type=int, default=50)

    sub.add_parser("score", help="pontua os leads")

    d = sub.add_parser("draft", help="gera mensagens com Claude")
    d.add_argument("--limit", type=int, default=15)

    sub.add_parser("approve", help="revisa e aprova mensagens")
    sub.add_parser("send", help="abre o WhatsApp com cada mensagem aprovada")

    r = sub.add_parser("run", help="collect + enrich + score + draft")
    r.add_argument("niche")
    r.add_argument("city")
    r.add_argument("--pages", type=int, default=3)
    r.add_argument("--reviews", action="store_true")
    r.add_argument("--draft", type=int, default=15)

    o = sub.add_parser("optout", help="bloqueia um número")
    o.add_argument("phone")

    sub.add_parser("stats", help="resumo por estado")
    x = sub.add_parser("export", help="exporta CSV")
    x.add_argument("--out", default="leads.csv")

    a = ap.parse_args()
    if a.cmd == "collect":
        collect(a.niche, a.city, a.pages, a.reviews)
    elif a.cmd == "enrich":
        enrich(a.limit)
    elif a.cmd == "score":
        score()
    elif a.cmd == "draft":
        draft(a.limit)
    elif a.cmd == "approve":
        approve()
    elif a.cmd == "send":
        send()
    elif a.cmd == "run":
        collect(a.niche, a.city, a.pages, a.reviews)
        enrich(100)
        score()
        draft(a.draft)
        print("\nPróximo passo: python prospector.py approve")
    elif a.cmd == "optout":
        optout(a.phone)
    elif a.cmd == "stats":
        stats()
    elif a.cmd == "export":
        export(a.out)


if __name__ == "__main__":
    main()

"""
Painel do Prospector (abre no navegador).
Rode com: python -m streamlit run app.py   (ou dê dois cliques em iniciar.bat)
"""
import io
import os
from contextlib import redirect_stdout
from urllib.parse import quote

import pandas as pd
import streamlit as st

import prospector as P

st.set_page_config(page_title="Prospector", page_icon="🔎", layout="wide")


# ----------------------------------------------------------------------------
# Funções auxiliares
# ----------------------------------------------------------------------------
def fetch(sql, params=()):
    c = P.db()
    rows = c.execute(sql, params).fetchall()
    c.close()
    return rows


def execute(sql, params=()):
    c = P.db()
    c.execute(sql, params)
    c.commit()
    c.close()


def run_step(fn, *args):
    """Roda uma etapa do prospector.py e devolve o texto que ela escreveria no terminal."""
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            fn(*args)
    except SystemExit as e:
        buf.write(f"\nERRO: {e}\n")
    except Exception as e:  # noqa: BLE001
        buf.write(f"\nERRO: {e}\n")
    return buf.getvalue()


def sent_today():
    return fetch("SELECT COUNT(*) FROM leads WHERE state='sent' AND date(sent_at)=date('now')")[0][0]


# ----------------------------------------------------------------------------
# Barra lateral
# ----------------------------------------------------------------------------
st.sidebar.title("🔎 Prospector")

st.sidebar.subheader("Chaves (.env)")
for label, val in [
    ("Google Places", P.PLACES_KEY),
    ("SerpAPI (Instagram/Facebook)", P.SERPAPI_KEY),
    ("Anthropic (opcional)", os.getenv("ANTHROPIC_API_KEY")),
]:
    st.sidebar.write(("✅ " if val else "❌ ") + label)

st.sidebar.subheader("Ajustes")
P.MIN_SCORE = st.sidebar.number_input(
    "Nota mínima do lead", min_value=0, max_value=15, value=min(max(P.MIN_SCORE, 0), 15),
    help="Só leads com nota igual ou maior ganham mensagem. Sem SerpAPI, use 3 ou 4.",
)
P.DAILY_LIMIT = st.sidebar.number_input(
    "Limite de envios por dia", min_value=1, max_value=100, value=min(max(P.DAILY_LIMIT, 1), 100),
)

st.sidebar.subheader("Leads por etapa")
labels = {
    "new": "Novos", "enriched": "Com redes sociais", "scored": "Pontuados",
    "drafted": "Com mensagem", "approved": "Aprovados", "sent": "Enviados", "skipped": "Pulados",
}
counts = fetch("SELECT state, COUNT(*) AS n FROM leads GROUP BY state")
if counts:
    for r in counts:
        st.sidebar.write(f"{labels.get(r['state'], r['state'])}: **{r['n']}**")
else:
    st.sidebar.write("Nenhum lead ainda.")

# ----------------------------------------------------------------------------
# Abas
# ----------------------------------------------------------------------------
tab_search, tab_approve, tab_send, tab_leads = st.tabs(
    ["1. Buscar", "2. Aprovar mensagens", "3. Enviar", "Todos os leads"]
)

# ---- 1. Buscar --------------------------------------------------------------
with tab_search:
    st.header("Buscar empresas sem site")
    c1, c2 = st.columns(2)
    niche = c1.text_input("Tipo de negócio", placeholder="barbearia")
    city = c2.text_input("Cidade", placeholder="Campinas, SP")
    c3, c4 = st.columns(2)
    pages = c3.slider("Páginas de resultados (20 empresas por página)", 1, 3, 1,
                      help="Cada página consome seu crédito do Google. Comece com 1.")
    n_draft = c4.number_input("Quantas mensagens gerar", min_value=1, max_value=50, value=10)

    if st.button("🔎 Buscar e preparar mensagens", type="primary"):
        if not niche.strip() or not city.strip():
            st.warning("Preencha o tipo de negócio e a cidade.")
        elif not P.PLACES_KEY:
            st.error("Falta a chave do Google (GOOGLE_PLACES_API_KEY) no arquivo .env.")
        else:
            log = ""
            with st.spinner("Trabalhando... pode levar alguns minutos."):
                out = run_step(P.collect, niche.strip(), city.strip(), pages, False)
                log += out
                if "ERRO" not in out:
                    log += run_step(P.enrich, 100)
                    log += run_step(P.score)
                    log += run_step(P.draft, int(n_draft))
            if "ERRO" in log:
                st.error("Algo deu errado. Veja o registro abaixo.")
            else:
                st.success("Pronto! Vá para a aba “2. Aprovar mensagens”.")
            st.code(log or "ok")

# ---- 2. Aprovar -------------------------------------------------------------
with tab_approve:
    st.header("Aprovar mensagens")
    drafted = fetch("SELECT * FROM leads WHERE state='drafted' ORDER BY score DESC")
    if not drafted:
        st.info("Nenhuma mensagem esperando aprovação. Use a aba “1. Buscar”.")
    for r in drafted:
        pid = r["place_id"]
        title = f"{r['name']}  ·  nota do lead {r['score']}  ·  Google {r['rating']} ({r['reviews_count']} avaliações)"
        with st.expander(title):
            links = []
            if r["instagram"]:
                links.append(f"[Instagram]({r['instagram']})")
            if r["facebook"]:
                links.append(f"[Facebook]({r['facebook']})")
            if r["maps_url"]:
                links.append(f"[Google Maps]({r['maps_url']})")
            st.markdown(" · ".join(links) if links else "_Nenhum link encontrado_")
            st.caption(f"Telefone: {r['phone'] or '-'}" + ("" if r["whatsapp"] else "  (sem celular/WhatsApp)"))
            msg = st.text_area("Mensagem (pode editar)", r["message"], height=190, key=f"msg_{pid}")
            a, b = st.columns(2)
            if a.button("✅ Aprovar", key=f"ok_{pid}"):
                execute("UPDATE leads SET message=?, state='approved' WHERE place_id=?", (msg, pid))
                st.rerun()
            if b.button("⏭️ Pular", key=f"skip_{pid}"):
                execute("UPDATE leads SET state='skipped' WHERE place_id=?", (pid,))
                st.rerun()

# ---- 3. Enviar --------------------------------------------------------------
with tab_send:
    st.header("Enviar")
    done = sent_today()
    remaining = P.DAILY_LIMIT - done
    st.write(f"Enviadas hoje: **{done}** de {P.DAILY_LIMIT}")
    if remaining <= 0:
        st.warning("Limite de hoje atingido. Volte amanhã.")
    st.caption(
        "Deixe o WhatsApp Web logado no navegador. Clique em “Abrir WhatsApp”, envie a mensagem lá "
        "e depois volte aqui e clique em “Já enviei”."
    )

    blocked = {r[0] for r in fetch("SELECT phone FROM optout")}
    approved = fetch("SELECT * FROM leads WHERE state='approved' ORDER BY score DESC")
    approved = [r for r in approved if not (r["whatsapp"] and r["whatsapp"] in blocked)]
    if not approved:
        st.info("Nenhuma mensagem aprovada esperando envio.")
    for r in approved:
        pid = r["place_id"]
        with st.container(border=True):
            st.markdown(f"**{r['name']}**  ·  {r['phone'] or '-'}")
            st.write(r["message"])
            c1, c2, c3 = st.columns(3)
            if r["whatsapp"]:
                url = f"https://wa.me/{r['whatsapp']}?text={quote(r['message'])}"
                c1.link_button("📲 Abrir WhatsApp", url, disabled=remaining <= 0)
            else:
                c1.caption("Sem celular: use outro canal (ligação, Instagram).")
            if c2.button("✔️ Já enviei", key=f"sent_{pid}", disabled=remaining <= 0):
                execute("UPDATE leads SET state='sent', sent_at=datetime('now') WHERE place_id=?", (pid,))
                st.rerun()
            if c3.button("⏭️ Pular", key=f"skip2_{pid}"):
                execute("UPDATE leads SET state='skipped' WHERE place_id=?", (pid,))
                st.rerun()

# ---- Todos os leads ---------------------------------------------------------
with tab_leads:
    st.header("Todos os leads")
    rows = fetch(
        "SELECT name, state, score, rating, reviews_count, phone, instagram, facebook, "
        "maps_url, niche, city, message FROM leads ORDER BY score DESC"
    )
    if rows:
        df = pd.DataFrame([dict(r) for r in rows])
        st.dataframe(
            df,
            use_container_width=True,
            column_config={
                "instagram": st.column_config.LinkColumn("instagram"),
                "facebook": st.column_config.LinkColumn("facebook"),
                "maps_url": st.column_config.LinkColumn("maps_url"),
            },
        )
        st.download_button(
            "⬇️ Baixar planilha (CSV)",
            df.to_csv(index=False).encode("utf-8-sig"),
            "leads.csv",
            "text/csv",
        )
    else:
        st.info("Nenhum lead ainda.")

    st.divider()
    st.subheader("Refazer busca de Instagram/Facebook")
    st.caption("Útil se você colocou a chave da SerpAPI depois de já ter buscado empresas.")
    if st.button("🔄 Buscar redes sociais dos leads que não têm"):
        if not P.SERPAPI_KEY:
            st.error("Falta a chave SERPAPI_KEY no arquivo .env.")
        else:
            execute(
                "UPDATE leads SET state='new' WHERE state IN ('enriched','scored') "
                "AND instagram='' AND facebook=''"
            )
            with st.spinner("Buscando..."):
                log = run_step(P.enrich, 30) + run_step(P.score)
            st.code(log)

    st.divider()
    st.subheader("Não contatar mais")
    phone = st.text_input("Número de quem pediu para parar", placeholder="19 91234-5678")
    if st.button("🚫 Bloquear número") and phone.strip():
        st.success(run_step(P.optout, phone.strip()))

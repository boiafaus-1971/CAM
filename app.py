import os
import re
import json
import secrets
from io import StringIO

import pandas as pd
from flask import Flask, request, jsonify, Response
from flask_cors import CORS

app = Flask(__name__, static_folder="static", static_url_path="/static")
CORS(app)  # non indispensabile ora che è tutto sullo stesso dominio, ma non dà fastidio

# Password per proteggere l'upload: impostala come variabile d'ambiente
# UPLOAD_PASSWORD sul servizio di hosting (Render), non lasciarla nel codice.
UPLOAD_PASSWORD = os.environ.get("UPLOAD_PASSWORD", "cambia-questa-password")

POOL_FILE = "pool.json"
# Dizionario incluso nel repository, usato quando non c'è un pool caricato da /admin
DEFAULT_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dizionario.csv")

# ---------- Stessa logica di pulizia usata finora ----------

PIEMONT_TOKENS = {
    'ij', 'del', 'dla', 'dij', 'ed', 'an', 'per', 'na', 'el', 'le', 'dj', 'ant',
    'sla', 'sl', 'ste', 'sto', 'coma', 'pi', 'pa', 'esta', 'sti', 'so', 'es',
    'al', 'ai', 'ej', 'edla', 'edl'
}

COMBINING_CIRC = '\u0302'


def tokenize(word: str) -> list[str]:
    """Divide una parola montatese nelle sue unità ortografiche (grafemi),
    mantenendo intatti gli accenti e trattando i digrammi/trigrammi
    dell'ortografia locale (s-c, n-, eu, e qualunque lettera + accento
    circonflesso combinante, es. r̂) come un'unica 'lettera'."""
    tokens = []
    i = 0
    n = len(word)
    lower = word.lower()
    while i < n:
        if lower[i:i+3] == 's-c':
            tokens.append(word[i:i+3]); i += 3; continue
        if i + 1 < n and word[i+1] == COMBINING_CIRC and word[i].isalpha():
            tokens.append(word[i:i+2]); i += 2; continue
        if lower[i:i+2] == 'n-':
            tokens.append(word[i:i+2]); i += 2; continue
        if lower[i:i+2] == 'eu':
            tokens.append(word[i:i+2]); i += 2; continue
        tokens.append(word[i]); i += 1
    return tokens


def decode_csv_bytes(csv_bytes: bytes) -> str:
    # Prova diverse codifiche comuni: i CSV esportati da Excel in Italia
    # spesso non sono in UTF-8 ma in Windows-1252 (cp1252) o Latin-1.
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return csv_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    # ultima spiaggia: non fallire mai, sostituisce i byte non validi
    return csv_bytes.decode("utf-8", errors="replace")


def clean_and_build_pool(csv_bytes: bytes) -> list[dict]:
    df = pd.read_csv(StringIO(decode_csv_bytes(csv_bytes)))
    df = df[["MON", "ITA"]].dropna()
    df["MON"] = df["MON"].astype(str).str.strip()
    df["ITA"] = df["ITA"].astype(str).str.strip()

    mon_set = set(df["MON"].str.lower())
    bad_patterns = re.compile(r"(?i)(rimando|non trovato|^v\.\s|todo|mdd)")
    allowed_clue = re.compile(r"^[A-Za-zàèéìòù' \-]+$")

    def ok_clue(c: str) -> bool:
        if bad_patterns.search(c):
            return False
        if not allowed_clue.match(c):
            return False
        if len(c) < 3 or len(c) > 30:
            return False
        words = [w.lower().strip(".,;:!?") for w in c.split()]
        for w in words:
            if w in PIEMONT_TOKENS:
                return False
            if w in mon_set and len(w) > 2:
                return False
        return True

    mask_mon = df["MON"].apply(
        lambda w: bool(re.fullmatch(
            r"[A-Za-zÀÁÈÉËÌÒÓÙàáèéëìòóù" + COMBINING_CIRC + r"\-]{3,14}", w
        ))
    )
    clean = df[mask_mon].copy()
    clean = clean[clean["ITA"].apply(ok_clue)]
    clean["TOKENS"] = clean["MON"].apply(tokenize)
    clean["NLETTERS"] = clean["TOKENS"].apply(len)
    clean["DEDUP_KEY"] = clean["MON"].str.lower()
    clean = clean.drop_duplicates(subset="DEDUP_KEY")
    clean = clean[clean["ITA"].str.lower() != clean["MON"].str.lower()]
    clean = clean[(clean["NLETTERS"] >= 3) & (clean["NLETTERS"] <= 8)]

    pool = clean[["MON", "ITA", "TOKENS"]].rename(
        columns={"MON": "display", "ITA": "clue", "TOKENS": "tokens"}
    )
    pool = pool.sample(frac=1, random_state=1).reset_index(drop=True).head(800)
    return pool.to_dict(orient="records")


def load_default_pool():
    """Costruisce il pool dal CSV incluso nel repository (dizionario.csv).
    Serve perché sul piano Free di Render il disco si azzera ad ogni riavvio
    o deploy: il dizionario nel repository è sempre disponibile."""
    if not os.path.exists(DEFAULT_CSV):
        return None
    with open(DEFAULT_CSV, "rb") as f:
        pool = clean_and_build_pool(f.read())
    try:
        with open(POOL_FILE, "w", encoding="utf-8") as f:
            json.dump(pool, f, ensure_ascii=False)
    except OSError:
        pass  # se non si può scrivere, il pool viene comunque restituito
    return pool


@app.route("/pool", methods=["GET"])
def get_pool():
    # 1) dizionario caricato da /admin (finché il servizio non si riavvia)
    if os.path.exists(POOL_FILE):
        with open(POOL_FILE, "r", encoding="utf-8") as f:
            return jsonify(json.load(f))
    # 2) altrimenti il dizionario nel repository (dizionario.csv)
    try:
        pool = load_default_pool()
    except Exception as e:
        return jsonify({"error": f"Errore nel dizionario del repository: {e}"}), 500
    if pool is None:
        return jsonify({"error": "Nessun dizionario ancora caricato"}), 404
    return jsonify(pool)


@app.route("/upload", methods=["POST"])
def upload():
    password = request.form.get("password", "")
    if not secrets.compare_digest(password, UPLOAD_PASSWORD):
        return jsonify({"error": "Password errata"}), 401

    file = request.files.get("file")
    if file is None:
        return jsonify({"error": "Nessun file inviato"}), 400

    try:
        pool = clean_and_build_pool(file.read())
    except Exception as e:
        return jsonify({"error": f"Errore nel file: {e}"}), 400

    with open(POOL_FILE, "w", encoding="utf-8") as f:
        json.dump(pool, f, ensure_ascii=False)

    return jsonify({"ok": True, "words_loaded": len(pool)})


@app.route("/", methods=["GET"])
def index():
    return app.send_static_file("index.html")


@app.route("/admin", methods=["GET"])
def admin_page():
    html = """
    <!DOCTYPE html>
    <html lang="it"><head><meta charset="UTF-8">
    <title>Carica dizionario montatese</title>
    <style>
      body{font-family:sans-serif;max-width:480px;margin:60px auto;padding:0 20px;}
      input,button{font-size:15px;padding:8px;margin:6px 0;width:100%;box-sizing:border-box;}
      button{background:#7c2e2e;color:white;border:none;border-radius:4px;cursor:pointer;}
      #result{margin-top:14px;font-size:14px;}
    </style></head>
    <body>
      <h2>Carica nuovo dizionario (CSV)</h2>
      <form id="f">
        <input type="password" name="password" placeholder="Password" required>
        <input type="file" name="file" accept=".csv" required>
        <button type="submit">Carica</button>
      </form>
      <div id="result"></div>
      <script>
        document.getElementById('f').addEventListener('submit', async (e)=>{
          e.preventDefault();
          const res = document.getElementById('result');
          res.textContent = 'Caricamento...';
          const fd = new FormData(e.target);
          try{
            const r = await fetch('/upload', {method:'POST', body: fd});
            const data = await r.json();
            if(r.ok){ res.textContent = 'Fatto! ' + data.words_loaded + ' parole caricate.'; }
            else { res.textContent = 'Errore: ' + data.error; }
          }catch(err){ res.textContent = 'Errore di rete: ' + err; }
        });
      </script>
    </body></html>
    """
    return Response(html, mimetype="text/html")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)

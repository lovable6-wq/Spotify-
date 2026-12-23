import os, re, json, time, sqlite3, asyncio, logging, traceback
from pathlib import Path
import httpx
import discord
from discord import app_commands
from discord.ext import commands
from playwright.async_api import async_playwright

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------
TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
HIT_USER_ID = int(os.getenv("HIT_USER_ID", "0") or "0")
PROXY = os.getenv("SPOTIFY_PROXY", "").strip()
CONCURRENCY = max(1, int(os.getenv("SPOTIFY_CONCURRENCY", "2") or "2"))
SPOTIFY_DOMAIN = ".spotify.com"
DB = Path("/app/data/vault.db")
TOKEN_RETRIES = 3
TOKEN_TIMEOUT = 20
PW_TIMEOUT = 45
AUTO_DELETE_DELAY = 0  # borra inmediatamente el mensaje con TXT

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler()],
)
log = logging.getLogger("sp-bot")

# ---------------------------------------------------------------------------
# HELPERS DE SEGURIDAD
# ---------------------------------------------------------------------------
def safe(fn, *a, default=None, **kw):
    """Ejecuta fn sin dejar escapar excepciones."""
    try:
        return fn(*a, **kw)
    except Exception as e:
        log.error(f"safe() fallo en {getattr(fn,'__name__','?')}: {e}")
        return default

def short(txt, n=180):
    try:
        return (str(txt)[:n]).replace("`", "'")
    except Exception:
        return "?"

# ---------------------------------------------------------------------------
# BASE DE DATOS
# ---------------------------------------------------------------------------
def db():
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    try:
        with db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS cookies(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT, cookies_json TEXT, account_email TEXT,
                account_country TEXT, account_product TEXT,
                status TEXT DEFAULT 'unused', joined_url TEXT,
                joined_at REAL, created_at REAL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS hits(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cookie_id INTEGER, link TEXT, status TEXT, plan TEXT,
                account TEXT, detail TEXT, ts REAL)""")
            cols = [r[1] for r in c.execute("PRAGMA table_info(cookies)").fetchall()]
            for col, typ in [("account_country", "TEXT"), ("account_product", "TEXT")]:
                if col not in cols:
                    c.execute(f"ALTER TABLE cookies ADD COLUMN {col} {typ}")
            c.commit()
    except Exception as e:
        log.error(f"init_db error: {e}")

def add_cookie(name, cookies, email=None, country=None, product=None):
    try:
        with db() as c:
            cur = c.execute(
                "INSERT INTO cookies(name,cookies_json,account_email,account_country,account_product,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (name, json.dumps(cookies), email, country, product, time.time()))
            cid = cur.lastrowid; c.commit()
        return cid
    except Exception as e:
        log.error(f"add_cookie error: {e}")
        return None

def list_cookies():
    try:
        with db() as c:
            rows = c.execute("""SELECT id,name,account_email,account_country,account_product,
                                status,joined_url,joined_at FROM cookies ORDER BY id""").fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        log.error(f"list_cookies error: {e}")
        return []

def get_cookie(cid):
    try:
        with db() as c:
            row = c.execute("SELECT * FROM cookies WHERE id=?", (cid,)).fetchone()
        return dict(row) if row else None
    except Exception as e:
        log.error(f"get_cookie error: {e}")
        return None

def available_cookies():
    try:
        with db() as c:
            rows = c.execute("SELECT id,name,cookies_json FROM cookies WHERE status='unused' ORDER BY id").fetchall()
        out = []
        for r in rows:
            try:
                out.append({"id": r["id"], "name": r["name"], "cookies": json.loads(r["cookies_json"])})
            except Exception:
                continue
        return out
    except Exception as e:
        log.error(f"available_cookies error: {e}")
        return []

def update_account_info(cid, email=None, country=None, product=None):
    try:
        with db() as c:
            c.execute("""UPDATE cookies SET
                         account_email=COALESCE(?,account_email),
                         account_country=COALESCE(?,account_country),
                         account_product=COALESCE(?,account_product)
                         WHERE id=?""", (email, country, product, cid))
            c.commit()
    except Exception as e:
        log.error(f"update_account_info error: {e}")

def mark_joined(cid, url, email=None, country=None, product=None):
    try:
        with db() as c:
            c.execute("""UPDATE cookies SET status='joined',joined_url=?,joined_at=?,
                         account_email=COALESCE(?,account_email),
                         account_country=COALESCE(?,account_country),
                         account_product=COALESCE(?,account_product)
                         WHERE id=?""", (url, time.time(), email, country, product, cid))
            c.commit()
    except Exception as e:
        log.error(f"mark_joined error: {e}")

def mark_invalid(cid):
    try:
        with db() as c:
            c.execute("UPDATE cookies SET status='invalid' WHERE id=?", (cid,)); c.commit()
    except Exception as e:
        log.error(f"mark_invalid error: {e}")

def clean_invalid():
    try:
        with db() as c:
            n = c.execute("DELETE FROM cookies WHERE status='invalid'").rowcount
            c.commit()
        return n
    except Exception as e:
        log.error(f"clean_invalid error: {e}")
        return 0

def delete_all_cookies():
    try:
        with db() as c:
            n = c.execute("DELETE FROM cookies").rowcount
            c.commit()
        return n
    except Exception as e:
        log.error(f"delete_all_cookies error: {e}")
        return 0

def save_hit(cid, link, status, plan, account, detail):
    try:
        with db() as c:
            c.execute("INSERT INTO hits(cookie_id,link,status,plan,account,detail,ts) VALUES(?,?,?,?,?,?,?)",
                      (cid, link, status, plan, account, detail, time.time())); c.commit()
    except Exception as e:
        log.error(f"save_hit error: {e}")

# ---------------------------------------------------------------------------
# PARSER DE COOKIES (corregido: #HttpOnly_, multi-formato)
# ---------------------------------------------------------------------------
def parse_cookies(text: str) -> dict:
    text = (text or "").strip()
    if not text:
        return {}
    # JSON
    if text.startswith("[") or text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, list):
                return {c["name"]: c["value"] for c in data
                        if isinstance(c, dict) and "name" in c and "value" in c}
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
        except Exception:
            pass
    # Netscape (tab-separated)
    if "\t" in text:
        out = {}
        for raw_line in text.splitlines():
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
            elif line.startswith("#"):
                continue
            p = line.split("\t")
            if len(p) >= 7:
                name, value = p[5].strip(), p[6].strip()
                if name:
                    out[name] = value
        if out:
            return out
    # Raw blob: a=b; c=d
    out = {}
    for pair in re.split(r"[;\n]", text):
        if "=" in pair:
            k, v = pair.strip().split("=", 1)
            if k and v:
                out[k.strip()] = v.strip()
    return out

def parse_multi_cookies(text: str) -> list[dict]:
    """Un TXT con N cookies. Soporta separadores ===/---/***/doble línea o múltiples sp_dc=."""
    text = (text or "").strip()
    if not text:
        return []
    blocks = re.split(r"\n\s*(?:={3,}|-{3,}|\*{3,})\s*\n|\n\s*\n+", text)
    result = []
    for b in blocks:
        b = b.strip()
        if not b:
            continue
        c = parse_cookies(b)
        if c:
            result.append(c)
    if len(result) <= 1 and text.count("sp_dc") > 1:
        parts = re.split(r"(?=sp_dc\s*=)", text)
        alt = []
        for p in parts:
            if "sp_dc" not in p:
                continue
            c = parse_cookies(p)
            if c:
                alt.append(c)
        if alt:
            result = alt
    return result

# ---------------------------------------------------------------------------
# VALIDACIÓN RÁPIDA (con reintentos)
# ---------------------------------------------------------------------------
TOKEN_URL = "https://open.spotify.com/get_access_token?reason=transport&productType=web_player"

async def get_access_token(cookies: dict):
    sp_dc = cookies.get("sp_dc")
    if not sp_dc:
        return None
    h = {"User-Agent": UA, "Cookie": f"sp_dc={sp_dc}"}
    for attempt in range(1, TOKEN_RETRIES + 1):
        try:
            async with httpx.AsyncClient(timeout=TOKEN_TIMEOUT, proxy=PROXY or None) as c:
                r = await c.get(TOKEN_URL, headers=h)
                if r.status_code == 200:
                    data = r.json()
                    if data.get("isAnonymous"):
                        return None
                    if data.get("accessToken"):
                        return data
            await asyncio.sleep(0.8 * attempt)
        except Exception as e:
            log.warning(f"get_access_token intento {attempt}/{TOKEN_RETRIES}: {e}")
            await asyncio.sleep(0.8 * attempt)
    return None

async def get_me(access_token: str):
    h = {"Authorization": f"Bearer {access_token}"}
    for attempt in range(1, TOKEN_RETRIES + 1):
        try:
            async with httpx.AsyncClient(timeout=TOKEN_TIMEOUT, proxy=PROXY or None) as c:
                r = await c.get("https://api.spotify.com/v1/me", headers=h)
                if r.status_code == 200:
                    return r.json()
            await asyncio.sleep(0.6 * attempt)
        except Exception as e:
            log.warning(f"get_me intento {attempt}/{TOKEN_RETRIES}: {e}")
            await asyncio.sleep(0.6 * attempt)
    return None

async def fast_validate(cookies: dict):
    try:
        tok = await get_access_token(cookies)
        if not tok:
            return False, None
        me = await get_me(tok.get("accessToken", "")) or {}
        info = {
            "email": me.get("email"),
            "country": me.get("country"),
            "product": me.get("product"),
            "display_name": me.get("display_name"),
            "id": me.get("id"),
            "token_exp_ms": tok.get("accessTokenExpirationTimestampMs"),
        }
        return True, info
    except Exception as e:
        log.error(f"fast_validate error: {e}")
        return False, None

# ---------------------------------------------------------------------------
# CHECKER (Playwright, con todos los resguardos)
# ---------------------------------------------------------------------------
FULL_PATTERNS = [
    "family plan you tried to join is full",
    "plan familiar al que intentas unirte está completo",
    "plan is full", "familia está llena", "no more spots",
    "capacity", "lleno", "completo",
]
EXPIRED_PATTERNS = [
    "invalid link", "link expired", "no longer valid",
    "enlace no es válido", "invitación ha expirado", "caducado",
    "out of tune", "expired",
]
JOINED_PATTERNS = [
    "welcome to family", "you're in", "you are in", "joined",
    "bienvenido", "disfruta", "success", "you've joined",
]
NEEDS_ADDRESS_PATTERNS = [
    "confirm your address", "confirma tu dirección",
    "enter your address", "ingresa tu dirección",
]
ALREADY_PATTERNS = [
    "already a member", "already in this plan", "ya eres miembro",
    "already part of a family", "ya perteneces",
]
CANT_JOIN_PATTERNS = [
    "you can't join this plan", "no puedes unirte a este plan",
    "can't join", "cannot join",
]
TWELVE_MONTH_PATTERNS = [
    "12 months", "12 meses", "can't join a different family",
    "can't join a different family or duo",
]
COUNTRY_PATTERNS = ["country", "país", "region", "región", "different country"]
QR_PATTERNS = [
    "scan the qr", "escanear el código", "qr code",
    "verification required", "verificación requerida",
]

async def _body(page) -> str:
    try:
        return (await page.locator("body").inner_text()).lower()
    except Exception:
        return ""

def _first_match(body, patterns) -> bool:
    try:
        return any(p in body for p in patterns)
    except Exception:
        return False

async def check_link(browser, cookies: dict, url: str, address: str | None = None):
    out = {"status": "unknown", "detail": "", "plan": None,
           "account": None, "country": None, "product": None, "final_url": None}
    ctx = None
    try:
        # 1. validación rápida (evita abrir browser si la cookie está muerta)
        ok, info = await fast_validate(cookies)
        if not ok:
            out["status"] = "invalid_cookie"
            out["detail"] = "sp_dc inválido o expirado"
            return out
        out["account"] = info.get("email")
        out["country"] = info.get("country")
        out["product"] = info.get("product")

        # 2. navegar y hacer join
        try:
            ctx = await asyncio.wait_for(
                browser.new_context(user_agent=UA, locale="en-US"),
                timeout=15)
        except Exception as e:
            out["status"] = "error"; out["detail"] = f"browser context: {e}"
            return out

        join_responses = []
        try:
            await ctx.add_cookies([
                {"name": n, "value": v, "domain": SPOTIFY_DOMAIN, "path": "/", "secure": True}
                for n, v in cookies.items()
            ])
        except Exception as e:
            out["status"] = "error"; out["detail"] = f"add_cookies: {e}"
            return out

        page = None
        try:
            page = await ctx.new_page()
        except Exception as e:
            out["status"] = "error"; out["detail"] = f"new_page: {e}"
            return out

        try:
            async def on_response(resp):
                if "/family/" in resp.url and resp.request.method in ("POST", "PUT"):
                    join_responses.append(resp)
            page.on("response", on_response)
        except Exception:
            pass

        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=PW_TIMEOUT * 1000)
        except Exception as e:
            out["status"] = "error"; out["detail"] = f"goto: {e}"
            return out
        await page.wait_for_timeout(2500)
        out["final_url"] = page.url

        if "/login" in page.url or "/signup" in page.url:
            out["status"] = "invalid_cookie"
            out["detail"] = "Redirigido a login (cookie muerta)"
            return out

        body = await _body(page)
        if _first_match(body, FULL_PATTERNS):
            out["status"] = "full"; out["detail"] = "Plan lleno"; return out
        if _first_match(body, EXPIRED_PATTERNS):
            out["status"] = "expired"; out["detail"] = "Link expirado"; return out
        if _first_match(body, ALREADY_PATTERNS):
            out["status"] = "already_member"; out["plan"] = "Family"
            out["detail"] = "Ya está en un plan"; return out
        if _first_match(body, TWELVE_MONTH_PATTERNS):
            out["status"] = "twelve_month"; out["detail"] = "Restricción de 12 meses"; return out
        if _first_match(body, CANT_JOIN_PATTERNS):
            out["status"] = "cant_join"; out["detail"] = "No puedes unirte"; return out
        if _first_match(body, QR_PATTERNS):
            out["status"] = "qr_required"; out["detail"] = "Requiere verificación QR"; return out

        # 3. click accept
        accept = None
        for sel in [
            "button:has-text('Accept invite')", "button:has-text('Aceptar invitación')",
            "a:has-text('Accept invite')", "a:has-text('Aceptar invitación')",
            "button:has-text('Accept')", "button:has-text('Aceptar')",
            "button:has-text('Continue')", "button:has-text('Continuar')",
        ]:
            try:
                loc = page.locator(sel).first
                if await loc.count() > 0:
                    accept = loc; break
            except Exception:
                continue

        if accept is None:
            if _first_match(body, NEEDS_ADDRESS_PATTERNS):
                out["status"] = "needs_address"; out["detail"] = "Pide dirección"; return out
            out["detail"] = "No se encontró botón de aceptar"
            return out

        try:
            await accept.click(timeout=10000)
        except Exception as e:
            out["status"] = "error"; out["detail"] = f"click accept: {e}"; return out

        await page.wait_for_timeout(4500)
        out["final_url"] = page.url
        body = await _body(page)

        # 4. botón "sí, continuar" si aparece
        try:
            yes_btn = page.locator(
                "button:has-text('Yes, continue'), button:has-text('Sí, continuar'), button:has-text('Yes')"
            ).first
            if await yes_btn.count() > 0:
                await yes_btn.click(timeout=5000)
                await page.wait_for_timeout(2500)
        except Exception:
            pass

        # 5. input de dirección
        try:
            addr_input = page.locator(
                "input[name='address'], input[placeholder*='address' i], "
                "input[placeholder*='dirección' i], input[placeholder*='street' i], "
                "input[placeholder*='calle' i]"
            ).first
            if await addr_input.count() > 0 and address:
                await addr_input.fill(address)
                submit = page.locator(
                    "button[type='submit'], button:has-text('Confirm'), "
                    "button:has-text('Confirmar'), button:has-text('Submit')"
                ).first
                if await submit.count() > 0:
                    await submit.click()
                    await page.wait_for_timeout(4500)
                    body = await _body(page)
        except Exception:
            pass

        # 6. evaluar resultado
        if _first_match(body, JOINED_PATTERNS):
            out["status"] = "joined"; out["plan"] = "Family"
            out["detail"] = "Unido al plan Familiar"
        elif _first_match(body, FULL_PATTERNS):
            out["status"] = "full"; out["detail"] = "Plan lleno"
        elif _first_match(body, EXPIRED_PATTERNS):
            out["status"] = "expired"; out["detail"] = "Link expirado"
        elif _first_match(body, TWELVE_MONTH_PATTERNS):
            out["status"] = "twelve_month"; out["detail"] = "Restricción de 12 meses"
        elif _first_match(body, CANT_JOIN_PATTERNS):
            out["status"] = "cant_join"; out["detail"] = "No puedes unirte"
        elif _first_match(body, QR_PATTERNS):
            out["status"] = "qr_required"; out["detail"] = "Requiere QR"
        elif _first_match(body, COUNTRY_PATTERNS) and "address" not in body:
            out["status"] = "country_mismatch"; out["detail"] = "País no coincide"
        elif _first_match(body, NEEDS_ADDRESS_PATTERNS) and not address:
            out["status"] = "needs_address"; out["detail"] = "Pide dirección"
        elif _first_match(body, ALREADY_PATTERNS):
            out["status"] = "already_member"; out["plan"] = "Family"
            out["detail"] = "Ya es miembro"
        else:
            for resp in join_responses[:3]:
                try:
                    st = resp.status
                    txt = (await resp.text()).lower()
                    if st in (200, 201, 204) and "full" not in txt:
                        out["status"] = "joined"; out["plan"] = "Family"
                        out["detail"] = f"Join OK (HTTP {st})"; break
                    if "full" in txt or st in (409, 403):
                        out["status"] = "full"; out["detail"] = f"Join falló (HTTP {st})"; break
                    if "12 months" in txt or "twelve" in txt:
                        out["status"] = "twelve_month"; out["detail"] = "Restricción 12 meses"; break
                except Exception:
                    continue
            if out["status"] == "unknown":
                out["detail"] = "Resultado no reconocido"
        return out
    except Exception as e:
        log.error(f"check_link excepción: {e}\n{traceback.format_exc()}")
        out["status"] = "error"; out["detail"] = f"{type(e).__name__}: {e}"
        return out
    finally:
        if ctx is not None:
            try:
                await ctx.close()
            except Exception:
                pass

# ---------------------------------------------------------------------------
# DISCORD
# ---------------------------------------------------------------------------
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)
tree = bot.tree

_pw = None
_browser = None
_lock = asyncio.Lock()
_sem = asyncio.Semaphore(CONCURRENCY)

async def get_browser():
    global _pw, _browser
    async with _lock:
        if _browser is not None:
            return _browser
        try:
            _pw = await async_playwright().start()
            _browser = await _pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
                      "--disable-blink-features=AutomationControlled"])
            log.info("Browser lanzado")
            return _browser
        except Exception as e:
            log.error(f"get_browser error: {e}")
            _browser = None
            return None

async def restart_browser():
    global _pw, _browser
    try:
        if _browser:
            await _browser.close()
    except Exception:
        pass
    try:
        if _pw:
            await _pw.stop()
    except Exception:
        pass
    _browser = None; _pw = None
    return await get_browser()

STATUS_EMOJI = {
    "joined": "🎉", "full": "❌", "expired": "⏰", "invalid_cookie": "🚫",
    "needs_address": "⚠️", "already_member": "ℹ️", "cant_join": "🚫",
    "twelve_month": "⛔", "country_mismatch": "🌍", "qr_required": "📱",
    "unknown": "❓", "error": "💥",
}
STATUS_COLOR = {
    "joined": 0x1DB954, "full": 0xF87171, "expired": 0xFBBF24,
    "invalid_cookie": 0x9CA3AF, "needs_address": 0xF97316,
    "already_member": 0x60A5FA, "cant_join": 0xEF4444,
    "twelve_month": 0xB91C1C, "country_mismatch": 0xA855F7,
    "qr_required": 0x8B5CF6, "unknown": 0x6B7280, "error": 0xDC2626,
}
STATUS_ES = {
    "joined": "UNIDA", "full": "LLENO", "expired": "EXPIRADO",
    "invalid_cookie": "COOKIE INVÁLIDA", "needs_address": "PIDE DIRECCIÓN",
    "already_member": "YA ES MIEMBRO", "cant_join": "NO PUEDE UNIRSE",
    "twelve_month": "RESTRICCIÓN 12M", "country_mismatch": "PAÍS DISTINTO",
    "qr_required": "REQUIERE QR", "unknown": "DESCONOCIDO", "error": "ERROR",
}

def build_embed(cid, name, link, r):
    st = r.get("status", "unknown")
    emoji = STATUS_EMOJI.get(st, "❓")
    embed = discord.Embed(
        title=f"{emoji} Spotify Family — {STATUS_ES.get(st, st.upper())}",
        description=short(r.get("detail", ""), 300),
        color=STATUS_COLOR.get(st, 0x6B7280),
        timestamp=discord.utils.utcnow())
    embed.add_field(name="Plan", value=r.get("plan") or "Family", inline=True)
    embed.add_field(name="Cookie", value=f"#{cid} `{short(name, 30)}`", inline=True)
    if r.get("account"): embed.add_field(name="Cuenta", value=short(r["account"], 60), inline=True)
    if r.get("country"): embed.add_field(name="País", value=r["country"], inline=True)
    if r.get("product"): embed.add_field(name="Producto", value=r["product"], inline=True)
    embed.add_field(name="Invitación", value=f"```{short(link, 170)}```", inline=False)
    return embed

async def send_to_user(channel, target_user, embed):
    """DM al usuario; si falla, cae al canal."""
    try:
        await target_user.send(embed=embed)
        return
    except Exception as e:
        log.warning(f"DM fallo para {target_user}: {e}")
    # HIT_USER_ID fallback
    if HIT_USER_ID:
        try:
            u = await bot.fetch_user(HIT_USER_ID)
            await u.send(embed=embed)
            return
        except Exception as e:
            log.warning(f"DM fallback HIT_USER_ID fallo: {e}")
    # Canal fallback
    if channel is not None:
        try:
            await channel.send(embed=embed)
        except Exception as e:
            log.error(f"tampoco se pudo enviar al canal: {e}")

async def send_text_to_user(channel, target_user, content=None, embed=None):
    try:
        kwargs = {}
        if content: kwargs["content"] = content
        if embed: kwargs["embed"] = embed
        await target_user.send(**kwargs)
        return
    except Exception as e:
        log.warning(f"DM texto fallo para {target_user}: {e}")
    if channel is not None:
        try:
            kwargs = {}
            if content: kwargs["content"] = content
            if embed: kwargs["embed"] = embed
            await channel.send(**kwargs)
        except Exception as e:
            log.error(f"tampoco se pudo enviar al canal: {e}")

# ---------------------------------------------------------------------------
# PENDING UPLOADS
# ---------------------------------------------------------------------------
pending_upload: dict[int, tuple[str, discord.abc.User, bool]] = {}

# ---------------------------------------------------------------------------
# PROCESADORES
# ---------------------------------------------------------------------------
async def process_cookies_file(channel, raw_text: str, target_user: discord.abc.User, replace: bool = False):
    try:
        if replace:
            n = delete_all_cookies()
            log.info(f"Vault limpiado: {n} cookies borradas antes de importar")
        blocks = parse_multi_cookies(raw_text)
        if not blocks:
            await send_text_to_user(channel, target_user,
                                    "❌ El archivo no contiene cookies válidas.")
            return

        added, invalid, lines = 0, 0, []
        for i, cookies in enumerate(blocks, 1):
            try:
                ok, info = await fast_validate(cookies)
            except Exception as e:
                log.error(f"validar bloque {i}: {e}")
                ok, info = False, None
            if ok:
                name = f"auto_{i}_{info.get('country') or '??'}"
                cid = add_cookie(name, cookies, email=info.get("email"),
                                 country=info.get("country"), product=info.get("product"))
                if cid:
                    added += 1
                    lines.append(
                        f"✅ `#{cid}` **{name}** · 📧 `{info.get('email')}` · "
                        f"🌍 `{info.get('country')}` · 🎫 `{info.get('product')}`")
                else:
                    invalid += 1
                    lines.append(f"❌ Bloque #{i} — error guardando")
            else:
                invalid += 1
                lines.append(f"❌ Bloque #{i} — cookie inválida o sp_dc ausente")

        embed = discord.Embed(
            title=f"📦 Cookies procesadas — {added} válidas / {invalid} inválidas",
            description="\n".join(lines[:25]) + ("\n... truncado" if len(lines) > 25 else ""),
            color=0x1DB954 if added else 0xF87171)
        await send_text_to_user(channel, target_user, embed=embed)
    except Exception as e:
        log.error(f"process_cookies_file error: {e}\n{traceback.format_exc()}")
        await send_text_to_user(channel, target_user, f"💥 Error procesando cookies: `{type(e).__name__}`")

async def process_links_file(channel, raw_text: str, target_user: discord.abc.User):
    try:
        cookies = available_cookies()
        if not cookies:
            await send_text_to_user(channel, target_user,
                                    "❌ No hay cookies disponibles. Sube primero un TXT de cookies.")
            return

        entries, link, addr = [], None, None
        for line in raw_text.splitlines():
            line = line.strip()
            if not line:
                continue
            m = re.search(r"https://www\.spotify\.com/family/join/invite/[A-Za-z0-9]+/?", line)
            if m:
                if link: entries.append((link, addr))
                link, addr = m.group(0), None
            elif "Address:" in line:
                try:
                    addr = line.split("Address:", 1)[1].strip()
                    if addr.lower() in ("not found", "n/a", "unknown", ""):
                        addr = None
                except Exception:
                    addr = None
        if link: entries.append((link, addr))
        if not entries:
            await send_text_to_user(channel, target_user,
                                    "❌ No se encontraron links de Spotify Family en el archivo.")
            return

        browser = await get_browser()
        if browser is None:
            browser = await restart_browser()
            if browser is None:
                await send_text_to_user(channel, target_user,
                                        "💥 No se pudo iniciar el navegador. Reintenta.")
                return

        available = list(cookies)
        joined, summary = 0, []

        for idx, (url, add) in enumerate(entries, 1):
            if not available:
                summary.append(f"⚠️ Se acabaron las cookies en #{idx}")
                break
            for c in list(available):
                try:
                    async with _sem:
                        r = await check_link(browser, c["cookies"], url, address=add)
                except Exception as e:
                    log.error(f"check_link crash #{idx} con {c['name']}: {e}")
                    r = {"status": "error", "detail": str(e)}
                st = r.get("status", "unknown")
                if st == "joined":
                    mark_joined(c["id"], url, r.get("account"),
                                r.get("country"), r.get("product"))
                    save_hit(c["id"], url, "joined", r.get("plan"),
                             r.get("account"), r.get("detail", ""))
                    await send_to_user(channel, target_user,
                                       build_embed(c["id"], c["name"], url, r))
                    available.remove(c)
                    joined += 1
                    summary.append(f"🎉 #{idx} unida por `{c['name']}`")
                    break
                elif st in ("full", "expired", "already_member", "cant_join",
                            "twelve_month", "qr_required", "country_mismatch"):
                    summary.append(f"{STATUS_EMOJI[st]} #{idx} {st}")
                    break
                elif st == "invalid_cookie":
                    mark_invalid(c["id"])
                    available.remove(c)
                    continue
                else:
                    continue

        embed = discord.Embed(
            title=f"🎵 Chequeo completo — {joined}/{len(entries)} unidas",
            description="\n".join(summary[:25]) + ("\n... truncado" if len(summary) > 25 else ""),
            color=0x1DB954 if joined else 0x6B7280)
        await send_text_to_user(channel, target_user, embed=embed)
    except Exception as e:
        log.error(f"process_links_file error: {e}\n{traceback.format_exc()}")
        await send_text_to_user(channel, target_user, f"💥 Error procesando links: `{type(e).__name__}`")

# ---------------------------------------------------------------------------
# MODAL: chequear link individual
# ---------------------------------------------------------------------------
class ModalCheckLink(discord.ui.Modal, title="🔗 Chequear un Link"):
    url_input = discord.ui.TextInput(
        label="URL de invitación",
        placeholder="https://www.spotify.com/family/join/invite/...",
        max_length=500)
    addr_input = discord.ui.TextInput(
        label="Dirección (opcional)",
        placeholder="Si el link la pide, pégala aquí",
        required=False, max_length=500)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            await interaction.response.defer(thinking=True)
        except Exception:
            return
        try:
            cookies = available_cookies()
            if not cookies:
                await interaction.followup.send("❌ No hay cookies disponibles."); return
            browser = await get_browser()
            if browser is None:
                browser = await restart_browser()
                if browser is None:
                    await interaction.followup.send("💥 Browser no arrancó."); return
            for c in cookies:
                try:
                    async with _sem:
                        r = await check_link(browser, c["cookies"], self.url_input.value.strip(),
                                             address=(self.addr_input.value or "").strip() or None)
                except Exception as e:
                    log.error(f"modal check_link: {e}")
                    continue
                st = r.get("status", "unknown")
                if st == "joined":
                    mark_joined(c["id"], self.url_input.value.strip(), r.get("account"),
                                r.get("country"), r.get("product"))
                    save_hit(c["id"], self.url_input.value.strip(), "joined", r.get("plan"),
                             r.get("account"), r.get("detail", ""))
                    await send_to_user(interaction.channel, interaction.user,
                                       build_embed(c["id"], c["name"], self.url_input.value.strip(), r))
                    await interaction.followup.send(f"🎉 Unida con `{c['name']}`. Hit enviado a tu DM.")
                    return
                if st in ("full", "expired", "already_member", "cant_join",
                          "twelve_month", "qr_required", "country_mismatch"):
                    await interaction.followup.send(
                        embed=build_embed(c["id"], c["name"], self.url_input.value.strip(), r))
                    return
                if st == "invalid_cookie":
                    mark_invalid(c["id"]); continue
            await interaction.followup.send("Ninguna cookie pudo unirse.")
        except Exception as e:
            log.error(f"ModalCheckLink error: {e}\n{traceback.format_exc()}")
            try:
                await interaction.followup.send(f"💥 Error: `{type(e).__name__}`")
            except Exception:
                pass

# ---------------------------------------------------------------------------
# VAULT EMBED
# ---------------------------------------------------------------------------
def build_vault_embed():
    items = list_cookies()
    if not items:
        return discord.Embed(
            title="📭 Vault vacío",
            description="No hay cookies guardadas. Usa **📥 Subir Cookies TXT**.",
            color=0x6B7280)
    lines = []
    for c in items:
        emoji = {"unused": "🟢", "joined": "🎉", "invalid": "❌"}.get(c["status"], "⚪")
        st_es = {"unused": "disponible", "joined": "unida", "invalid": "inválida"}.get(
            c["status"], c["status"])
        line = f"{emoji} `#{c['id']}` **{short(c['name'], 30)}** — {st_es}"
        if c.get("account_email"): line += f" · `{short(c['account_email'], 40)}`"
        if c.get("account_country"): line += f" · 🌍 `{c['account_country']}`"
        if c.get("account_product"): line += f" · 🎫 `{c['account_product']}`"
        lines.append(line)
    disponibles = sum(1 for c in items if c["status"] == "unused")
    return discord.Embed(
        title=f"🗂️ Vault de Cookies ({len(items)})",
        description="\n".join(lines[:40]) + ("\n... truncado" if len(lines) > 40 else "")
                    + f"\n\n**Disponibles para join:** {disponibles}",
        color=0x1DB954)

# ---------------------------------------------------------------------------
# PANEL
# ---------------------------------------------------------------------------
class PanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="📥 Subir Cookies TXT", style=discord.ButtonStyle.success,
                       custom_id="panel_upload_cookies")
    async def btn_upload_cookies(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            pending_upload[interaction.user.id] = ("cookies", interaction.user, False)
            await interaction.response.send_message(
                "📥 **Envía ahora el archivo `.txt` con las cookies** en este canal.\n"
                "Se agregarán al vault. Tu mensaje será borrado.",
                ephemeral=True)
        except Exception as e:
            log.error(f"btn_upload_cookies: {e}")

    @discord.ui.button(label="📥 Subir Cookies (REEMPLAZAR)", style=discord.ButtonStyle.danger,
                       custom_id="panel_upload_cookies_replace", row=1)
    async def btn_upload_cookies_replace(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            pending_upload[interaction.user.id] = ("cookies", interaction.user, True)
            await interaction.response.send_message(
                "⚠️ **Esto BORRA todas las cookies actuales del vault** y luego importa las del `.txt`.\n"
                "Envía ahora el archivo.",
                ephemeral=True)
        except Exception as e:
            log.error(f"btn_upload_cookies_replace: {e}")

    @discord.ui.button(label="📄 Subir Links TXT", style=discord.ButtonStyle.primary,
                       custom_id="panel_upload_links")
    async def btn_upload_links(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            pending_upload[interaction.user.id] = ("links", interaction.user, False)
            await interaction.response.send_message(
                "📄 **Envía ahora el archivo `.txt` con los links** (`Link:` + `Address:`).\n"
                "Los hits van a tu DM. Tu mensaje será borrado.",
                ephemeral=True)
        except Exception as e:
            log.error(f"btn_upload_links: {e}")

    @discord.ui.button(label="📋 Ver Vault", style=discord.ButtonStyle.primary,
                       custom_id="panel_vault")
    async def btn_vault(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await interaction.response.send_message(embed=build_vault_embed(), ephemeral=True)
        except Exception as e:
            log.error(f"btn_vault: {e}")
            try:
                await interaction.response.send_message("💥 Error abriendo el vault.", ephemeral=True)
            except Exception:
                pass

    @discord.ui.button(label="🔗 Chequear Link", style=discord.ButtonStyle.secondary,
                       custom_id="panel_checklink")
    async def btn_checklink(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await interaction.response.send_modal(ModalCheckLink())
        except Exception as e:
            log.error(f"btn_checklink: {e}")

    @discord.ui.button(label="🧹 Limpiar Inválidas", style=discord.ButtonStyle.danger,
                       custom_id="panel_clean")
    async def btn_clean(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            n = clean_invalid()
            await interaction.response.send_message(
                f"🧹 Se eliminaron {n} cookies inválidas.", ephemeral=True)
        except Exception as e:
            log.error(f"btn_clean: {e}")

    @discord.ui.button(label="🔄 Actualizar", style=discord.ButtonStyle.secondary,
                       custom_id="panel_refresh", row=1)
    async def btn_refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await interaction.response.send_message(embed=build_vault_embed(), ephemeral=True)
        except Exception as e:
            log.error(f"btn_refresh: {e}")

def panel_embed():
    return discord.Embed(
        title="🎵 Panel de Spotify Family",
        description=(
            "**📥 Subir Cookies TXT** — sube un .txt con cookies (una o varias)\n"
            "**📥 Subir Cookies (REEMPLAZAR)** — borra las cookies actuales y luego importa\n"
            "**📄 Subir Links TXT** — sube un .txt con links `Link:` + `Address:`; el bot los separa y chequea\n"
            "**📋 Ver Vault** — lista de cookies guardadas\n"
            "**🔗 Chequear Link** — pega una URL manualmente\n"
            "**🧹 Limpiar Inválidas** — borra cookies muertas\n"
            "**🔄 Actualizar** — refresca el vault\n\n"
            "⚠️ El bot necesita `Gestionar mensajes` para borrar los TXT que subas.\n"
            "📬 Los hits llegan a tu **DM**."
        ),
        color=0x1DB954)

@tree.command(name="panel", description="Abre el panel de botones")
async def panel_cmd(interaction: discord.Interaction):
    try:
        await interaction.response.send_message(embed=panel_embed(), view=PanelView())
    except Exception as e:
        log.error(f"panel_cmd: {e}")

# ---------------------------------------------------------------------------
# EVENTOS
# ---------------------------------------------------------------------------
@bot.event
async def on_ready():
    try:
        init_db()
    except Exception as e:
        log.error(f"init_db en on_ready: {e}")
    try:
        await tree.sync()
        log.info("Comandos slash sincronizados")
    except Exception as e:
        log.error(f"tree.sync fallo: {e}")
    try:
        bot.add_view(PanelView())
    except Exception as e:
        log.error(f"add_view fallo: {e}")
    log.info(f"✅ Bot listo como {bot.user}")

@bot.event
async def on_message(message: discord.Message):
    try:
        if message.author.bot:
            return

        # Captura de archivo tras botón
        if message.author.id in pending_upload and message.attachments:
            tipo, target, replace = pending_upload.pop(message.author.id)
            att = message.attachments[0]

            if not att.filename.lower().endswith((".txt", ".json")):
                try:
                    await message.channel.send("❌ Solo acepto `.txt` o `.json`.")
                except Exception:
                    pass
                return

            try:
                raw = (await att.read()).decode("utf-8", errors="ignore")
            except Exception as e:
                try:
                    await message.channel.send(f"❌ Error leyendo archivo: `{type(e).__name__}`")
                except Exception:
                    pass
                return

            # Borrar el mensaje del usuario
            deleted = False
            try:
                if AUTO_DELETE_DELAY > 0:
                    await asyncio.sleep(AUTO_DELETE_DELAY)
                await message.delete()
                deleted = True
            except discord.Forbidden:
                log.warning("Falta permiso Manage Messages")
            except Exception as e:
                log.warning(f"Error borrando mensaje: {e}")

            # Procesar en background
            if tipo == "cookies":
                asyncio.create_task(process_cookies_file(message.channel, raw, target, replace))
            elif tipo == "links":
                asyncio.create_task(process_links_file(message.channel, raw, target))

            if not deleted:
                try:
                    await message.channel.send(
                        "⚠️ No pude borrar tu archivo (falta `Gestionar mensajes`). "
                        "Bórralo manualmente.", delete_after=15)
                except Exception:
                    pass
            return

        await bot.process_commands(message)
    except Exception as e:
        log.error(f"on_message excepción: {e}\n{traceback.format_exc()}")

@bot.event
async def on_error(event, *args, **kwargs):
    log.error(f"on_error en {event}: {traceback.format_exc()}")

# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------
def _main():
    if not TOKEN:
        log.critical("DISCORD_TOKEN vacío — el bot no puede arrancar.")
        raise SystemExit(1)
    try:
        bot.run(TOKEN, log_handler=None)
    except Exception as e:
        log.critical(f"bot.run fallo: {e}\n{traceback.format_exc()}")
        raise

if __name__ == "__main__":
    _main()

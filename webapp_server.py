"""
Ergash-Ota Mini App — web server (bot bilan bitta jarayonda ishlaydi).

Marshrutlar:
  GET  /                                   -> webapp.html (Mini App sahifasi)
  GET  /static/{name}                      -> muqova, logo, splash foni (faqat ruxsat etilganlar)
  GET  /api/content                        -> xonalar, narxlar, diagnostika ro'yxatlari
  GET  /api/photo/korpus/{kid}/{n}         -> korpus rasmi (Telegram'dan proksi)
  GET  /api/photo/xona/{kid}/{xi}/{n}      -> xona rasmi (Telegram'dan proksi)
  POST /api/booking                        -> kalkulyatordan qabulga yozilish (initData tekshiriladi)

Xavfsizlik: rasmlar faqat korpus/xona indeksi orqali beriladi (ixtiyoriy file_id emas),
shuning uchun bemor PDF'lari kabi boshqa fayllarni bu yerdan olib bo'lmaydi.
Yozilish so'rovi Telegram initData HMAC imzosi bilan tekshiriladi.
"""
import hashlib
import hmac
import json
import logging
import os
import time
from collections import OrderedDict
from urllib.parse import parse_qsl

from aiohttp import web

logger = logging.getLogger(__name__)

WEBAPP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp.html")
INIT_DATA_MAX_AGE = 24 * 3600  # initData 24 soatdan eski bo'lsa qabul qilinmaydi
PHOTO_CACHE_MAX = 150           # xotirada saqlanadigan rasmlar soni

_deps = {}
_photo_cache: "OrderedDict[str, bytes]" = OrderedDict()
_runner = None


# ── initData tekshiruvi (https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app) ──

def validate_init_data(init_data: str, bot_token: str):
    """To'g'ri bo'lsa Telegram foydalanuvchi dict'ini qaytaradi, aks holda None."""
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        return None
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc_hash = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc_hash, received_hash):
        return None
    try:
        if time.time() - int(pairs.get("auth_date", "0")) > INIT_DATA_MAX_AGE:
            return None
        user = json.loads(pairs.get("user", "{}"))
    except (ValueError, TypeError):
        return None
    return user if user.get("id") else None


# ── Yordamchilar ──

def _price_num(s) -> int:
    return int(str(s).replace(" ", "").replace("\u00a0", "") or 0)


def _fmt(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def _json(data, status=200):
    return web.json_response(data, status=status, dumps=lambda o: json.dumps(o, ensure_ascii=False))


# ── Handlerlar ──

async def index(request):
    resp = web.FileResponse(WEBAPP_FILE)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


async def api_content(request):
    d = _deps["load_data"]()
    korpuslar = []
    for k in d.get("korpuslar", []):
        xonalar = []
        for xi, x in enumerate(k.get("xonalar", [])):
            xonalar.append({
                "idx": xi,
                "nom": x.get("nom", ""),
                "kishi": x.get("kishi", ""),
                "uz_adult": x.get("uz_adult", ""), "uz_child": x.get("uz_child", ""),
                "foreign_adult": x.get("foreign_adult", ""), "foreign_child": x.get("foreign_child", ""),
                "description": {lg: x.get(f"description_{lg}", "") for lg in ("uz", "ru", "kz")},
                "photos": len(x.get("photos", [])),
                # Narx yashirilgan: Mini App narx o'rniga "administrator orqali" yozuvini ko'rsatadi
                "narx_admin": bool(x.get("narx_admin")) or not str(x.get("uz_adult", "")).strip(),
                # Chet el fuqarolari uchun: yashirish va boshqa nom (masalan "Urta miyona" -> "Standart")
                "foreign_hidden": bool(x.get("foreign_hidden")),
                "nom_foreign": x.get("nom_foreign", ""),
            })
        korpuslar.append({
            "id": k.get("id"), "emoji": k.get("emoji", ""),
            "name": {"uz": k.get("name_uz", ""), "ru": k.get("name_ru", ""), "kz": k.get("name_uz", "")},
            "photos": len(k.get("photos", [])),
            "xonalar": xonalar,
        })
    keys = ("rooms_uz", "rooms_foreign", "xona_included", "mrt_15", "mrt_3t_groups",
            "mskt_256", "mskt_128", "other_diagnostics", "lab")
    payload = {k: d.get(k) for k in keys}
    payload["korpuslar"] = korpuslar
    payload["contacts"] = {k: v for k, v in d.get("contacts", {}).items() if k.startswith(("phone", "address", "work_hours"))}
    return _json(payload)


async def _send_photo_bytes(file_id: str):
    if file_id in _photo_cache:
        _photo_cache.move_to_end(file_id)
        return _photo_cache[file_id]
    bot = _deps["application"].bot
    tg_file = await bot.get_file(file_id)
    data = bytes(await tg_file.download_as_bytearray())
    _photo_cache[file_id] = data
    while len(_photo_cache) > PHOTO_CACHE_MAX:
        _photo_cache.popitem(last=False)
    return data


async def _photo_response(photos, n):
    if n < 0 or n >= len(photos):
        raise web.HTTPNotFound()
    try:
        data = await _send_photo_bytes(photos[n])
    except Exception as e:
        logger.warning(f"Mini App rasm xatosi: {e}")
        raise web.HTTPNotFound()
    return web.Response(body=data, content_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})


def _find_korpus(d, kid):
    return next((k for k in d.get("korpuslar", []) if k.get("id") == kid), None)


async def api_photo_korpus(request):
    k = _find_korpus(_deps["load_data"](), request.match_info["kid"])
    if not k:
        raise web.HTTPNotFound()
    return await _photo_response(k.get("photos", []), int(request.match_info["n"]))


async def api_photo_xona(request):
    k = _find_korpus(_deps["load_data"](), request.match_info["kid"])
    xi = int(request.match_info["xi"])
    if not k or xi >= len(k.get("xonalar", [])):
        raise web.HTTPNotFound()
    return await _photo_response(k["xonalar"][xi].get("photos", []), int(request.match_info["n"]))


async def api_booking(request):
    try:
        body = await request.json()
    except Exception:
        return _json({"ok": False, "error": "bad_json"}, 400)

    user = validate_init_data(body.get("initData", ""), _deps["token"])
    if not user:
        return _json({"ok": False, "error": "auth"}, 403)

    name = str(body.get("name", "")).strip()[:100]
    phone = str(body.get("phone", "")).strip()[:30]
    sana = str(body.get("date", "")).strip()[:20]          # YYYY-MM-DD (sana tanlagichdan)
    lang = body.get("lang") if body.get("lang") in ("uz", "ru", "kz") else "uz"
    cit = "foreign" if body.get("cit") == "foreign" else "uz"
    age = "child" if body.get("age") == "child" else "adult"
    digits = "".join(c for c in phone if c.isdigit())
    try:
        idx = int(body.get("room_idx"))
        days = int(body.get("days"))
        people = int(body.get("people", 1))
    except (TypeError, ValueError):
        return _json({"ok": False, "error": "bad_numbers"}, 400)
    if not name or len(digits) < 9 or not (1 <= days <= 90) or not (1 <= people <= 10):
        return _json({"ok": False, "error": "validation"}, 400)

    d = _deps["load_data"]()
    rooms = d["rooms_uz"] if cit == "uz" else d["rooms_foreign"]
    if not (0 <= idx < len(rooms)):
        return _json({"ok": False, "error": "room"}, 400)
    room = rooms[idx]
    # Narx serverda qayta hisoblanadi — brauzerdan kelgan summaga ishonilmaydi
    price = _price_num(room["adult"] if age == "adult" else room["child"])
    total = price * days * people

    try:
        y, m, dd = sana.split("-")
        sana_show = f"{int(dd):02d}.{int(m):02d}.{y}"
    except ValueError:
        sana_show = sana or "—"

    username = f"@{user['username']}" if user.get("username") else "—"
    cit_txt = "O'zbekiston fuqarosi" if cit == "uz" else "Chet el fuqarosi"
    age_txt = "Kattalar" if age == "adult" else "Bolalar (10 yoshgacha)"
    room_txt = f"{room['name']} ({room['people']} kishi)"
    lid = (
        f"🏥 *STATSIONAR LID (Mini App kalkulyatori)*\n\n"
        f"👤 Ism: {name}\n"
        f"📞 Telefon: {phone}\n"
        f"📅 Kelish sanasi: {sana_show}\n"
        f"👥 Odam soni: {people}\n\n"
        f"🇺🇿 Fuqarolik: {cit_txt}\n"
        f"👤 Yosh toifasi: {age_txt}\n"
        f"🏨 Tanlangan xona: {room_txt}\n"
        f"💰 1 kunlik narx: {_fmt(price)} so'm\n"
        f"📅 Davolanish muddati: {days} kun\n"
        f"✅ Umumiy summa: {_fmt(total)} so'm\n\n"
        f"💬 Telegram: {username}\n"
        f"🆔 uid:{user['id']}\n"
        f"🌐 Til: {lang.upper()}\n\n"
        f"🟢 QO'NG'IROQ QILING!"
    )
    app = _deps["application"]
    await _deps["send_lid"](app, _deps["statsionar_channel"], lid)
    _deps["save_statsionar_lid"](name=name, phone=phone, sana_text=sana, kasallik="", xona=room_txt)

    confirm = {
        "uz": f"🎉 Ariza qabul qilindi!\n\n👤 {name}\n📅 {sana_show}\n🏨 {room_txt}\n📅 {days} kun × {people} kishi\n✅ Jami: {_fmt(total)} so'm\n\nOperator tez orada siz bilan bog'lanadi.",
        "ru": f"🎉 Заявка принята!\n\n👤 {name}\n📅 {sana_show}\n🏨 {room_txt}\n📅 {days} дн. × {people} чел.\n✅ Итого: {_fmt(total)} сум\n\nОператор скоро свяжется с вами.",
        "kz": f"🎉 Өтінім қабылданды!\n\n👤 {name}\n📅 {sana_show}\n🏨 {room_txt}\n📅 {days} күн × {people} адам\n✅ Жиыны: {_fmt(total)} сум\n\nОператор жақында хабарласады.",
    }[lang]
    try:
        await app.bot.send_message(chat_id=user["id"], text=confirm)
    except Exception as e:
        logger.warning(f"Mini App tasdiq xabari yuborilmadi: {e}")
    return _json({"ok": True, "total": total})


# ── Ishga tushirish ──

STATIC_DIR = os.path.dirname(os.path.abspath(__file__))
# Har bir rasm uchun mumkin bo'lgan fayl nomlari (GitHub'ga boshqacha nom bilan yuklansa ham topiladi).
# Faqat shu ro'yxatdagilar beriladi — bot.py, data va boshqa fayllar emas.
STATIC_FILES = {
    "cover.jpg": ["cover.jpg", "cover.jpg.png", "cover.png", "cover.jpeg", "cover.jpg.jpg", "cover.webp"],
    "emblem.webp": ["emblem.webp", "emblem.webp.jpg", "emblem.png", "emblem.jpg", "emblem.webp.png", "logo.png", "logo.jpg"],
    "splash.gif": ["splash.gif", "splash.gif.gif", "splash_bg.gif"],
}
_resolved = {}


def _sniff_type(path):
    with open(path, "rb") as f:
        head = f.read(12)
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if head.startswith(b"GIF8"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


def _resolve_static(name):
    if name in _resolved and os.path.exists(_resolved[name][0]):
        return _resolved[name]
    for cand in STATIC_FILES.get(name, []):
        path = os.path.join(STATIC_DIR, cand)
        if os.path.isfile(path):
            _resolved[name] = (path, _sniff_type(path))
            return _resolved[name]
    return None


async def static_file(request):
    found = _resolve_static(request.match_info["name"])
    if not found:
        raise web.HTTPNotFound()
    path, ctype = found
    resp = web.FileResponse(path)
    resp.content_type = ctype
    resp.headers["Cache-Control"] = "public, max-age=604800"
    return resp


def build_app():
    app = web.Application(client_max_size=64 * 1024)
    app.router.add_get("/", index)
    app.router.add_get("/static/{name}", static_file)
    app.router.add_get("/api/content", api_content)
    app.router.add_get(r"/api/photo/korpus/{kid}/{n:\d+}", api_photo_korpus)
    app.router.add_get(r"/api/photo/xona/{kid}/{xi:\d+}/{n:\d+}", api_photo_xona)
    app.router.add_post("/api/booking", api_booking)
    return app


async def start_webapp(application, *, token, load_data, send_lid, save_statsionar_lid, statsionar_channel):
    """Bot ichidan (post_init) chaqiriladi. Railway PORT o'zgaruvchisidagi portda tinglaydi."""
    global _runner
    _deps.update(application=application, token=token, load_data=load_data, send_lid=send_lid,
                 save_statsionar_lid=save_statsionar_lid, statsionar_channel=statsionar_channel)
    port = int(os.getenv("PORT", "8080"))
    _runner = web.AppRunner(build_app())
    await _runner.setup()
    await web.TCPSite(_runner, "0.0.0.0", port).start()
    logger.info(f"Mini App web server ishga tushdi: port {port}")


async def stop_webapp():
    if _runner:
        await _runner.cleanup()

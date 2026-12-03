from apscheduler.schedulers.asyncio import AsyncIOScheduler
import re
import asyncio
import httpx
from aiogram.types import InputMediaPhoto
from parser.bezrealitky import BezrealitkyScraper
from parser.jihomoravskereality import JihomoravskerealityScraper
from parser.sreality import SrealitkyScraper
from parser.bravis import BravisScraper
from parser.realitymix import RealitymixScraper
from parser.ceskereality import CeskerealityScraper
from parser.telegram_channel import TelegramChannelScraper
from parser.remax import RemaxScraper
from parser.ulovdomov import UlovDomovScraper
from parser.bazos import BazosScraper
from parser.proradost import ProradostScraper
from matcher import save_and_match
from bot import bot
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from reports import count_sent, count_blocked, notify_admin, add_daily_report
from db import get_pool
from datetime import datetime


async def mark_inactive(user_id: int):
    """Юзер заблокировал бота — помечаем неактивным, чтобы больше не слать и не долбиться впустую."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute("UPDATE users SET active = false WHERE id = $1", user_id)
    except Exception as e:
        print(f"[mark_inactive] {user_id}: {e}")
        
async def safe_send_listing(user_id: int, text: str, images: list[str]) -> bool:
    """Шлёт объявление (альбом или текст) с обработкой флуд-контроля.
    True — дошло, False — юзер заблокировал бота / недоступен."""
    use_images = bool(images)
    for _ in range(4):
        try:
            if use_images:
                media = [InputMediaPhoto(media=img, caption=text if i == 0 else None)
                         for i, img in enumerate(images)]
                await bot.send_media_group(user_id, media)
            else:
                await bot.send_message(user_id, text)
            count_sent()
            return True
        except TelegramRetryAfter as e:                 # флуд: ждём ровно сколько велят
            print(f"[safe_send] флуд {user_id}, ждём {e.retry_after}s")
            await asyncio.sleep(e.retry_after + 0.5)
        except TelegramForbiddenError:                  # юзер заблокировал бота
            count_blocked()
            await mark_inactive(user_id)
            print(f"[Blocked] {user_id} заблокировал бота")
            return False
        except Exception as e:                          # альбом с битым фото → пробуем текстом
            if use_images:
                print(f"[Notify] альбом не ушёл {user_id}, пробую текстом: {e}")
                use_images = False
                continue
            print(f"[Notify] и текст не ушёл {user_id}: {e}")
            await notify_admin("send_failed",
                               f"Не удалось отправить объявление юзеру {user_id}: {e}")
            return False
    await notify_admin("send_failed", f"Флуд не отпустил {user_id} за 4 попытки")
    return False
   
from parser.rentumo import RentumoScraper
from parser.marimaxi import MarimaxiScraper
from parser.espolubydleni import EspolubydleniScraper
from parser.dumrealit import DumrealiScraper
from parser.studentreality import StudentrealityScraper
from parser.realingo import RealingScraper
from parser.realcity import RealcityScraper

scheduler = AsyncIOScheduler()

# счётчик нулевых проходов по источникам — для алерта о сдохшем парсере
_zero_since = {}            # источник -> момент начала серии нулей
_dead_alerted = set()       # по каким парсерам уже крикнули «сдох» — чтобы не долбить каждые 30 мин
ALERT_AFTER_MIN = 15        # столько минут подряд по нулям = тревога

# Правила извлечения фото по сайтам (regex по HTML страницы).
# Чтобы добавить новый сайт с открытыми фото — допиши запись: домен → (регулярка пути, префикс).
PHOTO_RULES = [
    ("realingo.cz", r'/static/images/offer/[^\s"\'?]+\.webp', "https://www.realingo.cz"),
    ("realcity.cz", r'//media\.realcity\.cz/files/resized/[^\s"\'?]+\.jpe?g', "https:"),
    ("bezrealitky.cz", r'https://api\.bezrealitky\.cz/media/cache/record_main/[^\s"\'?]+\.jpe?g', ""),
    ("moravskereality.cz", r'https://img\.ceskereality\.cz/foto/[^\s"\'?]+\.jpe?g', ""),
    ("dumrealit.cz", r'/data/items/(?:(?!thumb/)[^\s"\'?])+\.jpe?g', "https://www.dumrealit.cz"),
    ("bravis.cz", r'/advimg/list2x/[^\s"\'?]+\.jpe?g', "https://www.bravis.cz"),
    ("studentreality.cz", r'/cdn/upload/[A-Za-z0-9_/.-]+\.jpe?g', "https://www.studentreality.cz"),
    ("realitymix.cz", r'https?://st\.realitymix\.cz/i/[^\s"\'?]+_detail\.jpe?g', ""),
    ("ceskereality.cz", r'https?://img-cache\.ceskereality\.cz/[^\s"\'?]+\.(?:jpe?g|webp)', ""),
]

# sreality отдаёт фото не в HTML, а через API, и ссылки требуют параметров ?fl=...
SREALITY_IMG_SUFFIX = "?fl=res,800,800,1|shr,,20|webp,60"


async def fetch_rentumo_photos(url: str, limit: int = 3) -> list[str]:
    """Фото rentumo — imgproxy. Дедуп по закодированному оригиналу (у одного снимка много размеров)."""
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(url, headers={"User-Agent": "Mozilla/5.0"})
        await asyncio.sleep(0.3)
        found = re.findall(r'https://img\.rentumo\.com/[A-Za-z0-9_/:.-]+', r.text)
        seen, out = set(), []
        for f in found:
            m = re.search(r'/s:\d+:\d+(?:/rt:[^/]+)?/(.+)$', f)
            orig = m.group(1) if m else f  # закодированный оригинал = ключ дедупа
            if orig not in seen:
                seen.add(orig)
                out.append(f)
            if len(out) >= limit:
                break
        return out
    except Exception as e:
        print(f"[fetch_photos rentumo] {url}: {e}")
        return []


async def fetch_marimaxi_photos(url: str, limit: int = 3) -> list[str]:
    """Фото marimaxi — PocketBase. Собираем URL из коллекции, record-id и имён файлов."""
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(url, headers={"User-Agent": "Mozilla/5.0"})
        await asyncio.sleep(0.3)
        t = r.text
        i = t.find("photos:[")
        if i < 0:
            return []
        # record-id = последний id:"..." перед блоком photos
        ids = re.findall(r'id:"([a-z0-9]{15})"', t[:i])
        rec_id = ids[-1] if ids else None
        if not rec_id:
            return []
        names = re.findall(r'"([^"]+\.(?:jpe?g|png|webp))"', t[i:i + 2000])
        coll = "pbc_3981801833"
        return [
            f"https://marimaxi.pockethost.io/api/files/{coll}/{rec_id}/{n}?thumb=1280x720"
            for n in names[:limit]
        ]
    except Exception as e:
        print(f"[fetch_photos marimaxi] {url}: {e}")
        return []

async def fetch_sreality_photos(url: str, limit: int = 3) -> list[str]:
    """Фото sreality — через официальный API по ID объявления."""
    m = re.search(r'(\d{6,})', url)  # ID sreality — длинное число (9-10 цифр)
    if not m:
        return []
    eid = m.group(1)
    try:
        api = f"https://www.sreality.cz/api/v1/estates/{eid}"
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(api, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        await asyncio.sleep(0.3)
        imgs = r.json().get("result", {}).get("advert_images", [])
        out = []
        for im in imgs[:limit]:
            u = im.get("url", "")
            if u:
                out.append(f"https:{u}{SREALITY_IMG_SUFFIX}")
        return out
    except Exception as e:
        print(f"[fetch_photos sreality] {url}: {e}")
        return []


async def fetch_remax_photos(url: str, limit: int = 3) -> list[str]:
    """Фото remax: только галерея объекта — папка /zs/{id}/, где id из URL.
    Отсекаем фото маклера (/uzivatele/) и 'похожие' (другой id). _th350 → полноразмер."""
    m_id = re.search(r'/reality/detail/(\d+)/', url)
    if not m_id:
        return []
    lid = m_id.group(1)
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(url, headers={"User-Agent": "Mozilla/5.0"})
        await asyncio.sleep(0.3)
        pat = rf'https://mlsf\.remax-czech\.cz/data/+zs/{lid}/[^\s"\'?]+?\.jpe?g'
        found = re.findall(pat, r.text)
        seen, out = set(), []
        for p in found:
            full = re.sub(r'_th\d+(\.jpe?g)$', r'\1', p)  # _th350 → полноразмер
            if full not in seen:
                seen.add(full)
                out.append(full)
            if len(out) >= limit:
                break
        return out
    except Exception as e:
        print(f"[fetch_photos remax] {url}: {e}")
        return []

async def fetch_bazos_photos(url: str, limit: int = 3) -> list[str]:
    """Фото bazos: на детальной странице миниатюры img/{N}t/..., полноразмер — тот же путь без 't'."""
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as c:
            r = await c.get(url, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "cs-CZ,cs;q=0.9"})
        await asyncio.sleep(0.3)
        raw = re.findall(r'https://www\.bazos\.cz/img/\d+t?/\d+/\d+\.jpg(?:\?t=\d+)?', r.text)
        seen, out = set(), []
        for u in raw:
            full = re.sub(r'(/img/)(\d+)t/', r'\1\2/', u)
            if full not in seen:
                seen.add(full)
                out.append(full)
            if len(out) >= limit:
                break
        return out
    except Exception as e:
        print(f"[fetch_photos bazos] {url}: {e}")
        return []

async def fetch_photos(url: str, limit: int = 3) -> list[str]:
    """Первые N уникальных фото объявления. sreality — через API, остальные — regex по HTML."""
    if not url:
        return []

    if "rentumo.cz" in url:
        return await fetch_rentumo_photos(url, limit)

    if "marimaxi.cz" in url:
        return await fetch_marimaxi_photos(url, limit)
    
    if "remax-czech.cz" in url:
        return await fetch_remax_photos(url, limit)
    
    if "bazos.cz" in url:
        return await fetch_bazos_photos(url, limit)

    if "sreality.cz" in url:
        return await fetch_sreality_photos(url, limit)

    rule = next((r for r in PHOTO_RULES if r[0] in url), None)
    if rule is None:
        return []  # для этого сайта фото пока не поддерживаем — уйдёт текстом
    _, pattern, prefix = rule

    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(url, headers={"User-Agent": "Mozilla/5.0"})
        await asyncio.sleep(0.3)  # пауза после запроса страницы

        found = re.findall(pattern, r.text)
        seen, out = set(), []
        for p in found:
            full = f"{prefix}{p}"
            if full not in seen:
                seen.add(full)
                out.append(full)
            if len(out) >= limit:
                break
        return out
    except Exception as e:
        print(f"[fetch_photos] {url}: {e}")
        return []


async def parse_and_notify(scrapers=None):
    if scrapers is None:
        return

    for scraper in scrapers:
        try:
            listings = await scraper.fetch_listings()
        except Exception as e:
            print(f"[{scraper.source_name}] ПАРСЕР УПАЛ: {e}")
            await notify_admin(f"parser_{scraper.source_name}",
                               f"Парсер {scraper.source_name} упал: {e}")
            continue
        print(f"[{scraper.source_name}] Найдено: {len(listings)}")

        if not listings:
            now = datetime.now()
            started = _zero_since.setdefault(scraper.source_name, now)
            if (now - started).total_seconds() >= ALERT_AFTER_MIN * 60 \
                    and scraper.source_name not in _dead_alerted:
                _dead_alerted.add(scraper.source_name)      # крикнули один раз за эпизод
                await notify_admin(
                    f"parser_dead_{scraper.source_name}",
                    f"🧟 Парсер {scraper.source_name} отдаёт 0 объявлений уже "
                    f"больше {ALERT_AFTER_MIN} мин подряд — похоже, сломался."
                )
            continue
        # парсер ожил — чистим счётчики и сообщаем, если до этого хоронили
        if scraper.source_name in _dead_alerted:
            _dead_alerted.discard(scraper.source_name)
            await notify_admin(
                f"parser_back_{scraper.source_name}",
                f"✅ Парсер {scraper.source_name} снова отдаёт объявления."
            )
        _zero_since.pop(scraper.source_name, None)
        try:
            matches = await save_and_match(listings)
        except Exception as e:
            print(f"[{scraper.source_name}] МАТЧИНГ УПАЛ: {e}")
            await notify_admin("matcher_failed",
                               f"Матчинг упал ({scraper.source_name}): {e}")
            continue
        print(f"[{scraper.source_name}] Новых для рассылки: {len(matches)}")
        # 1) готовим каждое объявление один раз (текст + фото), раскладываем по юзерам
        prepared = []            # [(text, images), ...]
        user_queue = {}          # user_id -> [индексы в prepared]
        for listing, user_ids in matches:
            try:
                text = (
                    f"🏠 {(listing.get('property_type') or '').replace(chr(160), ' ')}\n"
                    f"📍 {listing.get('title') or ''}\n"
                    f"💰 {listing.get('price') or 0:,} Kč\n"
                    f"🔗 {listing.get('url') or ''}"
                )
                images = listing.get("image_urls") or []
                if not images and listing.get("url"):
                    images = await fetch_photos(listing["url"], limit=3)
                images = images[:3]
                if not images:
                    print(f"[NoPhoto] {listing.get('source','?')}: {listing.get('url','?')}")
                idx = len(prepared)
                prepared.append((text, images))
                for uid in user_ids:
                    user_queue.setdefault(uid, []).append(idx)
            except Exception as e:
                print(f"[Notify] объявление пропущено ({listing.get('url', '?')}): {e}")
                continue

        # 2) шлём по юзерам, с паузами: ≤1 сообщение/сек в один чат, лёгкий зазор между юзерами
        for uid, idxs in user_queue.items():
            for idx in idxs:
                text, images = prepared[idx]
                ok = await safe_send_listing(uid, text, images)
                if not ok:
                    break                      # заблокировал/недоступен — дальше ему не шлём
                await asyncio.sleep(1.1)       # per-chat throttle
            await asyncio.sleep(0.3)           # зазор между юзерами
            
def start_scheduler():
    scheduler.add_job(parse_and_notify, "interval", minutes=5, args=[[BezrealitkyScraper(), SrealitkyScraper(), RentumoScraper(), MarimaxiScraper(), EspolubydleniScraper(), RealingScraper(),RealitymixScraper(),RemaxScraper(),UlovDomovScraper(),BazosScraper()]])
    scheduler.add_job(parse_and_notify, "interval", minutes=5, args=[[BravisScraper(), DumrealiScraper(), StudentrealityScraper(),ProradostScraper()]])
    scheduler.add_job(parse_and_notify, "interval", seconds=30, args=[[
        TelegramChannelScraper("sosedi_brno"),
        TelegramChannelScraper("arendakomnatPraha"),
        TelegramChannelScraper("superhome_czechia"),
        TelegramChannelScraper("Brno_Nemovitost_Iryna"),
    ]])
    add_daily_report(scheduler)  # вечерний отчёт админу в 18:00
    scheduler.start()
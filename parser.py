import asyncio
import ipaddress
import json
import random
import re
import socket
from urllib.parse import parse_qs, quote, urlsplit

from playwright.async_api import Error, async_playwright

import config as c

STOP = [
    "яндекс еда",
    "яндекс доставка",
    "деливери",
    "delivery club",
    "вкусно и точка",
    "додо",
    "сбер",
    "ozon",
    "wildberries",
    "вкусвилл",
    "пятерочка",
    "бургер кинг",
    "самокат",
    "яндекс лавка",
    "профи ру",
    "авито",
    "2гис",
    "zoon",
    *c.EXCLUDE,
]
SOCIAL = (
    "vk.com",
    "vk.ru",
    "vk.cc",
    "t.me",
    "telegram.me",
    "ok.ru",
    "instagram.com",
    "wa.me",
    "whatsapp.com",
    "youtube.com",
    "facebook.com",
    "max.ru",
    "dzen.ru",
)
TG = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
ORG = re.compile(r"/maps/(?:\d+/[^/]+/)?org/(?:[^/?]+/)?(\d+)(?:/|$|\?)")
CARD = ".business-card-view, .business-card-title-view, .orgpage-header-view, h1"


def norm(s):
    return re.sub(r"[\W_]+", "", s.casefold().replace("ё", "е"))


def exclude(d):
    if (d.get("branches_count") or 0) > 3:
        return "Больше трёх филиалов"
    if any(norm(w) and norm(w) in norm(d["name"]) for w in STOP):
        return "Стоп-слово"
    if (
        d.get("rating") is not None
        and d["rating"] < 4
        and d.get("reviews_count") is not None
        and d["reviews_count"] < c.FEW
    ):
        return "Низкий рейтинг и мало отзывов"


def links(items):
    social, sites, username = [], [], None
    for url, marked in items:
        try:
            u = urlsplit(url)
            if u.hostname and re.search(r"(^|\.)yandex\.(ru|com)$", u.hostname):
                url = parse_qs(u.query).get("url", [url])[0]
                u = urlsplit(url)
            host = (u.hostname or "").removeprefix("www.")
        except ValueError:
            continue
        if u.scheme not in ("https", "http") or not host or u.username:
            continue
        if any(host == h or host.endswith("." + h) for h in SOCIAL):
            social.append(url)
            name = u.path.strip("/")
            if (
                host in ("t.me", "telegram.me")
                and TG.fullmatch(name)
                and name.lower()
                not in {
                    "share",
                    "joinchat",
                    "proxy",
                    "addstickers",
                    "login",
                    "socks",
                    "iv",
                    "boost",
                }
            ):
                username = username or name.lower()
        elif marked and not re.search(r"(^|\.)(yandex|ya|yastatic)\.", host):
            sites.append(url)
    return dict(
        socials="\n".join(dict.fromkeys(social)),
        website_url=next(iter(sites), None),
        tg_username=username,
    )


async def pause():
    await asyncio.sleep(random.uniform(3, 6))


async def guard(route):
    # Проверяем также перенаправления, которые Playwright передаёт обработчику.
    try:
        u = urlsplit(route.request.url)
        if u.scheme in {"http", "https"} and u.hostname and u.port in {None, 80, 443}:
            addresses = await asyncio.wait_for(
                asyncio.get_running_loop().getaddrinfo(
                    u.hostname, u.port or 443, type=socket.SOCK_STREAM
                ),
                5,
            )
            if addresses and all(
                ipaddress.ip_address(a[4][0]).is_global for a in addresses
            ):
                return await route.continue_()
    except (OSError, ValueError, UnicodeError, TimeoutError):
        pass
    await route.abort()


async def audit(browser, url):
    if not url:
        return {"state": "В карточке не распознана ссылка на отдельный сайт"}
    ctx = await browser.new_context(
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        service_workers="block",
        accept_downloads=False,
    )
    try:
        await ctx.route("**/*", guard)
        page = await ctx.new_page()
        await pause()
        r = await page.goto(url, wait_until="domcontentloaded", timeout=25000)
        await page.wait_for_timeout(1200)
        info = await page.evaluate("""() => ({
          title: document.title.slice(0,200),
          viewport: document.querySelector('meta[name=viewport]')?.content || '',
          has_form: !!document.querySelector('form, input[type=tel], input[type=email]'),
          has_prices: /₽|руб|прайс|стоимость|цены/i.test(document.body?.innerText || ''),
          width: document.documentElement.scrollWidth,
          overflow: document.documentElement.scrollWidth > 398,
          text: (document.body?.innerText || '').slice(0,3000)
        })""")
        return {"status": r.status if r else None, **info}
    except Error as exc:
        if any(
            code in str(exc)
            for code in ("ERR_NAME_NOT_RESOLVED", "ERR_CONNECTION_REFUSED")
        ):
            return {"unreachable": True}
        return {"state": "Проверка не удалась. Состояние неизвестно"}
    finally:
        await ctx.close()


async def visit(page, url):
    await pause()
    r = await page.goto(url, wait_until="domcontentloaded", timeout=40000)
    await page.wait_for_timeout(1800)
    if (
        "captcha" in page.url
        or (r and r.status in (403, 429))
        or await page.locator("form[action*='captcha'], .CheckboxCaptcha").count()
        or "я не робот" in (await page.title()).lower()
    ):
        raise RuntimeError(
            "Карты запросили проверку или ограничили доступ. Поиск остановлен."
        )
    if r and r.status >= 400:
        raise Error("HTTP error")


async def first(page, selector):
    loc = page.locator(selector).first
    return (await loc.inner_text(timeout=2500)).strip() if await loc.count() else ""


async def extract(page, source, niche, city):
    await page.locator(CARD).first.wait_for(timeout=10000)
    name = await first(
        page, "h1, .business-card-title-view__title, .orgpage-header-view__title"
    )
    if not name:
        raise Error("Missing title")
    body = await page.locator("body").inner_text()
    category = await first(
        page,
        ".business-card-title-view__category, .business-categories-view__category, .orgpage-header-view__category",
    )
    raw = await first(
        page,
        ".business-rating-badge-view__rating-text, .business-rating-badge-view__rating",
    )
    rating = re.search(
        r"[0-5][.,]\d", raw.replace("\n", "") or body.partition("Рейтинг")[2][:12]
    )
    branches = re.search(r"(\d+)\s*филиал", body, re.I)
    count = re.search(r"(\d+(?:[ \xa0\u202f]\d{3})*)\s*отзыв", body, re.I)
    if not count:
        count = re.search(r"Отзывы[ \t\n]+(\d+(?:[ \xa0\u202f]\d{3})*)", body)
    data = dict(
        source=source,
        name=name[:200],
        category=category or niche,
        city=city,
        rating=float(rating[0].replace(",", ".")) if rating else None,
        reviews_count=int(re.sub(r"\D", "", count[1])) if count else None,
        branches_count=int(branches[1]) if branches else None,
    )
    if exclude(data):
        return data
    show = page.get_by_text(re.compile("^Показать (телефон|номер)$", re.I)).first
    if await show.is_visible():
        try:
            await show.click(timeout=2000)
            await page.wait_for_timeout(600)
        except Error:
            pass
    items = await page.locator(
        "a[href]"
    ).evaluate_all("""els => els.map(a => [a.href,
      !!a.closest('.business-urls-view, .business-card-view__website, .orgpage-urls-view, [class*="business-url"], [itemprop="url"]')
      || /сайт|website/i.test(a.innerText+' '+a.title+' '+a.getAttribute('aria-label'))])""")
    data.update(links(items))
    phones = [s[4:] for s, _ in items if s.startswith("tel:")]
    phones += await page.locator(
        ".orgpage-phones-view__phone-number, .business-phones-view__phone-number"
    ).all_inner_texts()
    data["phone"] = ", ".join(dict.fromkeys(phones))
    return data


async def reviews(page, source):
    await visit(page, source + "reviews/")
    sort = page.locator(
        ".rating-ranking-view, .business-reviews-card-view__ranking, .business-reviews-card-view__sort"
    ).first
    ordered = False
    if await sort.is_visible():
        try:
            await sort.click(timeout=2000)
            await page.get_by_text(
                re.compile("^(По новизне|Сначала новые)$")
            ).last.click(timeout=2500)
            await page.wait_for_timeout(1200)
            ordered = True
        except Error:
            pass
    loc = page.locator(
        ".business-review-view__body-text, .business-review-view__body .spoiler-view__text"
    )
    texts = []
    for _ in range(4):
        texts = list(
            dict.fromkeys(
                t.strip()[:700] for t in await loc.all_inner_texts() if t.strip()
            )
        )
        if len(texts) >= 15 or not texts:
            break
        await loc.last.scroll_into_view_if_needed(timeout=3000)
        await pause()
    return ("\n".join(texts[:15]), ordered)


async def parse(niche, city, stats):
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=c.HEADLESS, executable_path=c.CHROME
        )
        try:
            ctx = await browser.new_context(locale="ru-RU", accept_downloads=False)
            page = await ctx.new_page()
            await visit(
                page, "https://yandex.ru/maps/?text=" + quote(niche + " " + city)
            )
            found = {}
            cards = page.locator('a[href*="/org/"]')
            for _ in range(10):
                before = len(found)
                for url in await cards.evaluate_all("els => els.map(a=>a.href)"):
                    m = ORG.search(url)
                    if m:
                        found[m[1]] = "https://yandex.ru/maps/org/" + m[1] + "/"
                if len(found) >= c.LIMIT or before == len(found):
                    break
                await cards.last.scroll_into_view_if_needed(timeout=5000)
                await pause()
            if not found:
                raise RuntimeError(
                    "Нет ссылок на организации. Проверьте запрос и разметку Карт."
                )
            for source in list(found.values())[: c.LIMIT]:
                try:
                    await visit(page, source)
                    d = await extract(page, source, niche, city)
                    if not exclude(d):
                        try:
                            d["reviews_text"], ordered = await reviews(page, source)
                        except Error:
                            d["reviews_text"], ordered = "", False
                        info = await audit(browser, d["website_url"])
                        info["sorted_reviews"] = ordered
                        d["audit"] = json.dumps(info, ensure_ascii=False)
                    yield d
                except Error:
                    stats["errors"] += 1
        finally:
            await browser.close()

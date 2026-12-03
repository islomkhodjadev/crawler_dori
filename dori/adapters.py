"""Browser adapters. No invented APIs, challenge bypass or synthetic fallback prices."""
import asyncio
import json
import os
import re
from collections import Counter
from datetime import datetime, timezone
from html import escape
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright
from .challenge import settle, retry_after_seconds
from .browser_config import launch_options
from .logs import clip, get
from .matching import (exact_match, identity_label, related_names, reviewable_match, same_listing_page,
                       same_product_label)
from .page_state import classify_text, has_visible_price

log = get('adapters')


class SourceError(RuntimeError):
    code = 'source_error'


class ExtractionError(SourceError):
    code = 'extraction_error'


class AccessBlocked(SourceError):
    code = 'access_blocked'


class CrawlPermissionError(AccessBlocked):
    code = 'crawl_permission'


class RateLimited(SourceError):
    code = 'rate_limited'


class AutomaticVerificationTimeout(SourceError):
    code = 'verification_timeout'


class NoResults(SourceError):
    code = 'no_results'


class VerificationRequired(SourceError):
    """A browser session requires a person before automation can continue."""
    code = 'human_verification'


def now():
    return datetime.now(timezone.utc).isoformat()


def log_html_evidence(site, page_kind, markup, offers):
    """Log an HTML projection of extracted product and price evidence only."""
    excerpts = []
    for offer in offers[:8]:
        name = escape(clip(offer.get('name', ''), 180))
        price = escape(clip(offer.get('price', ''), 30))
        excerpts.append(f'<article><h3>{name}</h3><p>{price} UZS</p></article>')
    public_prices = []
    if markup and page_kind == 'search':
        soup = BeautifulSoup(markup, 'html.parser')
        for node in soup.find_all(['span', 'p', 'strong']):
            if node.find(True):
                continue
            value = node.get_text(' ', strip=True)
            if re.fullmatch(r'(?:от\s*)?\d[\d\s.,]*\s*(?:с[ўу]м|UZS)', value, re.I):
                public_prices.append(f'<{node.name}>{escape(value[:50])}</{node.name}>')
                if len(public_prices) == 8:
                    break
    log.info('collection stage=html_evidence site=%s page=%s html_chars=%d captured=%d offers=%d price_tags=%r extracted=%r',
             site, page_kind, len(markup), len(excerpts), len(offers), ''.join(public_prices), ''.join(excerpts))


async def _fetch_oson_page(agent_bus, query):
    """Fetch one Oson search page via agent and return (offers, html, final_url) or None on failure."""
    from .oson_cards import parse_oson_cards
    agent_url = 'https://osonapteka.uz/search?' + urlencode({'q': query})
    result = await agent_bus.fetch(agent_url, 'oson')
    if not result or not result.get('html'):
        return None
    html = result['html']
    final_url = result.get('url', agent_url)
    offers = parse_oson_jsonld(html, final_url)
    structured = len(offers)
    cards = parse_oson_cards(html, final_url)
    # Keep visible pharmacy links even when JSON-LD supplies instruction-page URLs.
    offers.extend(cards)
    facts = add_oson_product_facts(offers, html)
    log.info('collection stage=search_parse site=oson query=%r html_chars=%d structured=%d cards=%d with_facts=%d',
             query, len(html), structured, len(cards), facts)
    log_html_evidence('oson', 'search', html, cards)
    return offers, html, final_url


def parse_oson_pharmacies(data, product_name, product_url):
    """Extract per-pharmacy offers from Oson product page SSR JSON (Pinia state or script tag)."""
    from .local_area import pharmacy_coordinates

    offers = []
    try:
        import json as _json
        # data may be a JSON string (from Pinia) or raw HTML
        if isinstance(data, str) and data.strip().startswith('{'):
            state = _json.loads(data)
            pos_list = state.get('posList') or []
            for ph in pos_list:
                name = ph.get('name', '')
                addr = ph.get('address', '')
                region = ph.get('regionName', '') or ph.get('parentRegionName', '')
                price = ph.get('totalAmount') or ph.get('minPrice')
                if name and price and price > 0:
                    lat, lng = pharmacy_coordinates(ph) or (None, None)
                    offer = dict(
                        site='oson', site_id=ph.get('slug', ''), name=product_name,
                        manufacturer='', price=float(price), currency='UZS',
                        url=product_url, observed_at=now(),
                        price_kind='per_pharmacy',
                        location=region, pharmacy_name=name, pharmacy_address=addr, latitude=lat, longitude=lng,
                    )
                    distance = ph.get('distance')
                    if state.get('ordering') == 'distance' and isinstance(distance, (int, float)) and distance > 0:
                        offer['site_distance_km'] = round(distance / 1000, 3)  # the site reports metres
                    offers.append(offer)
        elif isinstance(data, str) and '<html' in data.lower():
            # SSR HTML — parse the script[type="application/json"] array
            soup = BeautifulSoup(data, 'html.parser')
            script = soup.find('script', {'type': 'application/json'})
            if script:
                arr = _json.loads(script.string)
                # Find the posList index by scanning for pharmacy-shaped dicts
                for item in arr:
                    if isinstance(item, dict) and 'slug' in item and 'name' in item and 'totalAmount' in item:
                        name = arr[item['name']] if isinstance(item['name'], int) else item.get('name', '')
                        addr_raw = arr[item['address']] if isinstance(item.get('address'), int) else item.get('address', '')
                        region_raw = arr[item.get('regionName', 0)] if isinstance(item.get('regionName'), int) else item.get('regionName', '')
                        price_raw = arr[item['totalAmount']] if isinstance(item.get('totalAmount'), int) else item.get('totalAmount')
                        if name and isinstance(name, str) and price_raw and isinstance(price_raw, (int, float)) and price_raw > 0:
                            location = {}
                            for key in ('lat', 'lng', 'lon', 'latitude', 'longitude'):
                                ref = item.get(key)
                                location[key] = arr[ref] if isinstance(ref, int) and 0 <= ref < len(arr) else ref
                            lat, lng = pharmacy_coordinates(location) or (None, None)
                            offers.append(dict(
                                site='oson', site_id='', name=product_name,
                                manufacturer='', price=float(price_raw), currency='UZS',
                                url=product_url, observed_at=now(),
                                price_kind='per_pharmacy',
                                location=region_raw if isinstance(region_raw, str) else '',
                                pharmacy_name=name, latitude=lat, longitude=lng,
                                pharmacy_address=addr_raw if isinstance(addr_raw, str) else '',
                            ))
    except Exception as exc:
        log.warning('parse_oson_pharmacies failed: %s', exc)
    return offers


def keep_sample(kind, text):
    """Keep the latest pharmacy page of each kind on disk; its structure is what parsers are fixed against."""
    try:
        from pathlib import Path
        folder = Path(os.getenv('DORI_DB', 'data/dori.sqlite3')).parent / 'debug'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f'{kind}.txt').write_text(text[:3_000_000], encoding='utf-8')
    except OSError:
        pass


SITE_CHECKS = {'human_verification': 'Сайт просит подтвердить, что вы человек — откройте сайт в браузере агента и пройдите проверку',
               'access_blocked': 'Сайт закрыл доступ для браузера агента',
               'rate_limited': 'Сайт ограничил частоту запросов — повторите позже'}


def site_check(html, offers):
    """A page with no listings that shows a verification or block notice is not an empty search."""
    if offers:
        return None
    state = classify_text(BeautifulSoup(html, 'html.parser').get_text(' ', strip=True))
    if state not in SITE_CHECKS:
        return None
    log.warning('collection stage=site_check state=%s', state)
    return {'status': 'error', 'error': SITE_CHECKS[state], 'page_state': state, 'observed_at': now()}


def nearest_spec(agent_bus, nearby):
    """What the agent needs to ask a site for the pharmacies around its branch, or None.

    Both sites sort by distance from a location they remember for the browser (Oson in its `coords`
    cookie, Arzon in localStorage). The agent sits in the branch, so it states the branch's own position.
    """
    center, radius_km = nearby or (None, None)
    if not center or not radius_km or not getattr(agent_bus, 'supports_nearest', lambda: False)():
        return None
    return {'nearest': True, 'lat': round(float(center[0]), 6), 'lng': round(float(center[1]), 6),
            'radius_m': int(min(50000, max(1000, radius_km * 1000)))}


def nuxt_objects(html, wanted):
    """Plain objects from the Nuxt payload a rendered Oson page carries, for cells that `wanted` accepts."""
    script = BeautifulSoup(html, 'html.parser').find('script', {'type': 'application/json'})
    try:
        cells = json.loads(script.string)
    except (AttributeError, TypeError, ValueError):
        return []

    def revive(index, depth=0):
        # Payload cells refer to each other by index; a list starting with a string is a typed wrapper.
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(cells) or depth > 8:
            return None
        value = cells[index]
        if isinstance(value, dict):
            return {key: revive(ref, depth + 1) for key, ref in value.items()}
        if isinstance(value, list):
            if value and isinstance(value[0], str):
                return revive(value[1], depth + 1) if len(value) > 1 else None
            return [revive(ref, depth + 1) for ref in value]
        return value
    return [revive(index) for index, cell in enumerate(cells) if isinstance(cell, dict) and wanted(cell)]


def oson_offers_state(html):
    """The pharmacy list a rendered Oson price page carries, as plain JSON text."""
    states = nuxt_objects(html, lambda cell: 'posList' in cell and 'ordering' in cell)
    return json.dumps(states[0], ensure_ascii=False) if states else None


def oson_search_products(html):
    """What Oson's search page knows about each listed product beyond its card text, keyed by slug.

    The page data names the brand owner and the manufacturer separately and gives the ATC substance,
    which the card only hints at in a bracketed note.
    """
    found = {}
    for item in nuxt_objects(html, lambda cell: 'productFullName' in cell and 'manufacturerName' in cell):
        if item.get('slug'):
            found[item['slug']] = item
    return found


OSON_LABEL_SECTIONS = ('Состав и форма выпуска', 'Лекарственная форма', 'Состав')


def oson_product_details(html, slug):
    """What Oson's product page ("Подробнее") states about the pack, the form and the composition.

    A title may leave these open ("Тироснаб таб. №50"); the instruction spells them out
    ("25 - блистеры (2) - пачки картонные", "Левотироксин натрий 50 мкг").
    """
    from html import unescape
    shown = oson_search_products(html)
    if slug not in shown:
        return None                                        # another product, or not a product page
    sections = nuxt_objects(html, lambda cell: set(cell) == {'description', 'orderNumber', 'title'})
    parts = []
    for section in sorted(sections, key=lambda item: item.get('orderNumber') or 0):
        if section.get('title') in OSON_LABEL_SECTIONS:
            text = re.sub(r'\s+', ' ', unescape(re.sub(r'<[^>]+>', ' ', section.get('description') or ''))).strip()
            if text:
                parts.append(f"{section['title']}: {clip(text, 300)}")
    return '; '.join(parts) or None


def add_oson_product_facts(offers, html):
    facts = oson_search_products(html)
    matched = 0
    for offer in offers:
        slug = urlparse(offer.get('url') or '').path.rstrip('/').rsplit('/', 1)[-1]
        item = facts.get(slug)
        if not item:
            continue
        matched += 1
        maker, brand = item.get('manufacturerName') or '', item.get('brandName') or ''
        # Either name identifies the product's maker: Oson shows the brand owner first, the plant second.
        offer['manufacturer'] = offer.get('manufacturer') or ', '.join(dict.fromkeys(n for n in (brand, maker) if n))
        offer.update(site_id=offer.get('site_id') or slug, brand=brand, maker=maker,
                     country=item.get('manufacturerCountryName') or '',
                     substance=' '.join(filter(None, (item.get('anatomicalTherapeuticChemicalCode'),
                                                      item.get('anatomicalTherapeuticChemicalName')))),
                     unit=item.get('pieceUnitName') or '', pharmacy_count=item.get('pharmacyCount'),
                     site_min_price=item.get('minPrice'), site_max_price=item.get('maxPrice'))
    return matched


def oson_page_lists_product(data, product_url):
    """Oson heads every price page "Цены в аптеках"; the product is named by the slug on each pharmacy row."""
    try:
        rows = json.loads(data).get('posList') or []
    except (TypeError, ValueError):
        return False
    slug = urlparse(product_url).path.rstrip('/').rsplit('/', 1)[-1]
    return bool(rows and slug) and all(
        any(item.get('slug') == slug for item in row.get('productList') or []) for row in rows)


ARZON_LIMIT_TEXT = 'Лимит поисков исчерпан'
ARZON_LIMIT_NOTE = 'Arzon: дневной лимит подбора аптек для этого браузера исчерпан, цены по аптекам появятся завтра'
_arzon_limit_day = {}


def arzon_limit_shown(html):
    """The limit dialog is on screen. Every Arzon page carries the same words in its hidden translations."""
    return ARZON_LIMIT_TEXT in BeautifulSoup(html, 'html.parser').get_text(' ', strip=True)


def arzon_limit_reached(agent_bus, mark=False):
    """Arzon allows each browser a number of pharmacy lookups per day; after that every lookup is empty."""
    key = getattr(agent_bus, 'agent_key', lambda: 'any')()
    today = datetime.now(timezone.utc).date()
    if mark:
        _arzon_limit_day[key] = today
    return _arzon_limit_day.get(key) == today


def has_review_candidate(product, offers):
    return any(reviewable_match(product, {**offer, 'review_only': True})['status'] == 'review' for offer in offers)


def search_candidates_for_review(product, offers, url):
    candidates = []
    seen = set()
    for offer in offers:
        candidate = {**offer, 'review_only': True}
        price = candidate.get('price')
        if not isinstance(price, (int, float)) or not 0 < price < float('inf'):
            continue
        key = (candidate['name'], candidate.get('manufacturer'), price, candidate.get('url'))
        if key in seen:
            continue
        # Listings the wording rules pass, plus same-kind items for the AI judge to label.
        candidate['rule_review'] = reviewable_match(product, candidate)['status'] == 'review'
        if candidate['rule_review'] or related_names(product, candidate):
            candidates.append(candidate)
            seen.add(key)
    candidates = sorted(candidates, key=lambda c: not c['rule_review'])[:30]
    if candidates:
        return candidates, {'status': 'ok', 'url': url, 'extraction_method': 'search_candidates',
                            'warning': 'Похожие товары ожидают ручной проверки'}
    return [], {'status': 'no_results', 'url': url, 'warning': 'Похожие товары не найдены'}


OPEN_LABELS = ('exact',)


def listing_leaves_open(product, candidate):
    """The listing's title omits a dose, form or pack count that our product states."""
    from .matching import match
    return any(reason.endswith(' missing in result') for reason in match(product, candidate)['reasons'])


async def ai_listing_prices(product, shortlist, details, judge, open_listing, host, paths, describe=None):
    """Let the AI judge the shortlist, then open the listings it names as this item for per-pharmacy prices.

    A search card carries one advertised minimum and no pharmacy, so it cannot enter a nearby comparison.
    """
    if not judge or not shortlist:
        return shortlist, details
    try:
        shortlist = await judge(product, shortlist)
    except Exception as exc:
        log.warning('collection stage=ai_judge skipped: %s', type(exc).__name__)
        shortlist = [c for c in shortlist if c.get('rule_review', True)]
    details = {**details, 'ai_judged': True}
    from .ai import judge_failure_note
    if (note := judge_failure_note()) and any(not c.get('ai') for c in shortlist):
        details['warning'] = note
    # "Unsure" because the listing's own title is incomplete can be settled from its product page.
    labels = [(c.get('ai') or {}).get('label') for c in shortlist]
    if describe and 'exact' not in labels:
        asked = 0
        for candidate in shortlist:
            if asked >= int(os.getenv('AI_DESCRIBE_LISTINGS', '2') or 0):
                break
            if (candidate.get('ai') or {}).get('label') != 'unsure' or not listing_leaves_open(product, candidate):
                continue
            asked += 1
            candidate['details'] = await describe(candidate)
            log.info('collection stage=listing_details source=%s product_id=%s found=%s name=%r',
                     host, product.get('id'), bool(candidate['details']), clip(candidate['name'], 90))
            if not candidate['details']:
                candidate.pop('details')
        if any(c.get('details') for c in shortlist):
            try:
                shortlist = await judge(product, shortlist)
            except Exception as exc:
                log.warning('collection stage=ai_judge skipped: %s', type(exc).__name__)
    if not shortlist:
        return [], {**details, 'status': 'no_results', 'warning': 'Похожие товары не найдены'}

    def product_page(candidate):
        url = urlparse(candidate.get('url') or '')
        return url.scheme == 'https' and url.hostname == host and url.path.startswith(paths)
    picks = sorted((c for c in shortlist if (c.get('ai') or {}).get('label') in OPEN_LABELS and product_page(c)),
                   key=lambda c: (OPEN_LABELS.index(c['ai']['label']), -c['ai']['confidence']))
    limit = int(os.getenv('AI_OPEN_LISTINGS', '2') or 0) if open_listing else 0
    opened, offers, tried = {}, [], set()
    for listing in picks:
        # Every attempt is a page load on the site, successful or not.
        if len(tried) >= limit:
            break
        if listing['url'] in tried:
            continue
        tried.add(listing['url'])
        result = await open_listing(listing)
        log.info('collection stage=ai_open_listing source=%s product_id=%s label=%s pharmacy_offers=%d name=%r',
                 host, product.get('id'), listing['ai']['label'], len(result[0]) if result else 0, clip(listing['name'], 90))
        if result:
            for offer in result[0]:
                offer['ai'] = listing['ai']
            offers.extend(result[0])
            opened[listing['url']] = result[1]
    if not opened:
        return shortlist, details
    page = next(iter(opened.values()))
    rest = [c for c in shortlist if c['url'] not in opened]
    return offers + rest, {**page, 'ai_judged': True, 'pages': len(opened),
                           'extraction_method': page['extraction_method'] + '+ai_judge'}


async def agent_search_oson(agent_bus, product, use_ai=None, judge=None, nearby=None):
    """Fetch Oson search results through the connected Chrome extension agent.
    If the primary search returns no parseable offers, try AI-generated name variants."""
    from .matching import search_term
    primary_query = search_term(product, site='oson')
    log.info('agent shortcut site=oson product_id=%s query=%r', product.get('id'), primary_query)

    fetched = await _fetch_oson_page(agent_bus, primary_query)
    if fetched is None:
        log.warning('agent shortcut failed or timed out for oson product_id=%s', product.get('id'))
        return [], {'status': 'error', 'error': 'agent fetch timed out or returned no HTML', 'observed_at': now()}
    if blocked := site_check(fetched[1], fetched[0]):
        return [], {**blocked, 'url': fetched[2]}

    product_pages = ('/product/', '/products/', '/product-', '/ru/product/', '/uz/product/', '/medicine/')

    async def pharmacy_prices(fetched_page):
        offers, _, _ = fetched_page
        listing = exact_product_listing(product, offers, 'osonapteka.uz', ('/pos-product/',))
        if not listing:
            listing = exact_product_listing(product, offers, 'osonapteka.uz', product_pages)
        return await listing_prices(listing) if listing else None

    nearest = nearest_spec(agent_bus, nearby)
    region_ids = [int(x) for x in os.getenv('OSON_REGION_IDS', '25').split(',') if x.strip().isdigit()]

    async def nearest_prices(listing):
        """Read the price page sorted by distance from the branch, page by page, within its radius."""
        base, _, query = listing['url'].partition('?')
        kept = [(key, value) for key, value in parse_qsl(query) if key not in ('ordering', 'maxDistance', 'page')]
        prices, pages = [], 0
        for page in range(1, int(os.getenv('OSON_NEAREST_PAGES', '3')) + 1):
            url = base + '?' + urlencode([*kept, ('ordering', 'distance'), ('maxDistance', nearest['radius_m']),
                                          *([('page', page)] if page > 1 else [])])
            received = await agent_bus.fetch_oson_pharmacies(url, region_ids, nearest=nearest) or {}
            state = oson_offers_state(received.get('html') or '')
            landed = same_product_page(url, received.get('url'))
            sorted_by_distance = bool(state) and json.loads(state).get('ordering') == 'distance'
            found = parse_oson_pharmacies(state, listing['name'], listing['url']) if state else []
            names_product = bool(state) and (not found or oson_page_lists_product(state, base))
            log.info('collection stage=nearest site=oson product_id=%s page=%d response=%s url_matches=%s '
                     'sorted_by_distance=%s names_product=%s offers=%d',
                     product.get('id'), page, bool(received), landed, sorted_by_distance, names_product, len(found))
            if received.get('html'):
                keep_sample('oson_pharmacy' if found else 'oson_pharmacy_empty', received['html'])
            # Without the distance sort the page is the cheapest pharmacies of the whole country.
            if not (landed and sorted_by_distance and names_product):
                break
            prices.extend(o for o in found if 'site_distance_km' in o)
            pages = page
            if len(found) < 5 or page >= (json.loads(state).get('totalPages') or 1):
                break
        for offer in prices:
            apply_listing_identity(offer, listing)
        if prices:
            return prices, {'status': 'ok', 'url': listing['url'], 'pages': pages,
                            'extraction_method': 'agent_oson_nearest_pharmacies',
                            'scope': f'Oson pharmacies within {nearest["radius_m"]} m of the branch'}
        return None

    async def listing_prices(listing):
        if nearest:
            return await nearest_prices(listing)
        product_url = listing['url']
        result = await agent_bus.fetch_oson_pharmacies(product_url, region_ids)
        received = result or {}
        landed = same_product_page(product_url, received.get('url'))
        page_title = received.get('product_name') or ''
        maker = listing.get('manufacturer')
        title_matches = same_product_label(identity_label(listing['name'], maker), identity_label(page_title, maker))
        if not title_matches and listing.get('ai'):
            # An AI-chosen card keeps its maker note inside the name; the page heading may not repeat it.
            title_matches = same_listing_page(listing['name'], page_title)
        log.info('collection stage=product_page site=oson product_id=%s response=%s url_matches=%s title_present=%s title_matches=%s',
                 product.get('id'), bool(result), landed, bool(page_title), title_matches)
        if not (landed and title_matches):
            if result:
                log.info('collection stage=product_page_mismatch site=oson listing=%r page_title=%r landed=%r',
                         clip(listing['name'], 140), clip(page_title, 140), clip(received.get('url') or '', 140))
            return None
        payload = received.get('data') or received.get('html') or ''
        prices = parse_oson_pharmacies(payload, listing['name'], product_url)
        log.info('collection stage=pharmacy_parse site=oson product_id=%s format=%s payload_chars=%d offers=%d',
                 product.get('id'), 'pinia' if received.get('data') else 'html', len(payload), len(prices))
        log_html_evidence('oson', 'pharmacy', received.get('html') or '', prices)
        if prices:
            for offer in prices:
                apply_listing_identity(offer, listing)
            return prices, {'status': 'ok', 'url': product_url, 'pages': 1,
                            'extraction_method': 'agent_oson_pharmacy_page',
                            'scope': f'Oson per-pharmacy prices (region {region_ids})'}
        return None

    review_candidates = list(fetched[0])
    verified = await pharmacy_prices(fetched)
    if verified:
        return verified

    seen = {primary_query.casefold()}

    async def retry(query):
        if query.casefold() in seen:
            return None
        seen.add(query.casefold())
        alternative = await _fetch_oson_page(agent_bus, query)
        if not alternative:
            return None
        review_candidates.extend(alternative[0])
        return await pharmacy_prices(alternative)

    from .matching import search_queries
    for query in search_queries(product, site='oson')[1:]:
        if has_review_candidate(product, review_candidates):
            break
        log.info('collection stage=search_fallback site=oson product_id=%s query=%r', product.get('id'), query)
        if verified := await retry(query):
            return verified

    # Extra AI-worded searches cost page loads; they are for products nothing was found for.
    if (use_ai or os.getenv('OPENAI_API_KEY')) and not search_candidates_for_review(product, review_candidates, '')[0]:
        from .ai import search_term_variants
        variants = await search_term_variants(product, site='oson')
        log.info('collection stage=ai_search_variants site=oson product_id=%s count=%d', product.get('id'), len(variants))
        for variant in variants:
            if verified := await retry(variant):
                return verified

    _, html, final_url = fetched
    state = classify_text(BeautifulSoup(html, 'html.parser').get_text(' ', strip=True))
    log.info('Oson exact listing not verified product_id=%s page_state=%s', product.get('id'), state)
    shortlist, details = search_candidates_for_review(product, review_candidates, final_url)
    # Oson's price page lists the five cheapest pharmacies in the country and names no product in its
    # heading, so opening it yields nothing a branch can compare with until its "nearby" mode is driven.
    opener = listing_prices if nearest or os.getenv('OSON_OPEN_LISTINGS') == '1' else None

    async def describe(listing):
        """Open the listing's "Подробнее" page and read its instruction."""
        slug = urlparse(listing['url']).path.rstrip('/').rsplit('/', 1)[-1]
        if not slug:
            return None
        page = await agent_bus.fetch(f'https://osonapteka.uz/{slug}?tab=instructions', 'oson')
        return oson_product_details((page or {}).get('html') or '', slug)

    return await ai_listing_prices(product, shortlist, details, judge, opener,
                                   'osonapteka.uz', ('/pos-product/', *product_pages), describe=describe)


def exact_product_listing(product, offers, host, paths):
    rejected = Counter()
    selected = None
    for offer in offers:
        url = urlparse(offer.get('url') or '')
        if url.scheme != 'https' or url.hostname != host or not url.path.startswith(paths):
            rejected['invalid product page URL'] += 1
            continue
        identity = {**offer, 'extraction': None} if offer.get('extraction') == 'visible_card_requires_review' else offer
        decision = exact_match(product, identity)
        if decision['status'] == 'accepted':
            selected = selected or offer
        else:
            rejected.update(decision['reasons'])
    log.info('collection stage=listing_match source=%s product_id=%s candidates=%d selected=%s rejections=%s',
             host, product.get('id'), len(offers), bool(selected), dict(rejected))
    return selected


def same_product_page(expected, actual):
    if not actual:
        return False
    wanted, landed = urlparse(expected), urlparse(actual)
    return (wanted.scheme, wanted.netloc, wanted.path.rstrip('/')) == (
        landed.scheme, landed.netloc, landed.path.rstrip('/'))


def apply_listing_identity(offer, listing):
    offer.update(manufacturer=listing.get('manufacturer', ''), site_id=listing.get('site_id', ''),
                 barcode=listing.get('barcode', ''), identity_verified=True)


DISTANCE_LINE = re.compile(r'^(\d[\d ]*(?:[.,]\d+)?)\s*(м|км)$')


def parse_arzon_pharmacies(html, product_name, product_url):
    """Parse the /checkout/pharmacies SSR page and return one offer per pharmacy.

    A unit price is recorded only when its preceding cart label matches the selected product.
    """
    from .local_area import map_link_coordinates, pharmacy_coordinates

    soup = BeautifulSoup(html, 'html.parser')
    address_points = {}
    for address in soup.find_all(['p', 'div'], attrs={'data-latitude': True, 'data-longitude': True}):
        label = address.get_text(' ', strip=True)
        if label.startswith('Адрес:') and (point := pharmacy_coordinates({
            'latitude': address['data-latitude'], 'longitude': address['data-longitude'],
        })):
            address_points[label.removeprefix('Адрес:').strip()] = point
    for address in soup.find_all(['p', 'address']):
        label = address.get_text(' ', strip=True)
        if not label.startswith('Адрес:'):
            continue
        for link in address.find_all('a', href=True):
            if point := map_link_coordinates(link['href']):
                text = link.get_text(' ', strip=True)
                key = label.removeprefix('Адрес:').strip()
                if text and key != text:
                    key = key.removesuffix(text).strip()
                address_points[key] = point
    text = soup.get_text('\n', strip=True)
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    offers = []
    i = 0
    while i < len(lines):
        if lines[i].startswith('Адрес:'):
            addr = lines[i][len('Адрес:'):].strip()
            # BeautifulSoup splits <span>Адрес: </span>address into two lines
            if not addr and i + 1 < len(lines) and not lines[i + 1].startswith('Ориентир:'):
                addr = lines[i + 1].strip()
            # Pharmacy name: scan backwards for first non-metadata line
            pharmacy_name = ''
            for j in range(i - 1, max(i - 10, -1), -1):
                l = lines[j]
                if re.match(r'^\d{2}:\d{2}|^\d+\s*(?:мин|ч|д)\.?$|^Бронир|^Лучш|^Выбор|^Ближ|^Дешевле|^Открыто|^24\/7|^С бронир|^Ориентир|^Реклама', l):
                    continue
                if DISTANCE_LINE.match(l):
                    continue
                pharmacy_name = l
                break
            # In "Ближе" mode the card states how far the pharmacy is from the browser's location.
            site_distance = None
            edge = ('Забронировать', 'Выбрать', 'Полная информация')
            before = []
            for j in range(i - 1, max(i - 10, -1), -1):
                if lines[j] in edge or lines[j].startswith('Адрес:'):
                    break
                before.append(lines[j])
            after = []
            for j in range(i + 1, min(i + 8, len(lines))):
                if lines[j] in edge or lines[j].startswith('Адрес:'):
                    break
                after.append(lines[j])
            for line in before + after:
                if found := DISTANCE_LINE.match(line):
                    value = float(found[1].replace(',', '.').replace(' ', ''))
                    site_distance = round(value / 1000 if found[2] == 'м' else value, 3)
                    break
            # A pharmacy price must follow the exact cart item label.
            product_price = None
            for j in range(i + 1, min(i + 40, len(lines) - 1)):
                line = lines[j]
                if line.startswith('Адрес:') or line in ('Забронировать', 'Выбрать', 'Полная информация'):
                    break
                price_line = lines[j + 1]
                if same_product_label(product_name, line) and re.match(r'^\s*1\s*шт\.?\s*×', price_line):
                    product_price = price_value(price_line)
                    if product_price:
                        break
            if pharmacy_name and product_price:
                lat, lng = address_points.get(addr, (None, None))
                offers.append(dict(
                    site='arzon', site_id='', name=product_name,
                    manufacturer='', price=product_price, currency='UZS',
                    url=product_url, observed_at=now(),
                    price_kind='per_pharmacy',
                    location=addr, pharmacy_name=pharmacy_name, pharmacy_address=addr, latitude=lat, longitude=lng,
                    **({'site_distance_km': site_distance} if site_distance is not None else {}),
                ))
        i += 1
    return offers


async def agent_search_arzon(agent_bus, product, region_id=2114, judge=None, nearby=None):
    """Fetch per-pharmacy ArzonApteka prices via Chrome extension.
    Adds the product to cart, loads the pharmacy chooser page, parses pharmacy list, clears cart."""
    from .matching import search_queries

    # The product page URL comes from the search page; later queries run only while nothing usable was found.
    search_offers, best, search_url = [], None, ''
    for attempt, query in enumerate(search_queries(product, site='arzon')):
        url = 'https://arzonapteka.uz/ru/search?' + urlencode({'q': query})
        log.info('agent arzon_pharmacies: fetching search page product_id=%s query=%r', product.get('id'), query)
        search_result = await agent_bus.fetch(url, 'arzon')
        if not search_result or not search_result.get('html'):
            if attempt:
                break
            log.warning('agent arzon_pharmacies: search fetch failed product_id=%s', product.get('id'))
            return [], {'status': 'error', 'error': 'arzon search fetch failed'}
        search_url = search_url or url
        search_html = search_result['html']
        found = parse_arzon(search_html, search_result.get('url', url))
        log.info('collection stage=search_parse site=arzon product_id=%s query=%r html_chars=%d cards=%d',
                 product.get('id'), query, len(search_html), len(found))
        log_html_evidence('arzon', 'search', search_html, found)
        if not attempt and (blocked := site_check(search_html, found)):
            return [], {**blocked, 'url': url}
        search_offers.extend(found)
        best = exact_product_listing(product, found, 'arzonapteka.uz', ('/ru/products/', '/uz/products/', '/products/'))
        # With a judge, same-kind listings are enough to stop: the AI picks among them.
        if best or has_review_candidate(product, search_offers) or (
                judge and search_candidates_for_review(product, search_offers, '')[0]):
            break
    if not search_offers:
        return [], {'status': 'no_results', 'url': search_url, 'pages': 1}
    product_pages = ('/ru/products/', '/uz/products/', '/products/')
    fetch_failed, limit_blocked = [], []
    nearest = nearest_spec(agent_bus, nearby)

    async def listing_prices(listing):
        """The extension adds the listing to the cart and reads the pharmacy chooser page."""
        product_url, product_name = listing['url'], listing['name']
        if arzon_limit_reached(agent_bus):
            limit_blocked.append(product_url)
            return None
        if nearest:
            result = await agent_bus.fetch_arzon_pharmacies(product_url, region_id, nearest=nearest)
        else:
            result = await agent_bus.fetch_arzon_pharmacies(product_url, region_id)
        if not result or not result.get('html'):
            log.warning('agent arzon_pharmacies: pharmacy fetch failed product_id=%s', product.get('id'))
            fetch_failed.append(product_url)
            return None
        html = result['html']
        if arzon_limit_shown(html):
            log.warning('collection stage=site_limit site=arzon agent=%s', getattr(agent_bus, 'agent_key', lambda: 'any')())
            arzon_limit_reached(agent_bus, mark=True)
            limit_blocked.append(product_url)
            return None
        offers = parse_arzon_pharmacies(html, product_name, product_url)
        keep_sample('arzon_pharmacy' if offers else 'arzon_pharmacy_empty', html)
        if nearest:
            log.info('collection stage=nearest site=arzon product_id=%s sorted_by_distance=%s with_distance=%d of %d',
                     product.get('id'), result.get('nearest'),
                     sum('site_distance_km' in o for o in offers), len(offers))
        log.info('collection stage=pharmacy_parse site=arzon product_id=%s html_chars=%d offers=%d',
                 product.get('id'), len(html), len(offers))
        log_html_evidence('arzon', 'pharmacy', html, offers)
        if not offers:
            return None
        for offer in offers:
            apply_listing_identity(offer, listing)
        log.info('agent arzon_pharmacies: parsed %d pharmacy offers product_id=%s', len(offers), product.get('id'))
        return offers, {'status': 'ok', 'url': result.get('url', product_url), 'pages': 1,
                        'extraction_method': 'agent_pharmacy_page',
                        'scope': f'ArzonApteka per-pharmacy prices (region {region_id})'}

    if best:
        if verified := await listing_prices(best):
            return verified
        if fetch_failed:
            return [], {'status': 'error', 'error': 'arzon pharmacy page fetch failed'}
    shortlist, details = search_candidates_for_review(product, search_offers, search_url)
    offers, details = await ai_listing_prices(product, shortlist, details, judge, listing_prices,
                                              'arzonapteka.uz', product_pages)
    if limit_blocked:
        details = {**details, 'warning': ARZON_LIMIT_NOTE, 'site_limit': True}
    return offers, details


def price_value(text):
    text = text.replace('\xa0', ' ').replace('\u202f', ' ')
    m = re.search(r'(\d[\d ]*(?:[.,]\d{1,2})?)\s*(?:с[ўу]м|so[ʻ’\']?m|uzs)', text, re.I)
    if not m:
        return None
    value = float(m[1].replace(' ', '').replace(',', '.'))
    return value if value > 0 else None


def parse_arzon(html, page_url):
    soup = BeautifulSoup(html, 'html.parser')
    offers = []
    for card in soup.select('article[data-product-card]'):
        link = card.select_one('a[href*="/products/"]')
        if not link or not link.get('aria-label'):
            continue
        name = link['aria-label'].strip()
        paragraphs = card.find_all('p')
        price = next((price_value(p.get_text(' ', strip=True)) for p in paragraphs
                      if price_value(p.get_text(' ', strip=True)) is not None), None)
        if price is None:
            continue
        title = next((p for p in paragraphs if p.get_text(' ', strip=True) == name), None)
        manufacturer = ''
        if title:
            sibling = title.find_next_sibling('span')
            if sibling:
                manufacturer = sibling.get_text(' ', strip=True)
                manufacturer = re.sub(r'[^\w\s.,&()/-]', '', manufacturer).strip()
        url = urljoin(page_url, link['href'])
        if urlparse(url).hostname != 'arzonapteka.uz':
            continue
        site_id = url.rstrip('/').rsplit('-', 1)[-1]

        # Try to extract pharmacy branch name and address from the card.
        # ArzonApteka shows them in spans/divs with address-like selectors.
        pharmacy_name = ''
        pharmacy_address = ''
        for sel in ('span[class*="pharmacy"]', 'div[class*="pharmacy"]', 'span[class*="branch"]',
                    'span[class*="address"]', 'div[class*="address"]', 'span[class*="location"]'):
            el = card.select_one(sel)
            if el:
                text = el.get_text(' ', strip=True)
                if text and len(text) > 3:
                    if 'address' in sel or 'location' in sel:
                        pharmacy_address = text
                    else:
                        pharmacy_name = text
                    break
        # Fallback: look for any small text that looks like a street address (contains "ул.", "str.", district names)
        if not pharmacy_address:
            addr_pattern = re.compile(r'(?:ул\.|улица|str\.|кўча|district|район|тум|шоссе|пр-т|пр\.)', re.I)
            for el in card.find_all(['span', 'div', 'small']):
                text = el.get_text(' ', strip=True)
                if addr_pattern.search(text) and len(text) < 200:
                    pharmacy_address = text
                    break

        location_parts = [p for p in [pharmacy_name, pharmacy_address] if p]
        location = ', '.join(location_parts) if location_parts else 'Узбекистан'

        offers.append(dict(site='arzon', site_id=site_id, name=name, manufacturer=manufacturer,
                           price=price, currency='UZS', url=url, observed_at=now(),
                           price_kind='advertised_minimum', location=location,
                           pharmacy_name=pharmacy_name, pharmacy_address=pharmacy_address))
    return list({(o['url'], o['price']): o for o in offers}.values())


def parse_oson_jsonld(html, page_url):
    """Standards-based parser; live DOM remains unverified while Oson blocks access."""
    soup = BeautifulSoup(html, 'html.parser')
    found = []
    def visit(node):
        if isinstance(node, list):
            for child in node:
                visit(child)
        elif isinstance(node, dict):
            types = node.get('@type', [])
            types = [types] if isinstance(types, str) else types
            if any(t in ('Product', 'Drug') for t in types) and node.get('name'):
                offers = node.get('offers', [])
                offers = offers if isinstance(offers, list) else [offers]
                for offer in offers:
                    if not isinstance(offer, dict) or offer.get('priceCurrency', '').upper() != 'UZS':
                        continue
                    raw = offer.get('price', offer.get('lowPrice'))
                    try:
                        price = float(raw)
                    except (TypeError, ValueError):
                        continue
                    if not 0 < price < float('inf'):
                        continue
                    url = urljoin(page_url, offer.get('url') or node.get('url') or page_url)
                    if urlparse(url).hostname != 'osonapteka.uz':
                        continue
                    maker = node.get('manufacturer') or ''
                    if isinstance(maker, dict):
                        maker = maker.get('name', '')
                    found.append(dict(site='oson', site_id=str(node.get('sku', '')),
                                      barcode=str(node.get('gtin13', '')), name=node['name'],
                                      manufacturer=str(maker), price=price, currency='UZS', url=url,
                                      observed_at=now(), price_kind='advertised_minimum' if 'lowPrice' in offer else 'offer',
                                      location='Uzbekistan (site default)'))
            for key in ('@graph', 'itemListElement', 'item'):
                if key in node:
                    visit(node[key])
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            visit(json.loads(script.get_text()))
        except (ValueError, TypeError):
            continue
    return found


class BrowserCrawler:
    def __init__(self, profile=None, interactive=False, agent_bus=None):
        self.profile = profile
        self.interactive = interactive
        self.agent_bus = agent_bus  # AgentBus instance for IP-blocked sites
        self.delay = max(2, float(os.getenv('CRAWL_DELAY_SECONDS', '3')))
        self.max_pages = max(1, min(10, int(os.getenv('CRAWL_MAX_PAGES', '3'))))
        self.robots = {}
        self.last_request = {}
        self.assessments = {}
        self.robots_checked = {}
        self.verification = {'state':'idle','message':''}
        self.verification_timeout=max(1,min(120,float(os.getenv('DORI_VERIFICATION_TIMEOUT','30'))))
        self.max_backoff=max(0,min(300,float(os.getenv('DORI_MAX_BACKOFF','30'))))

    async def __aenter__(self):
        options = launch_options(interactive=self.interactive)
        self.playwright = await async_playwright().start()
        try:
            profile = self.profile or os.getenv('DORI_BROWSER_PROFILE')
            if profile:
                self.context = await self.playwright.chromium.launch_persistent_context(profile, locale='ru-RU', **options)
                self.browser = None
            else:
                self.browser = await self.playwright.chromium.launch(**options)
                self.context = await self.browser.new_context(locale='ru-RU')
        except Exception:
            await self.playwright.stop()
            raise
        # Retain ordinary browser navigation/session handling, remove expensive assets.
        if not self.interactive:
            await self.context.route('**/*', lambda route: route.abort() if route.request.resource_type in
                                     ('image', 'media', 'font') else route.continue_())
        return self

    async def __aexit__(self, *exc):
        await self.context.close()
        if self.browser:
            await self.browser.close()
        await self.playwright.stop()

    def verification_progress(self, state, message):
        if self.verification.get('state')!=state:
            log.info('browser verification state=%s message=%s',state,message)
        self.verification={'state':state,'message':message}

    async def browser_load(self, page, url):
        """Same browser/UA/profile for pages and robots; bounded server backoff."""
        self.verification_progress('loading','Loading website in the existing browser session.')
        try:
            for attempt in range(2):
                response=await page.goto(url,wait_until='domcontentloaded',timeout=60000)
                status=response.status if response else 200
                if status==429 or status in (502,503,504):
                    wait=retry_after_seconds(response.headers.get('retry-after'))
                    wait=max(self.delay*(2**attempt),wait or 0)
                    if attempt==0 and wait<=self.max_backoff:
                        self.verification_progress('backoff',f'HTTP {status}: waiting {wait:g} seconds before one retry.')
                        await asyncio.sleep(wait)
                        continue
                    if status==429:
                        raise RateLimited(f'Website rate limited this session. Retry after at least {wait:g} seconds; no early retry was made.')
                    raise SourceError(f'Website returned HTTP {status} after bounded retries')
                outcome=await settle(page,response,self.verification_timeout,self.verification_progress)
                if outcome.state=='human_verification':
                    raise VerificationRequired('Website requires human verification. Complete it in the browser, then check connection.')
                if outcome.state in ('access_blocked','unexpected_redirect'):
                    raise AccessBlocked('Website denies access or redirected away from its host; browser verification did not grant access.')
                if outcome.state=='verification_timeout':
                    raise AutomaticVerificationTimeout('Automatic browser verification timed out. Inspect the browser and retry; no successful verification was assumed.')
                if outcome.status==468 and outcome.automatic and attempt==0:
                    # Confirm the granted session with one normal request; never
                    # assume that a changed challenge DOM means server access.
                    continue
                if outcome.status>=400 and not (outcome.status==404 and urlparse(url).path=='/robots.txt') and not (outcome.status==468 and outcome.state in ('prices_visible','no_results')):
                    raise SourceError(f'HTTP {outcome.status}: no verified product page was obtained')
                self.verification_progress('ready','Browser page loaded'+(' after automatic verification.' if outcome.automatic else '.'))
                return response,outcome
        except SourceError as exc:
            self.verification_progress(exc.code,str(exc))
            raise
        except Exception as exc:
            self.verification_progress('source_error','Browser request failed: '+type(exc).__name__)
            raise

    async def allowed(self, url):
        root=f'{urlparse(url).scheme}://{urlparse(url).netloc}'
        loop=asyncio.get_running_loop()
        if root not in self.robots or loop.time()-self.robots_checked.get(root,0)>300:
            robots_page=await self.context.new_page()
            try:
                response,outcome=await self.browser_load(robots_page,root+'/robots.txt')
                status=outcome.status
                if status==404:
                    content=''
                elif status==200:
                    content=await robots_page.locator('body').inner_text()
                    # Navigation after a challenge can replace the response. Use the
                    # current page's plain-text rendering, but reject HTML challenge pages.
                    if '<html' in content.casefold():
                        raise CrawlPermissionError('robots.txt did not provide a readable policy')
                    current_html=await robots_page.content()
                    if not ('<pre' in current_html.casefold() or 'text/plain' in (response.headers.get('content-type','') if response else '')):
                        raise CrawlPermissionError('robots.txt returned HTML instead of a plain-text policy')
                else:
                    raise CrawlPermissionError(f'robots.txt returned HTTP {status}')
                parser=RobotFileParser()
                parser.parse(content.splitlines())
                self.robots[root]=parser
                self.robots_checked[root]=loop.time()
            except (VerificationRequired,RateLimited,AutomaticVerificationTimeout):
                raise
            except SourceError as exc:
                raise CrawlPermissionError('Cannot verify crawl permission: '+str(exc)) from exc
            finally:
                await robots_page.close()
        parser=self.robots[root]
        if not parser.can_fetch('DoriPriceBot',url):
            raise CrawlPermissionError('robots.txt disallows this search path')
        return max(self.delay,parser.crawl_delay('DoriPriceBot') or parser.crawl_delay('*') or 0)

    async def navigate(self, page, url):
        try:
            delay=await self.allowed(url)
        except (VerificationRequired,AutomaticVerificationTimeout):
            # Surface the policy challenge in the admin-controlled page before
            # closing the temporary policy tab; the same cookies are shared.
            await page.goto(f'{urlparse(url).scheme}://{urlparse(url).netloc}/robots.txt',wait_until='domcontentloaded',timeout=60000)
            raise
        host=urlparse(url).hostname
        loop=asyncio.get_running_loop()
        await asyncio.sleep(max(0,self.last_request.get(host,0)+delay-loop.time()))
        self.last_request[host]=loop.time()
        await self.browser_load(page,url)

    async def assess_page(self, page, site):
        from .ai import analyze_visible_page, AIExtractionError
        import hashlib
        text=await page.locator('body').inner_text()
        key=(page.url, hashlib.sha256(text.encode()).hexdigest())
        cached=self.assessments.get(id(page))
        if cached and cached[0]==key:
            return cached[1]
        try:
            shot=await page.screenshot(type='jpeg',quality=55,timeout=5000)
        except Exception:
            shot=None
        try:
            result=await analyze_visible_page(text,page.url,site,screenshot=shot)
        except AIExtractionError as exc:
            raise ExtractionError(str(exc)) from exc
        self.assessments[id(page)]=(key,result)
        return result

    async def ai_extract(self, page, site):
        result=await self.assess_page(page,site)
        state=result['state']
        if state=='human_verification':
            raise VerificationRequired(result['reason'] or 'AI detected a human verification step')
        if state=='access_blocked':
            raise AccessBlocked(result['reason'] or 'Website denies access without a verification control')
        if state=='rate_limited':
            raise RateLimited(result['reason'] or 'Website rate limited this session')
        if state=='no_results':
            return [],{'status':'no_results','url':page.url,'pages':1,'assessment':result['reason']}
        if result['offers']:
            return result['offers'],{'status':'ok','url':page.url,'pages':1,'extraction_method':'openai',
                                     'scope':'AI-parsed visible prices; review product matches',
                                     'assessment':result['reason']}
        if state=='prices_visible':
            raise ExtractionError(f"AI saw prices but {result['validated']}/{result['proposed']} extracted listings passed text evidence checks. Try another product or check the page layout.")
        raise ExtractionError('AI page assessment: '+state+'. '+result['reason'])

    async def search(self, site, product, page=None, use_ai=None):
        log.info('search start site=%s product_id=%s name=%r use_ai=%s', site, product.get('id'), product['name'], use_ai)
        try:
            offers, details = await self._search(site, product, page=page, use_ai=use_ai)
        except Exception as exc:
            if isinstance(exc, (SourceError, ValueError)):
                log.warning('search stopped site=%s product_id=%s: %s: %s', site, product.get('id'), type(exc).__name__, exc)
            else:
                log.exception('search crashed site=%s product_id=%s', site, product.get('id'))
            raise
        sample = [f"{o['name'][:60]} @ {o['price']}" for o in offers[:3]]
        log.info('search done site=%s product_id=%s status=%s method=%s offers=%d sample=%s url=%s',
                 site, product.get('id'), details.get('status'), details.get('extraction_method', 'page_parser'),
                 len(offers), sample, details.get('url'))
        if details.get('warning'):
            log.warning('search warning site=%s product_id=%s: %s', site, product.get('id'), details['warning'])
        return offers, details

    async def _search(self, site, product, page=None, use_ai=None):
        from .matching import search_term
        if use_ai is None:
            use_ai = os.getenv('OPENAI_PARSE_HTML', 'false').lower() == 'true'

        # Agent shortcut: when a Chrome extension is connected and site is Oson
        # (which is IP-blocked on the server), skip the server-side browser entirely
        # and fetch directly through the user's real Chrome.
        if site == 'oson' and self.agent_bus and self.agent_bus.connected() and page is None:
            offers, details = await agent_search_oson(self.agent_bus, product, use_ai=use_ai)
            if details.get('status') in ('ok', 'no_results'):
                return offers, details
            # Fall through to server-side browser as last resort

        # Agent shortcut for ArzonApteka: when user is logged in via extension,
        # use the per-pharmacy checkout page to get prices for each branch in the region.
        if site == 'arzon' and self.agent_bus and self.agent_bus.connected() and page is None:
            region_id = int(os.getenv('ARZON_REGION_ID', '2114'))
            offers, details = await agent_search_arzon(self.agent_bus, product, region_id=region_id)
            if details.get('status') in ('ok', 'no_results'):
                return offers, details
            # Fall through to server-side browser on error

        own_page = page is None
        page = page or await self.context.new_page()
        self.assessments.pop(id(page),None)
        try:
            if site == 'arzon':
                params = {'barcode': product['barcode']} if product.get('barcode') else {'q': search_term(product)}
                url = 'https://arzonapteka.uz/ru/search?' + urlencode(params)
                await self.navigate(page, url)
                try:
                    await page.wait_for_function("""() => [...document.querySelectorAll('article[data-product-card]')].some(card =>
                        card.querySelector('a[href*=\"/products/\"][aria-label]') && /[0-9][0-9\\s.,]*\\s*(?:с[ўу]м|UZS)/i.test(card.innerText))""", timeout=20000)
                except Exception:
                    body = (await page.locator('body').inner_text()).casefold()
                    if classify_text(body)=='no_results':
                        return [], {'status': 'no_results', 'url': page.url, 'pages': 1}
                    if use_ai:
                        return await self.ai_extract(page,site)
                    state=classify_text(body)
                    if state=='human_verification':
                        raise VerificationRequired('Website requests human verification')
                    if state=='access_blocked':
                        raise AccessBlocked('Website denies access')
                    raise ExtractionError('Search cards not found; page may be loading or markup changed. Enable AI parsing for page assessment.')
                offers, visited, pages = [], set(), 0
                for _ in range(self.max_pages):
                    visited.add(page.url)
                    pages += 1
                    offers.extend(parse_arzon(await page.content(), page.url))
                    next_link = page.locator('a[rel="next"]').first
                    if not await next_link.count():
                        break
                    href = await next_link.get_attribute('href')
                    next_url = urljoin(page.url, href or '')
                    if next_url in visited or urlparse(next_url).hostname != 'arzonapteka.uz':
                        break
                    await self.navigate(page, next_url)
                if not offers and use_ai:
                    return await self.ai_extract(page,site)
                if not offers:
                    raise SourceError('Cards found but no verifiable UZS prices parsed')
                offers = list({(o['url'], o['price']): o for o in offers}.values())
                return offers, {'status': 'ok', 'url': url, 'pages': pages,
                                'scope': 'Advertised starting prices; bounded search, not all pharmacy offers'}
            if site != 'oson':
                raise ValueError('Unknown site')
            url='https://osonapteka.uz/search?'+urlencode({'q':search_term(product)})
            await self.navigate(page,url)
            try:
                await page.wait_for_function("""() => /[0-9][0-9\\s.,]*\\s*(?:с[ўу]м|UZS)/i.test(document.body.innerText)
                    || /ничего не найдено|ничего не нашли|лекарств:\\s*0|access forbidden|verify you are human/i.test(document.body.innerText)""",timeout=20000)
            except Exception:
                pass  # AI can distinguish a slow page, challenge, or unfamiliar layout.
            text=await page.locator('body').inner_text()
            ai_error=None
            if use_ai:
                try:
                    extracted=await self.ai_extract(page,site)
                    if extracted[0]:
                        return extracted
                    ai_error='AI reported no priced results.'
                except ExtractionError as exc:
                    ai_error=str(exc)
                    # A deterministic card parser can still recover loaded prices.
            from .oson_cards import parse_oson_cards
            offers=parse_oson_jsonld(await page.content(),page.url)
            method='json_ld'
            if not offers:
                offers=parse_oson_cards(await page.content(),page.url)
                method='visible_cards'
            if offers:
                details={'status':'ok','url':page.url,'pages':1,'extraction_method':method,
                         'scope':'Visible Oson starting prices; verify matching product packages'}
                if ai_error:details['warning']=ai_error+' Used visible-card fallback.'
                return offers,details
            state=classify_text(text)
            if state=='no_results':
                return [],{'status':'no_results','url':page.url,'pages':1}
            if state=='human_verification':
                raise VerificationRequired('Website requests human verification')
            if state=='access_blocked':
                raise AccessBlocked('Website denies access')
            if ai_error:
                raise ExtractionError(ai_error)
            raise ExtractionError('Oson page loaded but no supported priced cards were extracted. Enable AI parsing when an OpenAI key is configured.')
        except (VerificationRequired, AccessBlocked) as exc:
            if isinstance(exc,CrawlPermissionError):
                raise
            if use_ai:
                # Let AI assess the actual page before asking a person to act.
                return await self.ai_extract(page,site)
            raise
        finally:
            if own_page:
                self.assessments.pop(id(page),None)
                await page.close()

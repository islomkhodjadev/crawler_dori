import asyncio
import json

from dori.adapters import (agent_search_arzon, agent_search_oson, arzon_limit_reached, oson_page_lists_product,
                           parse_arzon_pharmacies, parse_oson_pharmacies)
from dori.agent import AgentBus, AgentInfo
from dori.local_area import mark_local_offers

SLUG = 'l-tiroksin-50-tab-50mkg-n50-berlin-chemiemenarini-gyermaniya'
PAGE = 'https://osonapteka.uz/pos-product/' + SLUG
NAME = 'L-Тироксин 50 таб. 50мкг №50'
PRODUCT = {'id': 18, 'name': 'L-ТИРОКСИН 50 БЕРЛИН ХЕМИ ТАБ №50', 'manufacturer': 'БЕРЛИН-ХЕМИ, ГЕРМАНИЯ'}


def store(ordering='distance', slug=SLUG):
    def row(name, price, distance):
        return {'slug': name, 'name': name, 'address': 'ул. 1', 'regionName': 'Мирабад', 'distance': distance,
                'totalAmount': price, 'productList': [{'productName': NAME, 'slug': slug, 'price': price}]}
    return json.dumps({'ordering': ordering, 'currentPage': 1, 'totalPages': 9,
                       'posList': [row('Рядом', 27000, 850), row('Далеко', 25000, 7400)]})


def test_oson_distance_comes_from_the_sites_nearest_sort():
    offers = parse_oson_pharmacies(store(), NAME, PAGE)
    assert [o.get('site_distance_km') for o in offers] == [0.85, 7.4]
    assert all('site_distance_km' not in o for o in parse_oson_pharmacies(store('total'), NAME, PAGE))
    mark_local_offers(offers, (41.32, 69.27), 3.0, 'Агент')
    assert [(o['location_status'], o['distance_km']) for o in offers] == [('nearby', 0.85), ('outside', 7.4)]


def test_oson_page_is_identified_by_the_product_slug_on_each_row():
    assert oson_page_lists_product(store(), PAGE + '?region=ozbekiston-boylab')
    assert not oson_page_lists_product(store(slug='another-product'), PAGE)
    assert not oson_page_lists_product('<html></html>', PAGE)


def test_arzon_card_distance_is_read_in_nearest_mode():
    html = ('<p>Аптека А</p><p>850 м</p><p>Адрес: ул. Первая</p><p>L-Тироксин</p><p>1 шт × 27 000 сўм</p><p>Выбрать</p>'
            '<p>Аптека Б</p><p>4,2 км</p><p>Адрес: ул. Вторая</p><p>L-Тироксин</p><p>1 шт × 25 000 сўм</p><p>Выбрать</p>'
            '<p>Аптека В</p><p>Адрес: ул. Третья</p><p>L-Тироксин</p><p>1 шт × 26 000 сўм</p>')
    offers = parse_arzon_pharmacies(html, 'L-Тироксин', 'https://arzonapteka.uz/ru/products/x')
    assert [(o['pharmacy_name'], o.get('site_distance_km')) for o in offers] == [
        ('Аптека А', 0.85), ('Аптека Б', 4.2), ('Аптека В', None)]


def test_only_new_extensions_are_asked_for_nearest():
    bus = AgentBus()
    old, new = object(), object()
    bus._agents[old] = AgentInfo(id='a', name='old', version='1.3.0')
    assert not bus.supports_nearest(old) and not bus.supports_nearest()
    bus._agents.pop(old)
    bus._agents[new] = AgentInfo(id='b', name='new', version='1.3.1')
    assert bus.supports_nearest(new) and bus.supports_nearest()


def rendered(state):
    """A page whose Nuxt payload holds the state the way the site ships it: cells that point at each other."""
    cells = []

    def add(value):
        index = len(cells)
        cells.append(None)
        if isinstance(value, dict):
            cells[index] = {key: add(item) for key, item in value.items()}
        elif isinstance(value, list):
            cells[index] = [add(item) for item in value]
        else:
            cells[index] = value
        return index
    add({'data': ['ShallowReactive', {'product-offers': json.loads(state)}]})
    return f'<html><body><h1>Цены в аптеках</h1><script type="application/json">{json.dumps(cells)}</script></body></html>'


def test_rendered_oson_page_yields_its_pharmacy_list():
    from dori.adapters import oson_offers_state
    assert json.loads(oson_offers_state(rendered(store()))) == json.loads(store())
    assert oson_offers_state('<html><body>Подтвердите, что вы человек</body></html>') is None


class Agent:
    def __init__(self):
        self.asked = []

    def supports_nearest(self):
        return True

    def agent_key(self):
        return 'branch-agent'


def test_branch_run_opens_oson_in_nearest_mode(monkeypatch):
    card = {'site': 'oson', 'name': NAME + ' (Berlin-Chemie/Menarini (Германия))', 'manufacturer': '', 'price': 26000.0,
            'currency': 'UZS', 'url': PAGE, 'price_kind': 'advertised_minimum'}

    async def search(*args):
        return [card], '<html></html>', 'https://osonapteka.uz/search'

    async def judge(product, candidates):
        for c in candidates:
            c['ai'] = {'label': 'exact', 'confidence': .97, 'reason': 'тест', 'model': 'fake'}
        return candidates

    class Oson(Agent):
        async def fetch_oson_pharmacies(self, url, regions, nearest=None):
            self.asked.append((url, nearest))
            return {'url': url, 'product_name': 'Цены в аптеках', 'html': rendered(store())}

    agent = Oson()
    monkeypatch.setattr('dori.adapters._fetch_oson_page', search)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    offers, details = asyncio.run(agent_search_oson(agent, PRODUCT, use_ai=False, judge=judge,
                                                    nearby=((41.322628, 69.277426), 3.0)))
    assert agent.asked == [(PAGE + '?ordering=distance&maxDistance=3000',
                            {'nearest': True, 'lat': 41.322628, 'lng': 69.277426, 'radius_m': 3000})]
    assert [o['site_distance_km'] for o in offers] == [0.85, 7.4] and all(o['ai']['label'] == 'exact' for o in offers)
    assert all(o['url'] == PAGE and o['identity_verified'] for o in offers)
    assert details['extraction_method'] == 'agent_oson_nearest_pharmacies+ai_judge'


def test_oson_page_without_the_distance_sort_is_not_used(monkeypatch):
    card = {'site': 'oson', 'name': NAME, 'manufacturer': '', 'price': 26000.0, 'currency': 'UZS', 'url': PAGE,
            'price_kind': 'advertised_minimum'}

    async def search(*args):
        return [card], '<html></html>', 'https://osonapteka.uz/search'

    async def judge(product, candidates):
        for c in candidates:
            c['ai'] = {'label': 'exact', 'confidence': .97, 'reason': 'тест', 'model': 'fake'}
        return candidates

    class Oson(Agent):
        async def fetch_oson_pharmacies(self, url, regions, nearest=None):
            return {'url': url, 'html': rendered(store('total'))}

    monkeypatch.setattr('dori.adapters._fetch_oson_page', search)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    offers, _ = asyncio.run(agent_search_oson(Oson(), PRODUCT, use_ai=False, judge=judge,
                                              nearby=((41.322628, 69.277426), 3.0)))
    assert offers and all(o['review_only'] for o in offers)


def test_arzon_daily_limit_is_reported_and_not_retried(monkeypatch):
    monkeypatch.setattr('dori.adapters._arzon_limit_day', {})

    async def judge(product, candidates):
        for c in candidates:
            c['ai'] = {'label': 'exact', 'confidence': .97, 'reason': 'тест', 'model': 'fake'}
        return candidates

    class Arzon(Agent):
        async def fetch(self, url, site):
            return {'html': '<article data-product-card="detailed"><p>L-Тироксин 50 Берлин-хеми, 50 мкг таб. №50</p>'
                            '<p>26 000 сўм</p><a aria-label="L-Тироксин" href="/ru/products/l-1"></a></article>'}

        async def fetch_arzon_pharmacies(self, url, region, nearest=None):
            self.asked.append(url)
            return {'html': '<div role="dialog"><h2>Лимит поисков исчерпан</h2><p>Вы использовали все поиски на сегодня.</p></div>', 'url': url}

    agent = Arzon()
    for _ in range(2):
        offers, details = asyncio.run(agent_search_arzon(agent, PRODUCT, judge=judge, nearby=((41.32, 69.27), 3.0)))
        assert details.get('site_limit') and offers and all(o['review_only'] for o in offers)
    assert len(agent.asked) == 1 and arzon_limit_reached(agent)


def test_arzon_unfolded_card_as_the_site_renders_it():
    """Layout taken from the live pharmacy chooser: distance, hours and "updated N мин" sit under the name."""
    html = ('<div><h3>СЕТЬ АПТЕК +03 Ф-Л №13</h3><span>500 м</span><span>24/7</span><span>58 мин</span>'
            '<p><b>Адрес:</b> г.Ташкент, Юнусабадский р-н, ул. Ш.Рашидова 67</p><p><b>Ориентир:</b> супемаркет "Korzinka" Ц-5</p>'
            '<p>Витамин В комплекс натур + Витамин С, №30</p><p>1 шт × 235 000 сўм</p><p>В наличии 1 уп.</p>'
            '<p>235 000 сўм</p><button>Выбрать</button><button>Свернуть</button></div>'
            '<div><span>Бронирование</span><h3>Bilol Farm сеть аптек №10 (Универсам)</h3><span>4.7 км</span>'
            '<span>08:00 – 23:00</span><span>4 мин</span><p><b>Адрес:</b> г.Ташкент, Чиланзарский р-н</p>'
            '<p>Витамин В комплекс натур + Витамин С, №30</p><p>1 шт × 60 000 сўм</p><p>60 000 сўм</p>'
            '<button>Забронировать</button></div>')
    offers = parse_arzon_pharmacies(html, 'Витамин В комплекс натур + Витамин С, №30', 'https://arzonapteka.uz/ru/products/x')
    assert [(o['pharmacy_name'], o['price'], o['site_distance_km']) for o in offers] == [
        ('СЕТЬ АПТЕК +03 Ф-Л №13', 235000.0, 0.5), ('Bilol Farm сеть аптек №10 (Универсам)', 60000.0, 4.7)]
    assert offers[0]['pharmacy_address'] == 'г.Ташкент, Юнусабадский р-н, ул. Ш.Рашидова 67'


def test_limit_words_in_hidden_translations_are_not_a_limit():
    from dori.adapters import arzon_limit_shown
    translations = '<script>self.__next_f.push([1,"{\\"limit\\":{\\"title\\":\\"Лимит поисков исчерпан\\"}}"])</script>'
    assert not arzon_limit_shown('<html><body><h1>Выбор аптеки</h1><p>Аптека</p>' + translations + '</body></html>')
    assert arzon_limit_shown('<html><body><div role="dialog"><h2>Лимит поисков исчерпан</h2></div>' + translations + '</body></html>')


def test_queue_worker_prices_products_around_the_agents_branch(tmp_path, monkeypatch):
    from dori.queue import CrawlQueue, queue_worker
    from dori.storage import Store

    db = Store(str(tmp_path / 'db.sqlite3'))
    pid = db.import_products([{'name': PRODUCT['name'], 'manufacturer': PRODUCT['manufacturer'], 'invoice_price': 26500.0}], 'test')[0]
    db.assign_agent('branch-agent', 13, 41.322628, 69.277426)
    queue = CrawlQueue(db.path)
    seen = {}

    async def oson(bus, product, judge=None, nearby=None, **options):
        seen.update(judge=judge is not None, nearby=nearby)
        offers = parse_oson_pharmacies(store(), NAME + ' (Berlin-Chemie AG (Германия))', PAGE)
        for offer in offers:
            offer.update(identity_verified=True, price=22000.0,
                         ai={'label': 'exact', 'confidence': .97, 'reason': 'тест', 'model': 'fake'})
        return offers, {'status': 'ok', 'url': PAGE, 'ai_judged': True}

    class Bus(Agent):
        def connected(self):
            return 1

        def agent_name(self):
            return 'Аптека FOM №1'

    monkeypatch.setattr('dori.adapters.agent_search_oson', oson)
    run = db.create_run(1, sites=['oson'], force=True)
    db.update_run(run, status='running')
    session = queue.create_session(run, 'test', 1)
    queue.enqueue(session, [pid], ('oson',))

    async def drive():
        worker = asyncio.create_task(queue_worker(Bus(), 'branch-agent', queue, db, run, session))
        for _ in range(100):
            if db.report(run)['products']:
                break
            await asyncio.sleep(.05)
        queue.stop_session()
        await asyncio.wait_for(worker, timeout=3)
    asyncio.run(drive())
    assert seen == {'judge': True, 'nearby': ((41.322628, 69.277426), 3.0)}
    row = db.report(run)['products'][0]
    assert {o['pharmacy_name']: (o['match_status'], o['location_status']) for o in row['offers']} == {
        'Рядом': ('accepted', 'nearby'), 'Далеко': ('accepted', 'outside')}
    assert row['estimate']['value'] == 22000.0


def test_oson_search_data_fills_brand_manufacturer_and_substance():
    from dori.adapters import add_oson_product_facts
    cells = []

    def add(value):
        index = len(cells)
        cells.append(None)
        if isinstance(value, dict):
            cells[index] = {key: add(item) for key, item in value.items()}
        elif isinstance(value, list):
            cells[index] = [add(item) for item in value]
        else:
            cells[index] = value
        return index
    add({'products': [{'slug': SLUG, 'productName': NAME, 'productFullName': NAME + ' (Berlin-Chemie/Menarini (Германия))',
                       'brandName': 'Berlin-Chemie/Menarini (Германия)', 'manufacturerName': 'Berlin-Chemie AG (Германия)',
                       'manufacturerCountryName': 'Германия', 'anatomicalTherapeuticChemicalCode': 'H03AA01',
                       'anatomicalTherapeuticChemicalName': 'Левотироксин натрия', 'pharmacyCount': 2552,
                       'minPrice': 4000, 'maxPrice': 35000, 'pieceUnitName': None}]})
    html = f'<html><body><script type="application/json">{json.dumps(cells)}</script></body></html>'
    card = {'site': 'oson', 'name': NAME, 'manufacturer': '', 'price': 4000.0, 'url': PAGE + '?region=ozbekiston-boylab'}
    other = {'site': 'oson', 'name': 'Другое', 'manufacturer': '', 'price': 1.0, 'url': 'https://osonapteka.uz/pos-product/other'}
    assert add_oson_product_facts([card, other], html) == 1
    assert card['manufacturer'] == 'Berlin-Chemie/Menarini (Германия), Berlin-Chemie AG (Германия)'
    assert card['substance'] == 'H03AA01 Левотироксин натрия' and card['pharmacy_count'] == 2552
    assert other['manufacturer'] == ''
    from dori.matching import match
    ours = {'name': 'L-ТИРОКСИН 50 ТАБ 50МКГ №50', 'manufacturer': 'БЕРЛИН-ХЕМИ, ГЕРМАНИЯ'}
    assert not any('manufacturer' in reason for reason in match(ours, card)['reasons'])
    assert 'manufacturer differs' in match(dict(ours, manufacturer='ФАРМАК, УКРАИНА'), card)['reasons']


def payload_page(objects):
    cells = []

    def add(value):
        index = len(cells)
        cells.append(None)
        if isinstance(value, dict):
            cells[index] = {key: add(item) for key, item in value.items()}
        elif isinstance(value, list):
            cells[index] = [add(item) for item in value]
        else:
            cells[index] = value
        return index
    add(objects)
    return f'<html><body><script type="application/json">{json.dumps(cells)}</script></body></html>'


def test_incomplete_oson_title_is_settled_from_its_product_page(monkeypatch):
    slug = 'tirosnab-tab-n50'
    card = {'site': 'oson', 'name': 'Тироснаб таб. №50 (Biomed Industry (Узбекистан))', 'manufacturer': 'Biomed Industry',
            'price': 15000.0, 'currency': 'UZS', 'url': f'https://osonapteka.uz/pos-product/{slug}?region=x',
            'price_kind': 'advertised_minimum'}
    product = {'id': 7, 'name': 'ТИРОСНАБ 100МКГ ТАБ №50', 'manufacturer': 'BIOMED INDUSTRY, УЗБЕКИСТАН'}
    product_page = payload_page({'product': {'slug': slug, 'productName': 'Тироснаб таб. №50', 'manufacturerName': 'BioMed Industry',
                                             'productFullName': 'Тироснаб таб. №50 (Biomed Industry)'},
                                 'instruction': [{'title': 'Состав', 'orderNumber': 3, 'description': '<p>Йод 100 мкг</p>'},
                                                 {'title': 'Передозировка', 'orderNumber': 9, 'description': 'не важно'},
                                                 {'title': 'Состав и форма выпуска', 'orderNumber': 1, 'description': '25 - блистеры (2)'}]})
    seen = []

    async def search(*args):
        return [dict(card)], '<html></html>', 'https://osonapteka.uz/search'

    async def judge(product, candidates):
        for c in candidates:
            seen.append(c.get('details'))
            label = 'exact' if c.get('details') else 'unsure'
            c['ai'] = {'label': label, 'confidence': .95, 'reason': 'тест', 'model': 'fake'}
        return candidates

    class Oson(Agent):
        async def fetch(self, url, site):
            self.asked.append(url)
            return {'html': product_page, 'url': url}

        async def fetch_oson_pharmacies(self, url, regions, nearest=None):
            return {'url': url, 'html': rendered(store(slug=slug))}

    agent = Oson()
    monkeypatch.setattr('dori.adapters._fetch_oson_page', search)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    offers, details = asyncio.run(agent_search_oson(agent, product, use_ai=False, judge=judge,
                                                    nearby=((41.322628, 69.277426), 3.0)))
    assert agent.asked == [f'https://osonapteka.uz/{slug}?tab=instructions']
    assert seen == [None, 'Состав и форма выпуска: 25 - блистеры (2); Состав: Йод 100 мкг']
    assert [o['site_distance_km'] for o in offers] == [0.85, 7.4] and offers[0]['ai']['label'] == 'exact'

import asyncio

import dori.ai as ai
from dori.adapters import search_candidates_for_review, site_check
from dori.storage import Store

PRODUCT = {'name': '1 ШПРИЦ 1МЛ U-100 (INSULIN) C ИГЛОЙ N1', 'manufacturer': 'PHARMA CHOICE1',
           'invoice_price': 1300.0}
URL = 'https://osonapteka.uz/pos-product/'


def card(name, price=500.0, maker=''):
    return {'site': 'oson', 'site_id': '', 'name': name, 'manufacturer': maker, 'price': price,
            'currency': 'UZS', 'url': URL + name[:12], 'price_kind': 'advertised_minimum'}


def collect(tmp_path, monkeypatch, verdicts, cards, calls=None):
    store = Store(str(tmp_path / 'db.sqlite3'))
    pid = store.import_products([PRODUCT], 'test')[0]
    product = store.products([pid])[0]

    async def fake(product, candidates):
        if calls is not None:
            calls.append(len(candidates))
        return [{'label': verdicts[c['name']][0], 'confidence': verdicts[c['name']][1],
                 'reason': 'тест', 'model': 'fake'} for c in candidates]
    monkeypatch.setenv('OPENAI_API_KEY', 'test')
    monkeypatch.setattr(ai, 'judge_candidates', fake)
    shortlist, details = search_candidates_for_review(product, cards, URL)
    offers = asyncio.run(ai.judge_offers(store, product, shortlist))
    run = store.create_run([product])
    store.save_result(run, pid, 'oson', details, offers)
    return store, run, product, shortlist


def test_ai_verdict_accepts_exact_and_drops_other_size_maker_and_pack(tmp_path, monkeypatch):
    same = 'Шприц инсулиновый с иглой 1мл U-100 №1 (Pharma Choice (Индия))'
    big = 'Шприц инъекционный 10мл №1'
    other = 'Шприц инсулиновый 1мл №1 (Makro Farm Andijan (Узбекистан))'
    box = 'Шприц инсулиновый с иглой 1мл U-100 №100 (Pharma Choice (Индия))'
    store, run, _, _ = collect(tmp_path, monkeypatch, {
        same: ('exact', .95), big: ('other_strength_or_form', .99), other: ('other_maker', .97), box: ('other_pack', .97),
    }, [card(same), card(big), card(other), card(box)])
    row = store.report(run)['products'][0]
    assert {o['name']: o['match_status'] for o in row['offers']} == {same: 'accepted'}
    assert row['estimate']['value'] == 500.0
    assert 'автоматически' in row['offers'][0]['comment'] and 'ИИ' in row['offers'][0]['comment']


def test_exact_verdict_is_not_auto_accepted_without_a_named_manufacturer(tmp_path, monkeypatch):
    nameless = 'Шприц инсулиновый с иглой 1мл U-100 №1'
    store, run, _, _ = collect(tmp_path, monkeypatch, {nameless: ('exact', .97)}, [card(nameless)])
    assert [o['match_status'] for o in store.report(run)['products'][0]['offers']] == ['review']


def test_exact_verdict_with_far_price_or_low_confidence_waits_for_a_person(tmp_path, monkeypatch):
    far, shaky = 'Шприц инсулиновый с иглой 1мл U-100 №1 (Pharma Choice)', 'Шприц инсулиновый 1мл U-100 №1 (Pharma Choice)'
    store, run, _, _ = collect(tmp_path, monkeypatch, {far: ('exact', .97), shaky: ('exact', .6)},
                               [card(far, price=9000.0), card(shaky)])
    assert {o['match_status'] for o in store.report(run)['products'][0]['offers']} == {'review'}


def test_verdicts_are_stored_and_not_asked_twice(tmp_path, monkeypatch):
    name = 'Шприц инсулиновый 1мл U-100 №1'
    calls = []
    store, _, product, shortlist = collect(tmp_path, monkeypatch, {name: ('exact', .95)}, [card(name)], calls)
    again = asyncio.run(ai.judge_offers(store, product, [dict(shortlist[0], ai=None)]))
    assert calls == [1] and again[0]['ai']['label'] == 'exact'


def test_without_ai_only_rule_matches_survive(tmp_path, monkeypatch):
    store = Store(str(tmp_path / 'db.sqlite3'))
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    shortlist, _ = search_candidates_for_review(PRODUCT, [card('Шприц инсулиновый 0.5мл №1')], URL)
    assert shortlist and not shortlist[0]['rule_review']
    assert asyncio.run(ai.judge_offers(store, PRODUCT, shortlist)) == []


def test_verification_page_is_an_error_not_an_empty_search():
    blocked = site_check('<html><body><h1>Подтвердите, что вы человек</h1><button>Я не робот</button></body></html>', [])
    assert blocked['status'] == 'error' and blocked['page_state'] == 'human_verification'
    assert site_check('<html><body>Ничего не найдено</body></html>', []) is None


def test_ai_named_listing_is_opened_for_nearby_pharmacy_prices(tmp_path, monkeypatch):
    import json
    from dori.adapters import agent_search_oson
    from dori.local_area import mark_local_offers

    store = Store(str(tmp_path / 'db.sqlite3'))
    pid = store.import_products([PRODUCT], 'test')[0]
    product = store.products([pid])[0]
    same, big = 'Шприц инсулиновый с иглой 1мл U-100 №1 (Pharma Choice (Индия))', 'Шприц инъекционный 10мл №1'
    page = URL + 'accu-shot'

    async def search(*args):
        return [card(same) | {'url': page}, card(big)], '<html></html>', 'https://osonapteka.uz/search'

    async def judge(product, candidates):
        labels = {same: ('exact', .96), big: ('other_strength_or_form', .99)}
        for c in candidates:
            c['ai'] = {'label': labels[c['name']][0], 'confidence': labels[c['name']][1], 'reason': 'тест', 'model': 'fake'}
        return [c for c in candidates if c['ai']['label'] == 'exact']

    opened = []

    class Agent:
        async def fetch_oson_pharmacies(self, url, regions):
            opened.append(url)
            return {'url': url, 'product_name': 'Шприц инсулиновый с иглой 1мл U-100 №1', 'data': json.dumps({'posList': [
                {'name': 'Рядом', 'address': 'ул. 1', 'minPrice': 450, 'lat': 41.3110, 'lng': 69.2800},
                {'name': 'Далеко', 'address': 'ул. 2', 'minPrice': 600, 'lat': 41.5000, 'lng': 69.6000}]})}

    monkeypatch.setattr('dori.adapters._fetch_oson_page', search)
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    monkeypatch.setenv('OSON_OPEN_LISTINGS', '1')
    offers, details = asyncio.run(agent_search_oson(Agent(), product, use_ai=False, judge=judge))
    assert opened == [page] and details['ai_judged'] and len(offers) == 2
    mark_local_offers(offers, (41.3111, 69.2797), 3.0, 'Агент')
    run = store.create_run([product])
    store.save_result(run, pid, 'oson', details, offers)
    row = store.report(run)['products'][0]
    assert {o['pharmacy_name']: (o['match_status'], o['location_status']) for o in row['offers']} == {
        'Рядом': ('accepted', 'nearby'), 'Далеко': ('accepted', 'outside')}
    assert row['estimate']['value'] == 450
    store.review(row['offers'][0]['id'], 'rejected')
    assert {o['match_status'] for o in store.report(run)['products'][0]['offers']} == {'rejected'}


def test_unsure_verdict_does_not_keep_a_listing_from_another_manufacturer(tmp_path, monkeypatch):
    from dori.matching import reviewable_match
    product = {'name': 'Азитромицин 500 мг №3', 'manufacturer': 'Teva'}
    unsure = {'label': 'unsure', 'confidence': .94, 'reason': 'форма не указана', 'model': 'fake'}
    def status(name, maker, verdict=unsure):
        return reviewable_match(product, {'site': 'arzon', 'name': name, 'manufacturer': maker, 'price': 10000.0,
                                          'url': 'https://arzonapteka.uz/ru/products/x', 'review_only': True,
                                          'ai': verdict})['status']
    assert status('Азитромицин, 500 мг, таб. №3', 'Dentafill Plyus, ООО') == 'rejected'
    assert status('Азитромицин, 500 мг, таб. №6', 'Teva') == 'rejected'
    assert status('Азитромицин, 500 мг, таб. №3', 'Teva') == 'review'
    assert status('Азитромицин, 500 мг, таб. №3', 'Тева', dict(unsure, label='exact')) == 'review'


def test_panel_is_told_when_the_ai_has_no_credits(monkeypatch):
    import time
    from dori.adapters import ai_listing_prices

    async def judge(product, candidates):
        return candidates                      # the AI answered nothing: candidates carry no verdict

    monkeypatch.setattr(ai, '_judge_failure', {'code': 'credit_balance_exhausted', 'at': time.time()})
    shortlist = [dict(card('Шприц инсулиновый 1мл №1'), review_only=True, rule_review=True)]
    _, details = asyncio.run(ai_listing_prices(PRODUCT, shortlist, {'status': 'ok'}, judge, None, 'osonapteka.uz', ('/',)))
    assert 'закончились средства' in details['warning']
    monkeypatch.setattr(ai, '_judge_failure', {})
    _, details = asyncio.run(ai_listing_prices(PRODUCT, shortlist, {'status': 'ok'}, judge, None, 'osonapteka.uz', ('/',)))
    assert 'warning' not in details

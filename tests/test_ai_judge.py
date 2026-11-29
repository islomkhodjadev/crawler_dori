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


def test_ai_verdict_accepts_exact_drops_wrong_size_and_keeps_other_maker(tmp_path, monkeypatch):
    same = 'Шприц инсулиновый Accu-Shot с иглой 1мл U-100 №1'
    big = 'Шприц инъекционный 10мл №1'
    other = 'Шприц инсулиновый 1мл №1'
    store, run, _, _ = collect(tmp_path, monkeypatch, {
        same: ('exact', .95), big: ('other_strength_or_form', .99), other: ('other_maker', .8),
    }, [card(same), card(big), card(other, maker='Makro Farm')])
    row = store.report(run)['products'][0]
    statuses = {o['name']: o['match_status'] for o in row['offers']}
    assert statuses == {same: 'accepted', other: 'review'}
    assert row['estimate']['value'] == 500.0
    accepted = next(o for o in row['offers'] if o['name'] == same)
    assert 'автоматически' in accepted['comment'] and 'ИИ' in accepted['comment']


def test_exact_verdict_with_far_price_or_low_confidence_waits_for_a_person(tmp_path, monkeypatch):
    far, shaky = 'Шприц инсулиновый с иглой 1мл U-100 №1', 'Шприц инсулиновый 1мл U-100 №1'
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

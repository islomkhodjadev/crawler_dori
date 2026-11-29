from dori.matching import reviewable_match, search_queries

SYRINGE = {'id': 11, 'name': '1 ШПРИЦ 0,3МЛ U-100 (INSULIN)', 'manufacturer': 'КД МЕДИКАЛ, ГЕРМАНИЯ'}
ASCORBIC = {'id': 9, 'name': '1 АСКВРБИНКА К-ТА N10', 'manufacturer': 'УЗБЕКИСТАН'}


def status(product, name, manufacturer=''):
    offer = {'site': 'oson', 'name': name, 'manufacturer': manufacturer, 'price': 500.0,
             'url': 'https://osonapteka.uz/pos-product/x', 'review_only': True}
    return reviewable_match(product, offer)['status']


def test_differently_worded_same_item_goes_to_review():
    assert status(SYRINGE, 'Шприц инсулиновый (0,25x6mm/31Gx4/16") шприц 0.3мл №1 (CHIRANA T. Injecta (Словакия))') == 'review'
    assert status(ASCORBIC, 'Аскорбинка, №10 (клубника)') == 'review'


def test_contradicting_or_unrelated_listings_stay_rejected():
    assert status(SYRINGE, 'Шприц инсулиновый 1мл №1') == 'rejected'
    assert status(SYRINGE, 'Игла для шприц-ручки 0.3мл') == 'rejected'
    assert status(SYRINGE, 'Шприц инсулиновый 0.3 мл', 'SFM, Германия') == 'rejected'
    assert status(ASCORBIC, 'Рутин Аскорбинка SMP, таб. №10') == 'rejected'
    assert status({'name': 'Витамин В6 таб №20'}, 'Витамин В12 таб №20') == 'rejected'


def test_search_queries_drop_shelf_prefix_and_pack_count():
    assert search_queries(ASCORBIC, 'oson') == ['АСКОРБИНКА К-ТА', 'АСКОРБИНКА']
    assert search_queries(SYRINGE, 'arzon') == ['ШПРИЦ', 'ШПРИЦ 0,3МЛ']
    assert search_queries({'name': 'ВИТАМИН В12 500МКГ N10'}, 'arzon')[0] == 'ВИТАМИН В12'


def test_opened_page_title_may_omit_the_maker_note():
    from dori.matching import same_listing_page
    card = 'L-Тироксин 50 таб. 50мкг №50 (Berlin-Chemie/Menarini (Германия), Berlin-Chemie AG (Германия))'
    assert same_listing_page(card, 'L-Тироксин 50 таб. 50мкг №50')
    assert same_listing_page(card, 'L-Тироксин 50 таб. 50мкг №50 цены в аптеках')
    assert not same_listing_page(card, 'L-Тироксин 50 таб. 50мкг №100')
    assert not same_listing_page(card, 'L-Тироксин 100 таб. 100мкг №50')

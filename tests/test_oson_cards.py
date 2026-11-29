from dori.oson_cards import parse_oson_cards

PRODUCT_PAGE = '''<html><body>
<div class="pharmacy-card">
  <div class="head"><h3>999 Apteka №1</h3><span class="price">7 000 сум</span></div>
  <p>Наманган, город Наманган</p>
  <div class="offer"><span>Антисептик Sofderm 3в1 спрей 100мл №1 (Uniderm ООО (Узбекистан))</span><span>7 000 сум</span></div>
</div></body></html>'''


def test_pharmacy_heading_is_not_taken_as_product_name():
    offers = parse_oson_cards(PRODUCT_PAGE, 'https://osonapteka.uz/search?q=sofderm')
    names = {o['name'] for o in offers}
    assert not any('Apteka' in name for name in names)
    assert 'Антисептик Sofderm 3в1 спрей 100мл №1' in names
    assert {o['price'] for o in offers} == {7000.0}


def test_oson_search_uses_pharmacy_link_instead_of_instructions():
    page = '''
    <article><div><h2>Бепантен крем 5% 30г №1</h2><p>от 33 000 сум</p></div>
      <a href="/bepanten-30?tab=instructions">Подробнее</a>
      <a href="/pos-product/bepanten-30?region=ozbekiston-boylab">Цены в аптеках</a>
    </article>
    <article><div><h2>Бепантен крем 5% 100г №1</h2><p>от 50 000 сум</p></div>
      <a href="/bepanten-100?tab=instructions">Подробнее</a>
      <a href="/pos-product/bepanten-100?region=ozbekiston-boylab">Цены в аптеках</a>
    </article>'''
    cards = parse_oson_cards(page, 'https://osonapteka.uz/search?q=bepanten')
    assert [(c['price'], c['url']) for c in cards] == [
        (33000, 'https://osonapteka.uz/pos-product/bepanten-30?region=ozbekiston-boylab'),
        (50000, 'https://osonapteka.uz/pos-product/bepanten-100?region=ozbekiston-boylab'),
    ]

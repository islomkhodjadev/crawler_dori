from dori.dorixona_api import build_import
from dori.matching import exact_match
from dori.storage import Store


def test_synced_manufacturer_updates_existing_sku_for_exact_matching(tmp_path):
    stores = [{'id': 1, 'name': 'Branch 1'}, {'id': 2, 'name': 'Branch 2'}]
    sku = {'product_id': 25, 'name': 'Азитромицин FFS 500 мг таб. №3', 'qty': 4, 'price': 48750}
    db = Store(str(tmp_path / 'stock.sqlite3'))
    old = build_import(stores, {1: [sku]})
    ids = db.import_from_dorixona(*old, 'initial')

    row = {**sku, 'manufacturer': ' Example Pharma, Индия '}
    synced = build_import(stores, {1: [{**sku, 'manufacturer': None}], 2: [row]})
    assert db.import_from_dorixona(*synced, 'resync') == ids
    item = db.products(ids)[0]
    assert item['manufacturer'] == 'Example Pharma, Индия'
    assert item['invoice_price'] == 48750
    offer = {'name': sku['name'], 'manufacturer': 'Example Pharma'}
    assert exact_match(item, offer)['status'] == 'accepted'
    assert exact_match(item, {**offer, 'manufacturer': 'Other Pharma'})['status'] == 'rejected'


def test_exact_manufacturer_with_multiple_company_name_segments():
    product = {'name': 'Example 500 mg tab №3', 'manufacturer': 'Pharma North, Manufacturing South, Индия'}
    assert exact_match(product, dict(product))['status'] == 'accepted'
    other = {**product, 'manufacturer': 'Pharma North, Индия'}
    assert exact_match(product, other)['status'] == 'rejected'

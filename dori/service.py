import asyncio
import json
from collections import Counter
from .adapters import BrowserCrawler, VerificationRequired, now
from .logs import collection_context, get

log = get('service')


async def crawl(store, run_id, products, sites=('arzon', 'oson'), admin=None, use_ai=None, agent_bus=None,
                branch=None, shutdown=None):
    log.info('crawl run=%s start products=%d sites=%s ai=%s', run_id, len(products), list(sites), use_ai)
    if not branch:
        store.update_run(run_id, status='running', sites=json.dumps(list(sites)), phase='Starting browsers')

    completed_products = 0
    judge = None
    if use_ai is not False:
        async def judge(product, candidates):
            from .ai import judge_offers
            return await judge_offers(store, product, candidates)
    known_locations = store.competitor_locations() if branch else None

    async def collect(browser, chunk=None, bus=None, area=None):
        nonlocal completed_products
        effective_products = chunk if chunk is not None else products
        effective_bus = bus if bus is not None else agent_bus
        for product in effective_products:
            for site in sites:
                with collection_context(run_id, product['id'], site):
                    store.update_run(run_id, active_product_id=product['id'], active_site=site, phase='Searching and extracting prices')
                    while True:
                        try:
                            if admin and site == 'oson' and effective_bus and effective_bus.connected():
                                from .adapters import agent_search_oson
                                from .geocode import attach_nearest_branches
                                offers, details = await agent_search_oson(effective_bus, product, use_ai=use_ai, judge=judge,
                                                                          nearby=(area[0], branch['radius_km']) if area else None)
                                if offers and not area:
                                    await attach_nearest_branches(offers, store.stores())
                            elif admin and site == 'arzon' and effective_bus and effective_bus.connected():
                                import os
                                from .adapters import agent_search_arzon
                                from .geocode import attach_nearest_branches
                                # A branch looks across its whole city (2106 is Arzon's "Город Ташкент"); 2114 is one district.
                                region_id = int(os.getenv('ARZON_NEAREST_REGION_ID', '2106') if area
                                                else os.getenv('ARZON_REGION_ID', '2114'))
                                offers, details = await agent_search_arzon(effective_bus, product, region_id=region_id, judge=judge,
                                                                           nearby=(area[0], branch['radius_km']) if area else None)
                                if offers and not area:
                                    await attach_nearest_branches(offers, store.stores())
                            elif area:
                                offers, details = [], {'status': 'error', 'error': 'Branch agent disconnected', 'observed_at': now()}
                            elif admin:
                                offers, details = await admin.search(site, product, use_ai=use_ai)
                            else:
                                offers, details = await browser.search(site, product, use_ai=use_ai)
                            break
                        except VerificationRequired as exc:
                            if admin:
                                log.warning('run=%s product_id=%s site=%s paused for verification: %s', run_id, product['id'], site, exc)
                                store.update_run(run_id, status='waiting_for_human', phase='Waiting for website verification', error=f'{site}: {str(exc)[:500]}')
                                await admin.wait_for_human(site, str(exc))
                                store.update_run(run_id, status='running', phase='Retrying after verification', error=None)
                                continue
                            offers, details = [], {'status':'error','error':str(exc), 'observed_at':now()}
                            break
                        except Exception as exc:
                            offers, details = [], {'status':'error','error':f'{type(exc).__name__}: {str(exc)[:700]}', 'observed_at':now()}
                            break
                    if not details.get('ai_judged') and any(offer.get('review_only') for offer in offers):
                        try:
                            if not judge:
                                raise RuntimeError('AI is switched off for this run')
                            offers = await judge(product, offers)
                        except Exception as exc:
                            log.warning('collection stage=ai_judge skipped: %s', type(exc).__name__)
                            offers = [o for o in offers if o.get('rule_review', True)]
                    if area:
                        from .local_area import mark_local_offers
                        center, agent_name = area
                        mark_local_offers(offers, center, branch['radius_km'], agent_name, known_locations)
                        counts = Counter(offer['location_status'] for offer in offers)
                        log.info('collection stage=radius_filter radius_km=%s offers=%d statuses=%s',
                                 branch['radius_km'], len(offers), dict(counts))
                        lat, lng = center or (None, None)
                        details.update(search_lat=lat, search_lng=lng, search_agent=agent_name,
                                       radius_km=branch['radius_km'])
                    log.info('result run=%s product_id=%s site=%s status=%s offers=%d', run_id, product['id'], site, details.get('status'), len(offers))
                    store.save_result(run_id, product['id'], site, details, offers)
            completed_products += 1
            store.update_run(run_id, completed=completed_products, phase='Product completed')

    waiting_for_agent = False
    try:
        if branch:
            from .agent import PinnedAgentBus
            from .local_area import coordinates

            waiting_for_agent = True
            store.update_run(run_id, status='queued', phase='Waiting for branch agents')
            while True:
                assignments = store.agent_assignments()
                workers = []
                seen = set()
                for ws, info in reversed(list(agent_bus._agents.items())):
                    assignment = assignments.get(info.id)
                    if not assignment or assignment['store_id'] != branch['store_id'] or info.id in seen:
                        continue
                    center = coordinates(assignment['lat'], assignment['lng']) or coordinates(branch['lat'], branch['lng'])
                    if center or branch['radius_km'] is None:
                        workers.append((PinnedAgentBus(agent_bus, ws), (center, info.name)))
                        seen.add(info.id)
                # An agent that cannot ask for the nearest pharmacies would leave its share of products
                # without nearby prices; when a capable one is connected, it takes the run.
                capable = [w for w in workers if getattr(w[0], 'supports_nearest', lambda: False)()]
                if branch['radius_km'] is not None and capable and len(capable) < len(workers):
                    log.info('crawl run=%s using %d of %d branch agents that support nearest', run_id, len(capable), len(workers))
                    workers = capable
                if workers:
                    break
                await asyncio.sleep(2)
            waiting_for_agent = False
            store.update_run(run_id, status='running', phase='Collecting branch prices')
            await asyncio.gather(*[
                collect(None, products[index::len(workers)], bus, area)
                for index, (bus, area) in enumerate(workers[:len(products)])
            ])
        elif admin:
            admin.collecting = True
            n_agents = agent_bus.connected() if agent_bus else 0
            if n_agents > 1:
                # Distribute products across all connected agents in parallel.
                from .agent import PinnedAgentBus
                agent_wss = list(agent_bus._agents.keys())
                n = len(agent_wss)
                chunks = [products[i::n] for i in range(n)]
                pinned = [PinnedAgentBus(agent_bus, ws) for ws in agent_wss]
                log.info('crawl run=%s distributing %d products across %d agents', run_id, len(products), n)
                await asyncio.gather(*[
                    collect(None, chunk=chunk, bus=bus)
                    for chunk, bus in zip(chunks, pinned)
                    if chunk  # skip empty chunks when agents > products
                ])
            else:
                await collect(None)
        else:
            async with BrowserCrawler(agent_bus=agent_bus) as browser:
                await collect(browser)
        log.info('crawl run=%s completed', run_id)
        store.update_run(run_id, status='completed', finished_at=now(), error=None, active_product_id=None, active_site=None, phase='Completed')
    except asyncio.CancelledError:
        if waiting_for_agent and shutdown is not None and shutdown.is_set():
            raise
        log.warning('crawl run=%s cancelled', run_id)
        store.update_run(run_id, status='interrupted', finished_at=now(), error='Crawl cancelled', active_product_id=None, active_site=None, phase='Cancelled')
        raise
    except Exception as exc:
        log.exception('crawl run=%s failed', run_id)
        store.update_run(run_id, status='failed', finished_at=now(), active_product_id=None, active_site=None, phase='Failed', error=f'{type(exc).__name__}: {str(exc)[:700]}')
    finally:
        if admin and not branch:
            admin.collecting = False

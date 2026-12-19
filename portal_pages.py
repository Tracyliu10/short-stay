"""Read-only order pages for the portal's first view."""

from collections import defaultdict
from functools import lru_cache
import json
import sqlite3
import unicodedata

from export_orders import portal_destinations
from portal_store import COLLECTIONS, project


PAGE_SIZE = 50
ORDER_HOMES = ('id', 'address', 'region', 'team', 'operator', 'adminName', 'listingType', '家具家电', '软装')
FILTER_FIELDS = ('address', 'inFrom', 'inTo', 'outFrom', 'outTo', 'type', 'region', 'team', 'cm', 'admin', 'sales')


def search_key(value):
    return ''.join(unicodedata.normalize('NFKC', value or '').lower().split())


@lru_cache(maxsize=2)
def order_index(content):
    state = json.loads(content)
    homes = {row['id']: row for row in state['homes']}
    actual_home = portal_destinations(homes)
    tasks = defaultdict(list)
    first = {}
    by_destination = defaultdict(list)
    destinations = {}
    for task in state['tasks']:
        tasks[task.get('order')].append(task)
    for order in state['orders']:
        listed = homes.get(order.get('property'))
        actual = actual_home(order)
        destinations[order['id']] = actual
        if '取消' in order.get('status', ''):
            continue
        if actual:
            by_destination[actual['id']].append(order)
        if (listed and listed.get('listingType') != '引流房源'
                and order.get('listingType') != '引流房源' and order.get('checkin')):
            previous = first.get(listed['id'])
            if previous is None or (order['checkin'], order['id']) < (previous['checkin'], previous['id']):
                first[listed['id']] = order
    choices = {key: sorted({item[field] for item in rows if item.get(field) and
                            (key not in ('cm', 'admin', 'sales') or
                             not item[field].lstrip().startswith(('示例', '样例', '测试')))})
               for key, field, rows in (
                   ('region', 'region', homes.values()), ('team', 'team', homes.values()),
                   ('cm', 'operator', homes.values()), ('admin', 'adminName', homes.values()),
                   ('sales', 'salesName', state['orders']))}
    return state['orders'], homes, destinations, tasks, first, by_destination, choices


def read_order_page(path, role, query):
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE IF NOT EXISTS portal_state (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, content TEXT NOT NULL)')
        stored = db.execute('SELECT revision, content FROM portal_state WHERE id=1').fetchone()
    revision, content = stored or (0, json.dumps({key: [] for key in COLLECTIONS}))
    orders, homes, destinations, tasks, first, by_destination, options = order_index(content)
    f = {key: query.get(key, [''])[0] for key in FILTER_FIELDS}
    search = search_key(f['address'])
    focused = query.get('focus', [''])[0]

    def matches(order):
        if focused:
            return order['id'] == focused
        home = homes.get(order.get('property'))
        if not home:
            return False
        values = (('type', order.get('platform')), ('region', home.get('region')),
                  ('team', home.get('team') or order.get('team')),
                  ('cm', home.get('operator') or order.get('operator')),
                  ('admin', home.get('adminName') or order.get('adminName')), ('sales', order.get('salesName')))
        if any(f[key] and f[key] != value for key, value in values):
            return False
        checkin, checkout = order.get('checkin', ''), order.get('checkout', '')
        return ((not f['inFrom'] or checkin >= f['inFrom']) and (not f['inTo'] or checkin <= f['inTo'])
                and (not f['outFrom'] or checkout >= f['outFrom']) and (not f['outTo'] or checkout <= f['outTo'])
                and (not search or search in search_key(home.get('address'))
                     or search in search_key(order.get('relocationAddress'))))

    matches_rows = sorted(filter(matches, orders), key=lambda item: item.get('checkin', ''),
                          reverse=query.get('direction', ['desc'])[0] != 'asc')
    total_pages = max(1, (len(matches_rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    number = min(total_pages, max(1, int(query.get('page', ['1'])[0])))
    selected = matches_rows[(number - 1) * PAGE_SIZE:number * PAGE_SIZE]
    required_homes, selected_tasks, first_ids, actual_ids, duplicates = {}, [], {}, {}, []
    thin_orders = []
    for order in selected:
        order_id = order['id']
        actual = destinations[order_id]
        listed = homes.get(order.get('property'))
        if actual:
            actual_ids[order_id] = actual['id']
        for home in (listed, actual):
            if home:
                required_homes[home['id']] = {key: home[key] for key in ORDER_HOMES if key in home}
        order_tasks = tasks.get(order_id, ())
        selected_tasks.extend(order_tasks)
        if listed and listed['id'] in first:
            first_ids[listed['id']] = first[listed['id']]['id']
        if actual and not order_tasks and '取消' not in order.get('status', '') and any(
            other['id'] != order_id and other['checkin'] < order['checkout'] and order['checkin'] < other['checkout']
            for other in by_destination[actual['id']]
        ):
            duplicates.append(order_id)
        thin = dict(order)
        if thin.get('claimDetails'):
            thin['claimDetails'] = {'damage': thin['claimDetails'].get('damage')}
        thin_orders.append(thin)
    view = project({'homes': list(required_homes.values()), 'orders': thin_orders, 'tasks': selected_tasks}, role)
    return dict(view, revision=revision, matched=len(matches_rows), overall=len(orders), number=number, total=total_pages,
                choices=options, firstIds=first_ids, actualIds=actual_ids, duplicates=duplicates)

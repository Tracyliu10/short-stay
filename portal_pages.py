"""Read-only order pages for the portal's first view."""

from collections import defaultdict
from datetime import date, timedelta
from functools import lru_cache
import json
import re
import sqlite3
import unicodedata

from export_orders import (BOARD_ORDER_DATE_FIELDS, board_date_bounds, dispatch_sources, matches_board_dates,
                           matches_order_source, portal_destinations, sales_display_name)
from portal_store import COLLECTIONS, project


PAGE_SIZE = 50
BOARD_PAGE_SIZE = 25
ORDER_HOMES = ('id', 'address', 'region', 'team', 'operator', 'adminName', 'listingType', '家具家电', '软装')
FILTER_FIELDS = ('address', 'bookedFrom', 'bookedTo', 'inFrom', 'inTo', 'outFrom', 'outTo', 'type', 'region', 'team', 'cm', 'admin', 'sales', 'status', 'listingType')


def search_key(value):
    return ''.join(unicodedata.normalize('NFKC', value or '').lower().split())


def phone_key(value):
    return re.sub(r'[^0-9]', '', unicodedata.normalize('NFKC', str(value or '')))


def earliest_long_lease(orders):
    checkout = max((order.get('checkout') or '' for order in orders), default='')
    if checkout:
        try:
            return (date.fromisoformat(checkout) + timedelta(days=1)).isoformat()
        except (ValueError, OverflowError):
            pass
    return ''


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
        actual = actual_home(order)
        destinations[order['id']] = actual
        if '取消' in order.get('status', ''):
            continue
        if actual:
            by_destination[actual['id']].append(order)
        if actual and order.get('checkin'):
            previous = first.get(actual['id'])
            if previous is None or (order['checkin'], order['id']) < (previous['checkin'], previous['id']):
                first[actual['id']] = order
    choices = {key: sorted({item[field] for item in rows if item.get(field) and
                            (key not in ('cm', 'admin', 'sales') or
                             not item[field].lstrip().startswith(('示例', '样例', '测试')))})
               for key, field, rows in (
                   ('region', 'region', homes.values()), ('team', 'team', homes.values()),
                   ('cm', 'operator', homes.values()), ('admin', 'adminName', homes.values()),
                   ('sales', 'salesName', state['orders']))}
    choices['sales'] = sorted({sales_display_name(name) for name in choices['sales']})
    return state['orders'], homes, destinations, tasks, first, by_destination, choices


def read_state_record(path):
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE IF NOT EXISTS portal_state (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, content TEXT NOT NULL)')
        stored = db.execute('SELECT revision, content FROM portal_state WHERE id=1').fetchone()
    return stored or (0, json.dumps({key: [] for key in COLLECTIONS}))


def read_order_page(path, role, query):
    revision, content = read_state_record(path)
    orders, homes, destinations, tasks, first, by_destination, options = order_index(content)
    f = {key: query.get(key, [''])[0] for key in FILTER_FIELDS}
    f['sales'] = sales_display_name(f['sales'])
    search = search_key(f['address'])
    phone_query = unicodedata.normalize('NFKC', f['address']).strip()
    phone_digits = phone_key(phone_query) if re.fullmatch(r'[0-9+().\s-]+', phone_query) else ''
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
                  ('admin', home.get('adminName') or order.get('adminName')), ('sales', sales_display_name(order.get('salesName'))),
                  ('status', order.get('status')),
                  ('listingType', home.get('listingType') or order.get('listingType') or '直租房源'))
        if any(f[key] and f[key] != value for key, value in values):
            return False
        checkin, checkout = order.get('checkin', ''), order.get('checkout', '')
        booked = order.get('booked_at') or ''
        booked_filter = f['bookedFrom'] or f['bookedTo']
        return ((not booked_filter or bool(booked and
                 (not f['bookedFrom'] or booked >= f['bookedFrom']) and
                 (not f['bookedTo'] or booked <= f['bookedTo'])))
                and (not f['inFrom'] or checkin >= f['inFrom']) and (not f['inTo'] or checkin <= f['inTo'])
                and (not f['outFrom'] or checkout >= f['outFrom']) and (not f['outTo'] or checkout <= f['outTo'])
                and (not search or search in search_key(home.get('address'))
                     or search in search_key(order.get('relocationAddress'))
                     or search in search_key(order.get('tenant'))
                     or bool(phone_digits and phone_digits in phone_key(order.get('phone')))))

    sort_field = query.get('sort', ['checkin'])[0]
    if sort_field not in ('booked_at', 'checkin', 'checkout'):
        sort_field = 'checkin'
    ordered_matches = sorted(filter(matches, orders), key=lambda item: item['id'])
    matches_rows = sorted((item for item in ordered_matches if item.get(sort_field)),
                          key=lambda item: item[sort_field], reverse=query.get('direction', ['desc'])[0] != 'asc')
    matches_rows.extend(item for item in ordered_matches if not item.get(sort_field))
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
        if actual and actual['id'] in first:
            first_ids[actual['id']] = first[actual['id']]['id']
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

HOME_FILTERS = {'region':'region', 'team':'team', 'cm':'operator', 'layout':'layout', 'type':'listingType',
                'status':'listingStatus', 'stock':'stock'}
HOME_DEFAULTS = {'listingType':'直租房源', 'listingStatus':'上线'}
HOME_TABLE_FIELDS = {
    'id', 'address', 'region', 'team', 'layout', 'listingType', 'listingStatus', 'stock', 'operator',
    'adminName', 'licence', 'licenceExpiry', '家具家电', '软装', '能源', '网络',
}


@lru_cache(maxsize=2)
def home_index(content):
    homes = json.loads(content)['homes']
    addresses = {home['id']: search_key(home.get('address')) for home in homes}
    options = {
        key: sorted({home.get(field) or HOME_DEFAULTS.get(field, '') for home in homes
                     if key != 'cm' or not (home.get(field) or '').lstrip().startswith(('示例', '样例', '测试'))} - {''})
        for key, field in HOME_FILTERS.items()
    }
    return homes, addresses, options


def read_home_page(path, query, dispatch_statuses=None):
    revision, content = read_state_record(path)
    homes, addresses, options = home_index(content)
    filters = {key: query.get(key, [''])[0] for key in HOME_FILTERS}
    search = search_key(query.get('address', [''])[0])
    start = query.get('expiryFrom', [''])[0]
    end = query.get('expiryTo', [''])[0]

    def matches(home):
        if search and search not in addresses[home['id']]:
            return False
        if any(value and value != (home.get(HOME_FILTERS[key]) or HOME_DEFAULTS.get(HOME_FILTERS[key]))
               for key, value in filters.items()):
            return False
        date = home.get('licenceExpiry') or ''
        return not (start or end) or bool(date and (not start or date >= start) and (not end or date <= end))

    matched = [home for home in homes if matches(home)]
    total = max(1, (len(matched) + PAGE_SIZE - 1) // PAGE_SIZE)
    number = min(total, max(1, int(query.get('page', ['1'])[0])))
    page = matched[(number - 1) * PAGE_SIZE:number * PAGE_SIZE]
    rows = [{key: value for key, value in home.items() if key in HOME_TABLE_FIELDS} for home in page]
    _, _, destinations, tasks, _, by_destination, _ = order_index(content)
    for row in rows:
        if row.get('listingType') != '引流房源':
            row['earliestLongLease'] = earliest_long_lease(by_destination.get(row['id'], ()))
    pending = {row['id']: row for row in rows if row.get('软装') == '待布置'}
    if pending:
        status_rank = {'已接单待布置': 1, '已布置': 2}
        display = {}
        for order_id, order_tasks in tasks.items():
            actual = destinations.get(order_id)
            if not actual or actual['id'] not in pending:
                continue
            for task in order_tasks:
                if task.get('type') != '软装布置':
                    continue
                state = (dispatch_statuses or {}).get(task.get('dispatchId'), task.get('status'))
                if not state or state == '已取消':
                    continue
                label = '已布置' if state == '已完成' else '已接单待布置'
                if status_rank[label] > status_rank.get(display.get(actual['id']), 0):
                    display[actual['id']] = label
        for home_id, label in display.items():
            pending[home_id]['软装'] = label
    return dict(rows=rows, revision=revision, overall=len(homes), matched=len(matched),
                number=number, total=total, choices=options)


def complaint_service_details(complaints, orders, destinations, dispatch_path):
    teams = defaultdict(dict)
    with sqlite3.connect(dispatch_path) as db:
        links = dispatch_sources(db)
        if links:
            for identifier, body in db.execute('SELECT id, body FROM orders ORDER BY id'):
                source = links.get(identifier)
                if not source:
                    continue
                job = json.loads(body)
                team = job.get('team')
                status = job.get('status')
                if not team or status == '已取消':
                    continue
                if job.get('type') in ('软装布置', '直销短租清洁+软装布置'):
                    teams[source]['furnishingTeam'] = team
                if job.get('type') != '软装布置' and status in ('已完成', '待验收'):
                    teams[source]['cleaningTeam'] = team

    stays = defaultdict(list)
    for order in orders:
        actual = destinations.get(order['id'])
        if actual and '取消' not in order.get('status', '') and order.get('checkout'):
            stays[actual['id']].append(order)

    for order in complaints:
        actual = destinations.get(order['id'])
        if not actual or order.get('complaintType') != '后勤':
            continue
        order['furnishingTeam'] = teams[order['id']].get('furnishingTeam', '')
        prior = max(
            (candidate for candidate in stays[actual['id']] if candidate['id'] != order['id']
             and candidate.get('checkin') and candidate['checkin'] < order.get('checkin', '')
             and candidate['checkout'] <= order['checkin']),
            key=lambda candidate: (candidate['checkout'], candidate['checkin'], candidate['id']), default=None,
        )
        if prior:
            order['previousCleaningTeam'] = teams[prior['id']].get('cleaningTeam', '')


def read_panel_view(path, role, module, query, *, dispatch_path=None):
    revision, content = read_state_record(path)
    orders, homes, destinations, tasks, _, _, filter_choices = order_index(content)
    from_date = query.get('from', [''])[0]
    to_date = query.get('to', [''])[0]
    homes_for_view = list(homes.values())
    board_page = None
    sales = sales_display_name(query.get('sales', [''])[0]) if module == 'board' else ''

    source = query.get('orderSource', [''])[0] if module == 'board' else ''
    bounds = board_date_bounds({key: query.get(key, [''])[0]
                                for _, lower, upper in BOARD_ORDER_DATE_FIELDS
                                for key in (lower, upper)}) if module == 'board' else []
    order_filters_active = bool(sales or source or bounds)

    def board_home(order):
        actual = destinations.get(order['id'])
        if actual or (order.get('relocationAddress') or '').strip():
            return actual
        listed = homes.get(order.get('property'))
        if listed and (listed.get('listingType') == '引流房源' or order.get('listingType') == '引流房源'):
            return listed

    if module == 'board' and query.get('page'):
        region = query.get('region', [''])[0]
        team = query.get('team', [''])[0]
        cm = query.get('cm', [''])[0]
        listing_type = query.get('listingType', [''])[0]
        address = search_key(query.get('address', [''])[0])
        sales_homes = {booking_home['id'] for order in orders
                       if order_filters_active and (booking_home := board_home(order)) and '取消' not in order.get('status', '')
                       and (not sales or sales_display_name(order.get('salesName')) == sales)
                       and matches_order_source(order, source) and matches_board_dates(order, bounds)
                       and from_date and to_date and order.get('checkin', '') <= to_date
                       and order.get('checkout', '') >= from_date}
        matched = [
            home for home in homes_for_view
            if (not order_filters_active or home['id'] in sales_homes)
            and (not region or home.get('region') == region)
            and (not team or home.get('team') == team)
            and (not cm or home.get('operator') == cm)
            and (not listing_type or (home.get('listingType') or '直租房源') == listing_type)
            and (not address or address in search_key(home.get('address')))
        ]
        total = max(1, (len(matched) + BOARD_PAGE_SIZE - 1) // BOARD_PAGE_SIZE)
        number = min(total, max(1, int(query['page'][0])))
        start = (number - 1) * BOARD_PAGE_SIZE
        homes_for_view = matched[start:start + BOARD_PAGE_SIZE]
        visible_ids = {home['id'] for home in homes_for_view}
        board_page = dict(number=number, total=total, matched=len(matched), overall=len(homes),
                          regions=filter_choices['region'], cms=filter_choices['cm'])

    if module == 'utility':
        home_fields = {'id', 'address', 'region', 'team', 'listingType', '使用邮箱', '使用电话', '备注'}
        homes_for_view = [{key: value for key, value in home.items()
                           if key in home_fields or key.startswith(('能源', '网络'))}
                          for home in homes_for_view]
        order_fields = {'id', 'property', 'status', 'checkin', 'listingType', 'relocationAddress', 'operator'}
        first_by_property_and_operator = {}
        for order in orders:
            actual = destinations.get(order['id'])
            if not actual or '取消' in order.get('status', ''):
                continue
            key = (actual['id'], order.get('operator') or '')
            previous = first_by_property_and_operator.get(key)
            checkin = order.get('checkin') or ''
            if previous is None or checkin and (not previous.get('checkin') or checkin < previous['checkin']):
                first_by_property_and_operator[key] = order
        chosen = [{key: order[key] for key in order_fields if key in order}
                  for order in first_by_property_and_operator.values()]
        selected_tasks = []
    elif module == 'complaints':
        fields = {'id','property','checkin','checkout','status','salesName','complaintType','complaintDetail','complaintStatus'}
        chosen = []
        for order in orders:
            checkin = order.get('checkin', '')
            if (from_date and checkin < from_date) or (to_date and checkin > to_date):
                continue
            actual = destinations.get(order['id'])
            chosen.append(dict(
                {key: value for key, value in order.items() if key in fields},
                complaintAddress=(actual or {}).get('address') or (order.get('relocationAddress') or '').strip()
                                 or '待匹配实际入住房源',
                complaintCM=order.get('operator') or (actual or {}).get('operator') or '',
            ))
        if dispatch_path is not None:
            complaint_service_details(chosen, orders, destinations, dispatch_path)
        selected_tasks = []
    elif module == 'claims':
        fields = {'id', 'property', 'listingType', 'relocationAddress', 'status', 'checkout', 'operator',
                  'team', 'salesName', 'tenant', 'phone', 'claim', 'claimDetails'}
        chosen = [{key: value for key, value in order.items() if key in fields} for order in orders
                  if order.get('status') in ('已退房', '待定损', '已完结')]
        selected_tasks = []
    else:
        def in_window(order):
            if module == 'board':
                actual = board_home(order)
                return bool(actual and matches_order_source(order, source) and matches_board_dates(order, bounds)
                            and (board_page is None or actual['id'] in visible_ids)
                            and (not sales or ('取消' not in order.get('status', '')
                                 and sales_display_name(order.get('salesName')) == sales))
                            and from_date and to_date and order.get('checkin', '') <= to_date
                            and order.get('checkout', '') >= from_date)
            return bool(from_date and to_date and (from_date <= order.get('booked_at', '') <= to_date or
                        order.get('checkin', '') <= to_date and (
                            order.get('checkout', '') > from_date or
                            order.get('platform') == '直销' and order.get('checkout', '') == from_date)))

        chosen = [order for order in orders if in_window(order)]
        selected_tasks = [task for order in chosen for task in tasks.get(order['id'], ())] if module == 'statistics' else []
    if module != 'utility':
        homes_for_view = [{key: home[key] for key in (*ORDER_HOMES, 'stock') if key in home} for home in homes_for_view]
    safe_orders = []
    for order in chosen:
        thin = dict(order)
        if isinstance(thin.get('claimDetails'), dict):
            thin['claimDetails'] = {key: value for key, value in thin['claimDetails'].items() if key not in ('photos', 'invoice')}
        safe_orders.append(thin)
    response = project({'homes': homes_for_view, 'orders': safe_orders, 'tasks': selected_tasks}, role)
    response.update(revision=revision, overallOrders=len(orders))
    if module == 'board':
        response['boardHomeIds'] = {order['id']: board_home(order)['id'] for order in chosen}
        source_ids = {order['property'] for order in chosen}
        response['boardSourceHomes'] = {
            identifier: {key: homes[identifier][key] for key in ORDER_HOMES if key in homes[identifier]}
            for identifier in source_ids
        }
    if board_page is not None:
        response['boardPage'] = board_page
    if module == 'utility':
        response['operatorOptions'] = sorted({order['operator'] for order in orders if order.get('operator')})
    else:
        response['salesOptions'] = sorted({sales_display_name(order['salesName']) for order in orders if order.get('salesName')})
    if module == 'statistics':
        response['statisticsHomeIds'] = {order['id']: actual['id'] for order in chosen
                                         if (actual := destinations.get(order['id']))}
        response['accountOptions'] = sorted({order['account'] for order in orders if order.get('account')})
    return response

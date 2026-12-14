"""Confirmed match labels and pre-settlement observations, one SQLite file per venue."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from .automation import settlement_revealed
from .board import COLS, ROWS
from .settlement_atlas import check_consensus
from .weapon_marks import MAX_ERROR, MIN_GAP, VARIANT_IDS


SHARDS = {'大众场': 'public', '新贵场': 'upstart', '富豪场': 'tycoon'}
LIVE = {'CLUE_PURCHASE', 'PUBLIC_CLUE', 'CLUE_AUCTION', 'FINAL_AUCTION'}


class Rejected(ValueError):
    pass


def _key(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def match_key(match_id):
    """Use the same opaque key from the first live frame through journal retries."""
    return _key(['match', match_id])


def settlement_ledger(settled):
    """Preserve the identities and individual profits printed on the four-player result."""
    ledger = dict(winner_cost=settled['winner_total_cost'], winner_net=settled['winner_net'],
                  profit=settled['personal_net'], won=settled['won'])
    other_net = settled.get('other_net_by_seat') or {}
    seats = {'1P', '2P', '3P', '4P'}
    if len(other_net) == 3 and other_net.keys() <= seats and all(type(v) is int for v in other_net.values()):
        winner_seat = (seats - other_net.keys()).pop()
        all_net = other_net | {winner_seat: settled['winner_net']}
        if (winner_seat == '1P') == settled['won'] and all_net['1P'] == settled['personal_net']:
            ledger.update(winner_seat=winner_seat, seat_net=all_net)
    return ledger


def _time(value):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo:
            return stamp.astimezone(timezone.utc).isoformat(timespec='milliseconds')
    except (TypeError, ValueError):
        pass
    raise Rejected('invalid_time')


def _positive(value):
    return type(value) is int and value > 0


def _reference(snapshot):
    ref = snapshot.get('ui_reference') or {}
    low, high = ref.get('low'), ref.get('high')
    if (snapshot.get('panel') or snapshot.get('phase') != 'FINAL_AUCTION'
            or not _positive(snapshot.get('seconds_left'))
            or not _positive(low) or not _positive(high) or low > high):
        return None
    return low, high


def _parts(items, box_value, occupied, uncertain=False):
    if uncertain or not isinstance(items, list) or not items or not _positive(occupied) or occupied > 120:
        return None
    if any(not isinstance(i, dict) or not _positive(i.get('value')) or not _positive(i.get('cells'))
           or type(i.get('quality')) is not int or not 1 <= i['quality'] <= 5 for i in items):
        return None
    if sum(i['value'] for i in items) != box_value or sum(i['cells'] for i in items) != occupied:
        return None
    return sorted(({'value': i['value'], 'cells': i['cells'], 'quality': i['quality']} for i in items),
                  key=lambda i: (i['quality'], i['cells'], i['value']))


def reconciled_board_items(board, value):
    """Use the same evidence for selecting the saved frame and admitting item-level labels."""
    rows = board.get('items') or []
    if (not isinstance(rows, list) or not 1 <= len(rows) <= COLS * ROWS
            or board.get('uncertain_cells') or len(rows) != board.get('item_count')):
        return None
    items = []
    occupied = set()
    for row in rows:
        if not isinstance(row, dict):
            return None
        y, x, w, h = (row.get(k) for k in ('row', 'col', 'width', 'height'))
        if (not all(_positive(n) for n in (y, x, w, h)) or x+w-1 > COLS or y+h-1 > ROWS
                or w*h != row.get('cells')):
            return None
        cells = {(r, c) for r in range(y, y+h) for c in range(x, x+w)}
        if occupied & cells:
            return None
        occupied.update(cells)
        match = row.get('visual_match') or {}
        quality = row.get('quality')
        if not isinstance(match, dict) or quality not in ('C', 'B', 'A', 'S', 'Z'):
            return None
        if match.get('source') == 'atlas_consensus':
            if not check_consensus(row, match):
                return None
        elif match.get('source') == 'atlas_variant':
            if (quality != 'S' or match.get('catalog_id') not in VARIANT_IDS
                    or not isinstance(match.get('template_error'), (int,float)) or not 0 <= match['template_error'] <= MAX_ERROR
                    or not isinstance(match.get('template_gap'), (int,float)) or match['template_gap'] < MIN_GAP):
                return None
        elif (match.get('source') != 'visual_embedding'
              or type(match.get('margin')) not in (int, float) or not .25 <= match['margin'] <= 2
              or type(match.get('similarity')) not in (int, float) or not .84 <= match['similarity'] <= 1):
            return None
        items.append({'quality': 'CBASZ'.index(quality) + 1, 'cells': row.get('cells'), 'value': match.get('price')})
    return _parts(items, value, board.get('occupied_cells'))


def _receipted_opening_wallet(path, events, match_id, venue):
    """Reconcile a single first-round purchase with saved independent wallet frames."""
    clicks = [e for e in events if e.get('event') == 'click' and e.get('name') == '购买线索'
              and e.get('sent') is True and (e.get('token') or [])[:3] == [match_id, 1, 'CLUE_PURCHASE']]
    receipts = [e for e in events if e.get('event') == 'clue_result' and e.get('round') == 1
                and e.get('kind') == 'purchase']
    if len(clicks) != 1 or len(receipts) != 1:
        return None
    click, receipt = clicks[0], receipts[0]
    price, slot = receipt.get('price'), receipt.get('slot')
    if (not _positive(price) or type(slot) is not int or slot not in (1, 2, 3)
            or receipt.get('price_source') != 'submitted_and_spend_confirmed'
            or click.get('amount') != price or click['token'][3:6] != ['购买线索', slot, price]
            or _time(click['time']) >= _time(receipt['time'])):
        return None
    before, after, contents = set(), set(), set()
    paid_frames = []
    # Check the lobby OCR contract: lobby_balance is published only after both
    # balance displays agree, and entry_fee only after the card and footer agree.
    lobbies = [e['snapshot'] for e in events if e.get('event') == 'observation'
               and e['snapshot'].get('phase') == 'LOBBY' and _time(e['time']) < _time(click['time'])]
    if not lobbies:
        return None
    lobby = lobbies[-1]
    fee = (lobby.get('venue_fees') or {}).get(venue)
    if (lobby.get('venue') != venue or type(fee) is not int or lobby.get('entry_fee') != fee
            or type(lobby.get('lobby_balance')) is not int):
        return None
    expected_wallet = lobby['lobby_balance'] - fee
    post_close = panel_open = False
    transition_at = None
    public_confirmation = False
    for event in events:
        snapshot = event.get('snapshot') or {}
        if event.get('event') == 'click' and event.get('name') == '关闭已有线索' and event.get('sent') is True:
            post_close = panel_open
        if event.get('event') != 'observation':
            continue
        if snapshot.get('panel'):
            panel_open = True
            continue
        first_after_panel = post_close
        post_close = panel_open = False
        if (event.get('event') != 'observation' or snapshot.get('round') != 1
                or snapshot.get('phase') not in ('CLUE_PURCHASE', 'PUBLIC_CLUE')):
            continue
        spent, wallet = snapshot.get('ui_spent'), snapshot.get('balance')
        if spent is None or wallet is None:
            continue
        if (snapshot.get('venue') != venue or snapshot.get('venue_confirmed') is not True
                or snapshot.get('venue_conflict') is not False or type(wallet) is not int or wallet < 0
                or type(spent) is not int or snapshot.get('spent_this_match') != spent):
            return None
        index = event.get('index')
        if type(index) is not int or event.get('image') != f'{index:04d}.webp':
            return None
        data = (path / event['image']).read_bytes()
        if data[:4] != b'RIFF' or data[8:12] != b'WEBP':
            return None
        stamp = _time(event['time'])
        if index < click['index'] and stamp < _time(click['time']) and spent == 0:
            before.add(wallet)
        elif index > click['index'] and stamp > _time(click['time']) and spent == 0 and wallet == expected_wallet - price and not paid_frames:
            # The wallet can debit before the spending counter refreshes.
            # Require the later spend and receipt frames below before trusting the debit.
            continue
        elif index > click['index'] and stamp > _time(click['time']) and spent == price:
            if snapshot['phase'] == 'CLUE_PURCHASE' and snapshot.get('remaining_purchases') != 0:
                return None
            if first_after_panel and wallet == expected_wallet and paid_frames and transition_at is None:
                # On closing Owned Clues the first animation frame can show the pre-purchase
                # wallet while the spending counter still shows the charge. This requires a
                # confirmed debit before the panel and independent later debit confirmations.
                transition_at = stamp
                continue
            after.add(wallet + price)
            paid_frames.append(stamp)
            contents.add(sha256(data).digest())
            if snapshot['phase'] == 'PUBLIC_CLUE' and (not transition_at or stamp > transition_at):
                public_confirmation = True
        else:
            return None
    if (before == after == {expected_wallet} and len(set(paid_frames)) >= 2 and len(contents) >= 2
            and (transition_at is None or public_confirmation and sum(t > transition_at for t in paid_frames) >= 2)
            and min(paid_frames) <= _time(receipt['time']) <= max(paid_frames)):
        return before.pop()
    return None


def extract_match(match_dir, *, annotated_board=None, include_accounting_only=False):
    """Read a journal only after its own verified, reconciled box-answer has been saved."""
    path = Path(match_dir)
    answer = json.loads((path / 'box-answer.json').read_text(encoding='utf-8-sig'))
    settled = answer['settlement']
    if settled.get('sold') is False:
        raise Rejected('unsold_no_transaction')
    if (answer.get('settlement_status') != 'verified' or not _positive(settled.get('box_value'))
            or not settlement_revealed(settled)):
        raise Rejected('unverified_box')
    match_id = answer.get('match_id')
    if not isinstance(match_id, str) or not match_id:
        raise Rejected('missing_match_id')
    observations = []
    events = []
    with (path / 'events.jsonl').open(encoding='utf-8-sig') as stream:
        for line in stream:
            event = json.loads(line)
            events.append(event)
            if event.get('event') == 'interrupted_match':
                raise Rejected('interrupted_game')
            if event.get('event') == 'observation':
                if event['snapshot'].get('match_id') != match_id:
                    raise Rejected('mixed_match_ids')
                observations.append((event['snapshot'], event['time']))

    first_paid_purchase = next((_time(event['time']) for event in events
                                if event.get('event') == 'click' and event.get('name') == '购买线索'
                                and event.get('sent') is True and _positive(event.get('amount'))
                                and (event.get('token') or [])[:3] == [match_id, 1, 'CLUE_PURCHASE']), None)
    ready, ready_at, last_lobby, previous_ref, first_ref = None, None, None, None, None
    final_snapshot = last_hud = None
    seen_live, seen_final, ended, confirmed_label = False, False, False, False
    lobby_wallet, card_fees = None, {}
    opening_balance, previous_balance = None, None
    zero_wallets = set()
    first_live_venues = set()
    final_venues = set()
    captured = _time(answer['captured_at'])
    for snapshot, stamp in observations:
        phase = snapshot.get('phase')
        if phase in ('MATCH_READY','WAITING_FOR_START'):
            if seen_live:
                raise Rejected('multiple_games')
            if snapshot.get('ready_venue') is not None:
                ready = snapshot.get('ready_venue')
                ready_at = datetime.fromisoformat(_time(stamp))
                last_lobby = None
        elif phase == 'LOBBY' and not ended:
            if seen_live:
                raise Rejected('interrupted_game')
            last_lobby = snapshot.get('venue')
            if type(snapshot.get('lobby_balance')) is int:
                lobby_wallet = snapshot['lobby_balance']
                card_fees = snapshot.get('venue_fees') or {}
        if phase in LIVE:
            if 'venue_confirmed' in snapshot or 'venue_conflict' in snapshot:
                if snapshot.get('venue_conflict') is True:
                    raise Rejected('conflicting_venue')
                if snapshot.get('venue_confirmed') is not True:
                    raise Rejected('missing_confirmed_venue')
            if ended or (seen_final and phase != 'FINAL_AUCTION'):
                raise Rejected('multiple_games')
            if not seen_live:
                # On a successful join the game can briefly show the lobby card again.
                if last_lobby and last_lobby != ready:
                    raise Rejected('conflicting_venue')
                if ready_at and not 0 <= (datetime.fromisoformat(_time(stamp)) - ready_at).total_seconds() <= 80:
                    raise Rejected('stale_ready')
            seen_live = True
            if snapshot.get('venue'):
                first_live_venues.add(snapshot['venue'])
        if (phase == 'CLUE_PURCHASE' and snapshot.get('round') == 1 and snapshot.get('ui_spent') == 0
                and type(snapshot.get('balance')) is int
                and (first_paid_purchase is None or _time(stamp) < first_paid_purchase)):
            balance = snapshot['balance']
            zero_wallets.add(balance)
            if balance == previous_balance and opening_balance is None:
                opening_balance = balance
            previous_balance = balance
        else:
            previous_balance = None
        if phase == 'FINAL_AUCTION':
            seen_final = True
            if snapshot.get('venue'):
                final_venues.add(snapshot['venue'])
            ref = _reference(snapshot)
            if ref:
                final_snapshot = snapshot
            if not first_ref and ref and ref == previous_ref:
                first_ref = (*ref, _time(stamp))
            hud = snapshot.get('hud_final_reading')
            if (first_ref and not ended and not snapshot.get('panel') and snapshot.get('venue') == ready
                    and snapshot.get('venue_confirmed') is True and not snapshot.get('venue_conflict')
                    and isinstance(hud, dict) and hud.get('match_key') == match_key(match_id)
                    and all(_positive(hud.get(k)) for k in ('p10', 'median', 'p90'))
                    and hud['p10'] <= hud['median'] <= hud['p90'] <= 1_000_000_000):
                try:
                    at = _time(hud.get('at'))
                    age = (datetime.fromisoformat(_time(stamp)) - datetime.fromisoformat(at)).total_seconds()
                    if (first_ref[2] <= at < captured and 0 <= age <= 3.5
                            and (last_hud is None or at > last_hud['estimate_at'])):
                        last_hud = dict(estimate=hud['median'], estimate_at=at,
                                        estimate_p10=hud['p10'], estimate_p90=hud['p90'])
                except (Rejected, TypeError, ValueError):
                    pass  # Unusable forecasts never invalidate a verified game result.
            previous_ref = ref
        elif phase == 'SETTLEMENT':
            ended = True
            current = snapshot.get('settlement') or {}
            if settlement_revealed(current):
                if any(current[k] != settled[k] for k in ('box_value', 'winner_net', 'winner_total_cost', 'personal_net')):
                    raise Rejected('conflicting_final_labels')
                confirmed_label = True
        else:
            previous_ref = None
    if not ended or not confirmed_label:
        raise Rejected('missing_settlement_receipt')
    if ready not in SHARDS:
        raise Rejected('missing_confirmed_venue')
    if not final_venues or answer.get('venue') not in SHARDS:
        raise Rejected('missing_final_venue')
    if first_live_venues | final_venues | {answer['venue']} != {ready}:
        raise Rejected('conflicting_venue')
    if len(zero_wallets) > 1:
        raise Rejected('conflicting_opening_wallet')
    if opening_balance is None and len(zero_wallets) == 1:
        opening_balance = _receipted_opening_wallet(path, events, match_id, ready)
    if type(lobby_wallet) is not int or type(opening_balance) is not int:
        raise Rejected('unverified_entry_charge')
    charged = lobby_wallet - opening_balance
    if [v for v in SHARDS if type(card_fees.get(v)) is int and card_fees[v] == charged] != [ready]:
        raise Rejected('entry_charge_mismatch')
    value = settled['box_value']
    row = {'match_id': match_key(match_id), 'venue': ready, 'observed_at': captured,
           'box_value': value, 'source': 'game_journal', 'verified_entry_fee': charged,
           'label_fingerprint': _key([value, settled['winner_total_cost'], settled['winner_net'], settled['personal_net']])}
    native_ids = {event['native_match_id'] for event in events
                  if event.get('event') == 'sidecar_settlement_sync' and event.get('result') == 'matched'
                  and event.get('match_id') == match_id and event.get('venue') == ready
                  and event.get('box_value') == value and isinstance(event.get('native_match_id'), str)
                  and event['native_match_id']}
    if native_ids:
        if native_ids != {'rec_od_' + row['match_id']}:
            raise Rejected('conflicting_native_identity')
        row['native_match_id'] = native_ids.pop()
    ledger = settlement_ledger(settled)
    if first_ref and first_ref[0] > value:
        # The lower bound is guaranteed. Keep the receipt and exact items,
        # but never fit a forecast on an impossible OCR reference.
        first_ref = None
    if last_hud and first_ref:
        ledger.update(last_hud)
    if final_snapshot:
        ledger['character'] = (final_snapshot.get('character') or {}).get('name')
        ledger['clues'] = [{k: clue[k] for k in ('id', 'metric', 'value', 'source') if k in clue}
                           for clue in final_snapshot.get('confirmed_clues', []) if isinstance(clue, dict)
                           and type(clue.get('value')) in (int, float) and isinstance(clue.get('id'), str)][:150]
    try:
        audit = json.loads((path / 'settlement-audit.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        audit = {}
    if (audit.get('match_id') == match_id and audit.get('box_value') == value
            and audit.get('winner_total_cost_reported') == ledger['winner_cost']
            and audit.get('personal_reported_net') == ledger['profit'] and not audit.get('conflicts')):
        ledger['highest_seen'] = audit.get('last_seen_highest_bid_reference_only')
        if audit.get('hammer_price_source') in ('settlement', 'exhausted_own_bid_and_settlement_win',
                                               'transaction_banner', 'confirmed_own_bid_and_cost'):
            ledger['paid'] = audit.get('hammer_price')
            ledger['paid_source'] = audit['hammer_price_source']
        if (audit.get('personal_fees') or {}).get('entry_fee') == charged:
            ledger['personal_fees'] = audit['personal_fees'].get('total')
    row['ledger'] = ledger
    if first_ref:
        low, high, stamp = first_ref
        if stamp >= captured:
            raise Rejected('invalid_chronology')
        row.update(ref_low=low, ref_high=high, ref_at=stamp)
    board = annotated_board if annotated_board is not None else answer.get('board') or {}
    board_rows = board.get('items') or []
    if 0 < len(board_rows) <= 120:
        prices = [m['price'] for item in board_rows if isinstance(item, dict) and (m := item.get('visual_match') or {})
                  and _positive(m.get('price'))]
        ledger.update(observed_item_count=len(board_rows), recognized_item_count=len(prices), recognized_item_total=sum(prices))
        tiles = []
        for item in board_rows:
            geometry = {key:item.get(key) for key in ('row','col','width','height')} if isinstance(item,dict) else {}
            if not geometry or not all(_positive(v) for v in geometry.values()):
                break
            match = item.get('visual_match') or {}
            quality = item.get('quality')
            if quality in ('C','B','A','S','Z'):
                geometry['quality'] = quality
            if _positive(match.get('price')):
                geometry['price'] = match['price']
                if isinstance(match.get('name'),str) and match['name']:
                    geometry['name'] = match['name'][:100]
            tiles.append(geometry)
        if len(tiles) == len(board_rows):
            ledger['items'] = sorted(tiles, key=lambda tile:(tile['row'],tile['col']))
    parts = reconciled_board_items(board, value)
    if parts:
        row.update(exact_items=parts, item_source='reconciled_board')
        ledger['verified_item_count'] = len(parts)
    if not first_ref and not parts and not include_accounting_only:
        raise Rejected('no_confirmed_inputs')
    return row


def _file(root, venue):
    return Path(root) / SHARDS[venue] / 'samples.sqlite3'


def quarantined_ids(root, venue) -> set[str]:
    """Read revoked canonical sample IDs. A missing registry is valid only before the first fit."""
    shard = _file(root, venue)
    registry = Path(root)/'identity-index.sqlite3'
    if not registry.exists():
        if shard.exists() or shard.with_name('model.json').exists():
            raise sqlite3.DatabaseError('分场数据已有记录，撤销索引缺失')
        return set()
    with closing(sqlite3.connect(registry.resolve().as_uri()+'?mode=ro', uri=True, timeout=.15)) as connection:
        revoked = connection.execute(
            'SELECT DISTINCT canonical FROM aliases WHERE venue=? AND blocked=1', (venue,)
        ).fetchall()
        if (not revoked and shard.exists()
                and not connection.execute('SELECT 1 FROM aliases WHERE venue=? LIMIT 1', (venue,)).fetchone()):
            raise sqlite3.DatabaseError('分场数据已有记录，撤销索引不完整')
    if any(not isinstance(key, str) or not key for key, in revoked):
        raise sqlite3.DatabaseError('撤销标识无效')
    return {key for key, in revoked}


def _database(connection):
    connection.execute('''CREATE TABLE IF NOT EXISTS samples (
        match_id TEXT PRIMARY KEY, label TEXT, stamp TEXT, item_digest TEXT, data TEXT NOT NULL)''')
    connection.execute('CREATE INDEX IF NOT EXISTS by_label ON samples(label,stamp)')
    # Older databases treated identical contents as a single game.
    connection.execute('DROP INDEX IF EXISTS by_items')


def store_sample(root, row):
    """Idempotent import; combine complementary evidence without counting a match twice."""
    row = dict(row)
    venue = row['venue']
    file = _file(root, venue)
    match_id = row['match_id']
    if not isinstance(match_id, str) or not match_id or not _positive(row.get('box_value')):
        raise Rejected('invalid_row')
    if 'ref_low' in row or 'ref_high' in row:
        if (not _positive(row.get('ref_low')) or not _positive(row.get('ref_high'))
                or row['ref_low'] > min(row['ref_high'], row['box_value'])
                or _time(row.get('ref_at')) >= _time(row.get('observed_at'))):
            raise Rejected('invalid_reference')
    parts = row.get('exact_items')
    if parts:
        parts = _parts(parts, row['box_value'], sum(i['cells'] for i in parts))
        if not parts:
            raise Rejected('invalid_items')
        row['exact_items'] = parts
    label = row.get('label_fingerprint')
    registry = Path(root)/'identity-index.sqlite3'
    known_registry = registry.exists()
    if not known_registry and any(_file(root,v).exists() or _file(root,v).with_name('model.json').exists()
                                  for v in SHARDS):
        raise sqlite3.DatabaseError('已有分场数据的撤销索引不能自动重置')
    file.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(file, timeout=8)) as connection, connection:
        connection.execute('ATTACH DATABASE ? AS registry', (str(registry),))
        connection.execute('BEGIN IMMEDIATE')
        _database(connection)
        # The shared index holds opaque identity hashes only. Auction features
        # and labels are always kept in the venue-specific database.
        if not known_registry:
            connection.execute('''CREATE TABLE IF NOT EXISTS registry.aliases (
                alias TEXT, venue TEXT, canonical TEXT, blocked INTEGER NOT NULL,
                PRIMARY KEY(alias,venue,canonical))''')
        connection.execute('CREATE INDEX IF NOT EXISTS registry.by_venue_blocked ON aliases(venue,blocked,canonical)')
        alias = 'match:' + match_id
        owners = connection.execute('''SELECT DISTINCT venue,canonical,blocked FROM registry.aliases
            WHERE alias=? AND (canonical=? OR blocked=1)''', (alias, match_id)).fetchall()
        blocked = any(v != venue or seen for v, _, seen in owners)
        if blocked:
            for owner, canonical, _ in owners:
                connection.execute('UPDATE registry.aliases SET blocked=1 WHERE venue=? AND canonical=?',
                                   (owner, canonical))
            connection.execute('INSERT OR REPLACE INTO registry.aliases VALUES (?,?,?,1)',
                               (alias,venue,match_id))
            return 'quarantined'
        found = connection.execute('SELECT data FROM samples WHERE match_id=?', (match_id,)).fetchone()
        if found:
            old = json.loads(found[0])
            if (old['box_value'] != row['box_value']
                    or (old.get('label_fingerprint') and label and old['label_fingerprint'] != label)
                    or (parts and old.get('exact_items') and parts != old['exact_items'])):
                connection.execute('UPDATE registry.aliases SET blocked=1 WHERE venue=? AND canonical=?',
                                   (venue, old['match_id']))
                connection.execute('INSERT OR REPLACE INTO registry.aliases VALUES (?,?,?,1)',
                                   (alias,venue,match_id))
                return 'quarantined'
            new_ref = not old.get('ref_low') and bool(row.get('ref_low'))
            new_items = not old.get('exact_items') and bool(parts)
            new_link = not old.get('native_match_id') and row.get('native_match_id')
            old_ledger = old.get('ledger') or {}
            details = row.get('ledger') or {}
            extra = {k:v for k,v in details.items() if v is not None and old_ledger.get(k) is None}
            if not new_ref and not new_items and not new_link and not extra:
                connection.execute('INSERT OR IGNORE INTO registry.aliases VALUES (?,?,?,0)',
                                   (alias,venue,match_id))
                return 'duplicate'
            incoming = row
            row = old.copy()
            if new_link:
                row['native_match_id'] = new_link
            if extra:
                row['ledger'] = old_ledger | extra
            if new_items and details.get('verified_item_count'):
                for name in ('items', 'verified_item_count', 'observed_item_count',
                             'recognized_item_count', 'recognized_item_total'):
                    if name in details:
                        row.setdefault('ledger', {})[name] = details[name]
            if new_ref:
                for key in ('ref_low', 'ref_high', 'ref_at', 'observed_at', 'label_fingerprint'):
                    row[key] = incoming[key]
            if new_items:
                for key in ('exact_items', 'item_source', 'item_ids'):
                    if key in incoming:
                        row[key] = incoming[key]
        connection.execute('''INSERT INTO samples VALUES(?,?,?,?,?) ON CONFLICT(match_id) DO UPDATE SET
                           label=excluded.label,stamp=excluded.stamp,item_digest=excluded.item_digest,data=excluded.data''',
                           (row['match_id'], row.get('label_fingerprint'), row.get('observed_at'),
                            _key(row['exact_items']) if row.get('exact_items') else None,
                            json.dumps(row, ensure_ascii=False, separators=(',', ':'))))
        connection.execute('INSERT OR IGNORE INTO registry.aliases VALUES (?,?,?,0)',
                           (alias,venue,match_id))
    return 'inserted'


def import_match(root, match_dir):
    try:
        row = extract_match(match_dir, include_accounting_only=True)
        if not row.get('ref_at') and not row.get('exact_items'):
            return row['venue'], 'accounting_only'
        return row['venue'], store_sample(root, row)
    except (Rejected, ValueError, OSError, KeyError, TypeError, sqlite3.Error) as e:
        return None, str(e) if isinstance(e, Rejected) else 'unreadable_match'


def _read(root, venue, field):
    path = _file(root, venue)
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        registry = Path(root)/'identity-index.sqlite3'
        connection.execute('ATTACH DATABASE ? AS registry', (registry.resolve().as_uri()+'?mode=ro',))
        query = '''SELECT data FROM samples WHERE match_id IN
            (SELECT canonical FROM registry.aliases WHERE venue=? AND blocked=0)
            AND match_id NOT IN (SELECT canonical FROM registry.aliases WHERE venue=? AND blocked=1)
            ORDER BY stamp,match_id'''
        return [row for (raw,) in connection.execute(query, (venue,venue))
                if (row := json.loads(raw)).get('venue') == venue and row.get(field)]


def read_samples(root, venue):
    return [row for row in _read(root, venue, 'ref_low')
            if _positive(row.get('box_value')) and _positive(row['ref_low']) and row['ref_low'] <= row['box_value']]


def read_item_samples(root, venue):
    return _read(root, venue, 'exact_items')

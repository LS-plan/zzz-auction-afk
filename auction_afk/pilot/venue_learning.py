"""只转交本局已核对的收支，分场拟合与逐件识别由预测器负责。"""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .bridge import PilotBridge, compatible, local_windows_session
from .settings import ENTRY_FEES
from .venue_model import VENUES
from .venue_samples import _key, match_key, settlement_ledger

_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='auction-receipt')


def evidence_key(snapshot: dict) -> tuple | None:
    if snapshot.get('panel'):
        return None
    phase = snapshot.get('phase')
    if (phase == 'CLUE_PURCHASE' and snapshot.get('round') == 1 and snapshot.get('ui_spent') == 0
            and type(snapshot.get('balance')) is int):
        return snapshot['match_id'], phase, snapshot['balance']
    if phase == 'FINAL_AUCTION' and (snapshot.get('seconds_left') or 0) > 0:
        reference = snapshot.get('ui_reference') or {}
        low, high = reference.get('low'), reference.get('high')
        if type(low) is int and type(high) is int and 0 < low <= high:
            return snapshot['match_id'], phase, low, high
    return None


def send_training_receipt(row: dict, *, client: PilotBridge | None = None) -> bool:
    """仅发送本局结构化账目，未明确完成身份关联时保留待同步标记。"""
    if not row.get('ledger') and not row.get('ref_at'):
        return False
    client = client or PilotBridge()
    session = local_windows_session()
    health = client._get_json(f'{client.base_url}/api/bridge/health')
    if not compatible(health, session):
        return False
    venue = VENUES[row['venue']][1]
    payload = dict(match_id=row['match_id'], label=row['label_fingerprint'], venue=venue,
                   entry_fee=row['verified_entry_fee'], box_value=row['box_value'], settled_at=row['observed_at'],
                   ledger=row.get('ledger'))
    if row.get('ref_at'):
        payload.update(ref_low=row['ref_low'], ref_high=row['ref_high'], ref_at=row['ref_at'])
    native = row.get('native_match_id')
    if row.get('native_only') or (native and native != 'rec_od_' + row['match_id']):
        return False
    payload['identity_protocol'] = 2
    if native:
        payload['native_match_id'] = native
    if ((payload.get('ledger') or {}).get('paid_source') == 'confirmed_own_bid_and_cost'
            and not health.get('native_sale_receipts')):
        return False
    result = client._post_json(f'{client.base_url}/api/ledger/venues108/verified?session={session}', payload, timeout_sec=3.5)
    if not isinstance(result, dict) or result.get('ok') is not True or result.get('venue') != venue or result.get('link_pending') is not False:
        return False
    return result.get('match_id') == row['match_id'] and result.get('link_status') == 'linked'



def profile_id(directory: Path) -> str:
    path = directory / 'pilot-profile'
    if not path.is_file():
        directory.mkdir(parents=True, exist_ok=True)
        path.write_text(uuid4().hex, encoding='ascii')
    return path.read_text(encoding='ascii').strip()


def retry(directory: Path) -> None:
    for target in directory.glob('*/pilot-receipt.pending'):
        try:
            if send_training_receipt(json.loads(target.read_bytes())):
                target.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError, TypeError):
            continue


def queue_receipt(directory: Path, snapshot: dict, audit: dict, native: str, profile: str) -> None:
    settled = snapshot.get('settlement') or {}
    key = match_key(snapshot['match_id'])
    venue = snapshot.get('venue')
    fee = (audit.get('personal_fees') or {}).get('entry_fee')
    if (not profile or not snapshot.get('venue_confirmed') or snapshot.get('venue_conflict')
            or venue not in VENUES or type(fee) is not int or fee != ENTRY_FEES[venue]
            or native != 'rec_od_' + key or audit.get('match_id') != snapshot['match_id']
            or audit.get('status') != 'verified' or audit.get('conflicts')
            or settled.get('sold') is False or type(settled.get('won')) is not bool
            or audit.get('won') is not settled['won']
            or any(type(settled.get(k)) is not int or settled[k] != audit.get(field) for k, field in (
                ('box_value', 'box_value'), ('winner_total_cost', 'winner_total_cost_reported'),
                ('winner_net', 'winner_net_reported'), ('personal_net', 'personal_reported_net')))):
        return
    ledger = settlement_ledger(settled)
    if 'seat_net' not in ledger or settled['box_value'] != ledger['winner_cost'] + ledger['winner_net']:
        return
    ledger['profile'] = profile
    if audit.get('hammer_price_source') in {'settlement', 'transaction_banner', 'exhausted_own_bid_and_settlement_win', 'confirmed_own_bid_and_cost'}:
        if audit['hammer_price_source'] == 'confirmed_own_bid_and_cost':
            ledger['highest_seen'] = audit.get('last_seen_highest_bid_reference_only')
        ledger.update(paid=audit['hammer_price'], paid_source=audit['hammer_price_source'],
                      personal_fees=audit['personal_fees']['total'])
    row = dict(match_id=key, native_match_id=native, venue=venue, verified_entry_fee=fee,
               box_value=settled['box_value'], ledger=ledger, observed_at=datetime.now(timezone.utc).isoformat(),
               label_fingerprint=_key([settled['box_value'], ledger['winner_cost'], ledger['winner_net'], ledger['profit']]))
    target = directory / 'pilot-receipt.pending'
    tmp = target.with_suffix('.tmp')
    tmp.write_text(json.dumps(row), encoding='utf8')
    tmp.replace(target)
    _worker.submit(retry, directory.parent)

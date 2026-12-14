"""Apply the model for the confirmed match and update it from a verified settlement."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock
from typing import Callable

from .advice import public_hud_final, usable_cap
from .bridge import PilotBridge, compatible, local_windows_session
from .venue_model import VENUES, predict_venue, train_venue
from .venue_samples import extract_match, import_match, read_item_samples, read_samples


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


def current_prediction(root: Path, snapshot: dict) -> dict | None:
    if (snapshot.get('phase') != 'FINAL_AUCTION' or snapshot.get('panel')
            or snapshot.get('venue_confirmed') is not True or snapshot.get('venue_conflict')):
        return None
    reference = snapshot.get('ui_reference') or {}
    low, high = reference.get('low'), reference.get('high')
    if type(low) is not int or type(high) is not int or not 0 < low <= high:
        return None
    return predict_venue(root, snapshot['venue'], low, high)


def prediction_cap(snapshot: dict, prediction: dict | None) -> int | None:
    if (public_hud_final(snapshot) or not prediction or prediction.get('status') != 'active'
            or prediction.get('venue') != snapshot.get('venue') or not snapshot.get('venue_confirmed')
            or snapshot.get('venue_conflict')):
        return None
    estimate = prediction.get('conservative_value')
    if (type(estimate) is not int or estimate <= 0
            or type(snapshot.get('spent_this_match')) is not int or type(snapshot.get('balance')) is not int):
        return None
    return max(0, usable_cap(snapshot, estimate))


def review_prediction(snapshot: dict, advice: dict, prediction: dict | None) -> dict:
    model_cap = prediction_cap(snapshot, prediction)
    if advice.get('action') != 'BID_FINAL' or (prediction or {}).get('status') != 'active' or public_hud_final(snapshot):
        return advice
    if model_cap is None or type(advice.get('max_amount')) is not int:
        return advice | {'action': 'WAIT', 'amount': None, 'max_amount': None, 'reason': '本局分场模型或报价上限未确认。'}
    cap = min(advice['max_amount'], model_cap)
    reason = f"{prediction['venue']}模型保守估值 {prediction['conservative_value']:,}，扣除已付费用与预留后，本次上限 {cap:,}。"
    if type(advice.get('amount')) is not int or advice['amount'] > cap:
        return dict(advice, action='WAIT', amount=None, max_amount=cap, reason=reason)
    return dict(advice, max_amount=cap, reason=f"{advice['reason']}　{reason}")


# Consecutive settlements from all instances are rare. A single worker preserves
# their order and keeps fitting off the time-limited screenshot/input loop.
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='auction-training')
_guard = Lock()
_pending: set[tuple[Path, Path]] = set()
_refresh: set[tuple[Path, Path]] = set()
_receipt = 'venue-training.pending'
_predictor_receipt = 'predictor-training.pending'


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


def resume_training(root: Path, matches: Path, settings: dict, report: Callable[[str], None]) -> None:
    pending = {receipt.parent for receipt in matches.glob(f'*/{_receipt}')}
    if settings.get('independent_hud'):
        pending.update(receipt.parent for receipt in matches.glob(f'*/{_predictor_receipt}'))
    for match_dir in sorted(pending):
        update_after_match(root, match_dir, settings, report)


def update_after_match(root: Path, match_dir: Path, settings: dict, report: Callable[[str], None],
                       *, refresh_receipt=False) -> None:
    key = root, match_dir
    receipt = match_dir / _receipt
    with _guard:
        if key in _pending:
            if refresh_receipt:
                _refresh.add(key)
            return
        try:
            receipt.touch()
        except OSError as exc:
            report(f'无法保存待训练标记（{exc}）。')
            return
        _pending.add(key)

    def update():
        try:
            venue, status = import_match(root, match_dir)
            if status == 'unreadable_match':
                report('暂时无法读取本局训练数据，下次启动时重试。')
                return
            if not venue or status not in ('inserted', 'duplicate', 'enriched', 'quarantined', 'accounting_only'):
                report(f'结算未纳入分场训练（{status}）。')
                receipt.unlink(missing_ok=True)
                return
            if status != 'quarantined' and settings.get('independent_hud'):
                external = match_dir / _predictor_receipt
                try:
                    row = extract_match(match_dir, include_accounting_only=True)
                    external.touch()
                    if send_training_receipt(row):
                        external.unlink(missing_ok=True)
                        report(f'{venue}结算样本已同步独立预测器。' if row.get('ref_at')
                               else f'{venue}结算已同步到独立预测器账本。')
                    else:
                        report('独立预测器未确认结算，下次启动重试。')
                except (OSError, ValueError) as exc:
                    report(f'独立预测器样本暂未同步（{type(exc).__name__}），本地分场统计继续。')
            if status == 'accounting_only':
                receipt.unlink(missing_ok=True)
                return
            targets = VENUES if status == 'quarantined' else (venue,)
            for target in targets:
                samples = read_samples(root, target)
                items = read_item_samples(root, target)
                if not samples and not items and not (root / VENUES[target][0] / 'model.json').is_file():
                    continue
                model = train_venue(root, target, samples, items, upstream_root=settings.get('predictor_source') or None,
                                    upstream_python=settings.get('predictor_python') or None)
                report(f"{target}模型已核对，箱值样本 {model['sample_count']} 局。")
            receipt.unlink(missing_ok=True)
        except Exception as exc:
            report(f'分场训练未完成（{type(exc).__name__}：{exc}）。')
        finally:
            with _guard:
                _pending.discard(key)
                retry = key in _refresh
                _refresh.discard(key)
            if retry:
                update_after_match(root, match_dir, settings, report)
    _worker.submit(update)

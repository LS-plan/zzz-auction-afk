"""Train on verified, pre-settlement examples from a single venue; predict from a local artifact."""
from datetime import datetime, timezone
from contextlib import contextmanager
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
from tempfile import NamedTemporaryFile

from .venue_samples import quarantined_ids


VENUES = {'大众场': ('public', 'dazhong'), '新贵场': ('upstart', 'xingui'), '富豪场': ('tycoon', 'fuhao')}
SCHEMA = 1


def _utc(value):
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return instant.astimezone(timezone.utc) if instant.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _digest(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _quarantined_keys(root, venue):
    return {_digest(match_id) for match_id in quarantined_ids(root, venue)}


def _revoked(inputs, excluded):
    return not (excluded.isdisjoint(inputs['reference']) and excluded.isdisjoint(inputs['inventory']))


def _upstream_fingerprint(source):
    if not source:
        return None
    files = ('src/zzz_auction/__init__.py', 'src/zzz_auction/models.py', 'src/zzz_auction/catalog.py',
             'src/zzz_auction/calibration.py', 'data/bidking_collectibles.json')
    try:
        return _digest([(name, sha256((Path(source) / name).read_bytes()).hexdigest()) for name in files])
    except OSError:
        return None


@contextmanager
def _publish_lock(directory):
    # Lock only the short compare-and-replace section. The OS releases it after a crash.
    with (directory / 'model.lock').open('a+b') as stream:
        if not stream.tell():
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)


def _positive(value):
    return type(value) is int and 0 < value <= 2_147_483_647


def _reference(low, high):
    return type(low) is int and _positive(high) and 0 <= low <= high


def _validate(rows, venue, item_only=False):
    seen = set()
    for row in rows:
        key = row.get('match_id')
        if (row.get('venue') != venue or not isinstance(key, str) or not key or key in seen
                or not _positive(row.get('box_value'))):
            raise ValueError('训练记录的场次、编号、唯一性或结算真值不符')
        seen.add(key)
        if item_only:
            if not (row.get('item_ids') or row.get('exact_items')):
                raise ValueError('逐件训练缺完整物品清单')
        elif (not _utc(row.get('observed_at')) or not _reference(row.get('ref_low'), row.get('ref_high'))
              or row['ref_low'] > row['box_value']):
            raise ValueError('终拍时序或参考区间异常')


def _item_prior(rows, venue, root, python):
    if not rows:
        return None
    if not root:
        raise ValueError('逐件训练需要本机 Secrtect 源码目录')
    source = Path(root).resolve()
    if not (source / 'src/zzz_auction/calibration.py').is_file():
        raise ValueError('Secrtect 源码目录缺少 calibration.py')
    executable = python or source / '.venv/Scripts/python.exe'
    if not Path(executable).is_file() and not python:
        executable = sys.executable
    selected = [{k: r[k] for k in ('match_id', 'box_value', 'item_ids', 'exact_items') if k in r} for r in rows]
    payload = json.dumps({'venue': VENUES[venue][1], 'rows': selected})
    worker = Path(__file__).with_name('secrtect_fit.py')
    result = subprocess.run([str(executable), '-I', '-B', '-X', 'utf8', str(worker), str(source)],
                            input=payload, capture_output=True, text=True, encoding='utf-8', timeout=300,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        detail = result.stderr.strip().splitlines()
        raise ValueError('Secrtect 逐件训练未完成：' + (detail[-1][:180] if detail else '无结果'))
    return json.loads(result.stdout)


def _center(low, high):
    return (low + high) / 2


def _linear(rows, prior):
    if not rows:
        return None
    xs = [math.log(_center(r['ref_low'],r['ref_high'])) for r in rows]
    ys = [math.log(r['box_value']) for r in rows]
    x_mean, y_mean = statistics.fmean(xs), statistics.fmean(ys)
    # With few games, stabilize the slope towards proportionality. A verified
    # item prior contributes at most one game's weight on the log-value scale.
    var = sum((x-x_mean)**2 for x in xs)
    cov = sum((x-x_mean)*(y-y_mean) for x, y in zip(xs, ys))
    slope = min(2.0, max(0.0, (cov + 1) / (var + 1)))
    anchor = (len(xs)*y_mean + math.log(prior['mean_box']))/(len(xs)+1) if prior else y_mean
    intercept = anchor - slope*x_mean
    errors = sorted(y - intercept - slope*x for x, y in zip(xs, ys))
    # A lower empirical order statistic backs the optional price cap.
    lower_log_error = min(0.0, errors[max(0, math.floor(.20*(len(errors)+1))-1)])
    return dict(intercept=intercept, slope=slope, lower_log_error=lower_log_error)


def _forecast(linear, low, high):
    central = math.exp(linear['intercept'] + linear['slope']*math.log(_center(low, high)))
    # The log fit and exp can put an integral cap just below a bid boundary.
    raw_cap = central * math.exp(linear['lower_log_error'])
    upper = math.ceil(raw_cap)
    cap = upper if math.isclose(raw_cap, upper, rel_tol=1e-14) else math.floor(raw_cap)
    return max(1, low, round(central)), max(1, low, cap)


def _validate_predictions(rows, train_rows, linear):
    if not rows or not train_rows:
        return {'count': 0, 'passed': False}
    estimates = [_forecast(linear, r['ref_low'], r['ref_high']) for r in rows]
    actual = [r['box_value'] for r in rows]
    midpoint = [_center(r['ref_low'],r['ref_high']) for r in rows]
    median = statistics.median(r['box_value'] for r in train_rows)
    mae = statistics.fmean(abs(p[0]-v) for p,v in zip(estimates,actual))
    mid_mae = statistics.fmean(abs(p-v) for p,v in zip(midpoint,actual))
    median_mae = statistics.fmean(abs(median-v) for v in actual)
    over = sum(p[1] > v for p,v in zip(estimates,actual))
    # Promotion is intentionally separate from fitting. Poorer predictors remain visible for evaluation.
    passed = (len(train_rows) >= 8 and len(rows) >= 5 and mae < min(mid_mae, median_mae) and over/len(rows) <= .25)
    return {'count': len(rows), 'mae': round(mae), 'median_abs_error': round(statistics.median(
        abs(p[0]-v) for p,v in zip(estimates,actual))), 'midpoint_mae': round(mid_mae),
            'training_median_baseline_mae': round(median_mae), 'cap_exceeded_truth': over, 'passed': passed}


def train_venue(base_dir, venue, rows, item_rows, *, upstream_root=None, upstream_python=None):
    """Publish atomically only after both evaluation and training succeed."""
    if venue not in VENUES:
        raise ValueError('未知场次')
    _validate(rows, venue)
    _validate(item_rows, venue, item_only=True)
    rows = sorted(rows, key=lambda r: (_utc(r['observed_at']), r['match_id']))
    item_rows = sorted(item_rows, key=lambda r: r['match_id'])
    directory = Path(base_dir) / VENUES[venue][0]
    path = directory / 'model.json'
    item_fields = ('match_id', 'observed_at', 'box_value', 'item_ids', 'exact_items')
    ref_fields = ('match_id', 'observed_at', 'box_value', 'ref_low','ref_high')
    old = _read_model(path, venue)
    upstream_id = _upstream_fingerprint(upstream_root) if item_rows else None
    if item_rows and upstream_id is None and old:
        # A portable installed model remains valid when its optional training checkout is offline.
        upstream_id = old.get('upstream_sha256')
    implementation_id = _digest([sha256(Path(__file__).read_bytes()).hexdigest(),
                                 sha256(Path(__file__).with_name('secrtect_fit.py').read_bytes()).hexdigest()])
    model_id = _digest([SCHEMA, venue, implementation_id, upstream_id, [{k:r[k] for k in ref_fields} for r in rows],
                        [{k:r.get(k) for k in item_fields} for r in item_rows]])
    keys = {name: sorted(_digest(r['match_id']) for r in data)
            for name, data in [('reference', rows), ('inventory', item_rows)]}
    excluded = _quarantined_keys(base_dir, venue)
    if _revoked(keys, excluded):
        raise ValueError('快照包含已隔离的对局，请重新读取数据库')
    if old and old.get('model_id') == model_id:
        return old
    if old and any(set(old['inputs'][name]).difference(keys[name], excluded) for name in keys):
        raise ValueError('训练快照缺少模型已纳入的对局，保留现有模型，请重新读取同场数据库')
    cutoff = None
    if len(rows) > 1:
        last_count = min(len(rows)-1, max(1, math.ceil(len(rows)*.25)))
        cutoff = _utc(rows[-last_count]['observed_at'])
    training = [r for r in rows if cutoff and _utc(r['observed_at']) < cutoff]
    held = rows[len(training):] if cutoff else []
    held_ids = {r['match_id'] for r in held}
    past_items = [r for r in item_rows if r['match_id'] not in held_ids and cutoff
                  and (t := _utc(r.get('observed_at'))) is not None and t < cutoff]
    previous_priors = {}
    compatible = old if (old and old.get('upstream_sha256') == upstream_id
                         and old.get('implementation_sha256') == implementation_id) else {}
    if compatible:
        if compatible.get('inventory_fingerprint') and compatible.get('item_prior'):
            previous_priors[compatible['inventory_fingerprint']] = compatible['item_prior']
        if compatible.get('validation_prior'):
            cached = compatible['validation_prior']
            previous_priors.setdefault(cached['fingerprint'], {'mean_box': cached['mean_box']})
    def fingerprint(items):
        return _digest([{k: row.get(k) for k in item_fields} for row in items])
    inventory_fingerprint = fingerprint(item_rows)
    # Only reuse complete parameters for the deployed prior, not a validation-only summary.
    prior = compatible.get('item_prior') if compatible.get('inventory_fingerprint') == inventory_fingerprint else None
    if not prior:
        prior = _item_prior(item_rows, venue, upstream_root, upstream_python)
    past_fingerprint = fingerprint(past_items)
    calibration_prior = prior if past_fingerprint == inventory_fingerprint else previous_priors.get(past_fingerprint)
    if not calibration_prior:
        calibration_prior = _item_prior(past_items, venue, upstream_root, upstream_python)
    linear = _linear(rows, prior)
    validation = _validate_predictions(held, training, _linear(training, calibration_prior))
    validation.update({'train_count': len(training), 'item_train_count': len(past_items),
                       'cutoff_utc': cutoff.isoformat() if cutoff else None,
                       'strategy': 'chronological_holdout'})
    # If only the deployment fit has item data, that variant was not validated.
    validated_family = bool(prior) == bool(calibration_prior)
    model = {'schema': SCHEMA, 'venue': venue, 'model_id': model_id, 'sample_count': len(rows),
             'item_match_count': len(item_rows), 'item_prior': prior, 'linear': linear, 'validation': validation,
             'upstream_sha256': upstream_id, 'implementation_sha256': implementation_id,
             'inventory_fingerprint': inventory_fingerprint,
             'validation_prior': {'fingerprint': past_fingerprint, 'mean_box': calibration_prior['mean_box']}
                                 if calibration_prior else None,
             'status': 'active' if validation['passed'] and validated_family else 'shadow',
             'trained_at': datetime.now(timezone.utc).isoformat(), 'inputs': keys}
    model['artifact_sha256'] = _digest(model)
    directory.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile('w', dir=directory, prefix='model-', suffix='.tmp', delete=False, encoding='utf-8') as tmp:
        temp_path = Path(tmp.name)
        try:
            json.dump(model, tmp, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2)
        except BaseException:
            tmp.close()
            temp_path.unlink(missing_ok=True)
            raise
    try:
        with _publish_lock(directory):
            current = _read_model(path, venue)
            if _revoked(keys, _quarantined_keys(base_dir, venue)):
                raise ValueError('训练期间对局进入隔离，请重新读取数据库')
            if current and current['model_id'] == model_id:
                return current
            if (current or {}).get('model_id') != (old or {}).get('model_id'):
                raise ValueError('同场模型在训练期间已更新，请重新读取数据后重试')
            temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)
    return model


def _read_model(path, venue):
    try:
        model = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(model, dict) and model.get('schema') == SCHEMA and model.get('venue') == venue:
            checksum = model.pop('artifact_sha256', None)
            if checksum and checksum == _digest(model):
                model['artifact_sha256'] = checksum
                return model
    except (OSError, ValueError, RecursionError):
        pass
    return None


def predict_venue(base_dir, venue, ref_low, ref_high):
    """Prediction never accesses another venue, the game service, or training dependencies."""
    if venue not in VENUES or not _reference(ref_low, ref_high):
        return None
    model = _read_model(Path(base_dir) / VENUES[venue][0] / 'model.json', venue)
    if not model or model.get('status') not in ('active','shadow') or not model.get('linear'):
        return None
    try:
        predicted, conservative = _forecast(model['linear'], ref_low, ref_high)
        if not (_positive(conservative) and _positive(predicted) and conservative <= predicted):
            return None
        if _revoked(model['inputs'], _quarantined_keys(base_dir, venue)):
            return None
        return {k:model[k] for k in ('venue','status','sample_count','item_match_count','model_id')} | {
            'predicted_value': predicted, 'conservative_value': conservative}
    except (ValueError, TypeError, KeyError, OverflowError, OSError, sqlite3.Error):
        return None

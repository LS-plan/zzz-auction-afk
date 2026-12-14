"""Run Secrtect's offline fitter against one explicit venue using its own dependencies."""
import hashlib
import json
import math
from pathlib import Path
import sys


def fit(source, venue, rows):
    sys.path.insert(0, str(source / 'src'))
    from zzz_auction import __version__
    from zzz_auction.calibration import fit_training_prior, catalog_parameters
    from zzz_auction.catalog import CollectibleCatalog

    catalog_path = source / 'data/bidking_collectibles.json'
    catalog = CollectibleCatalog(data_path=catalog_path, venue=venue)
    if catalog.venue != venue:
        raise ValueError('Secrtect does not recognize this venue')
    # Its likelihood depends on value and cell count within a quality grade.
    # Use an equivalent representative solely for the numerical fit if the
    # original identity is ambiguous. Never export it as a recognized item.
    representatives = {(it.value, it.quality, it.occupied_cells): it for it in catalog.items}
    sessions = {}
    for row in rows:
        ids = row.get('item_ids')
        if ids:
            items = [catalog.by_id.get(i) for i in ids]
        else:
            items = [representatives.get((i['value'], i['quality'], i['cells'])) for i in row['exact_items']]
        if not items or any(i is None for i in items):
            raise ValueError('Settlement item has no matching catalog attributes')
        cells = sum(i.occupied_cells for i in items)
        if sum(i.value for i in items) != row['box_value'] or cells > 120:
            raise ValueError('Settlement inventory and final box value do not reconcile')
        sessions[row['match_id']] = {
            'venue': venue, 'item_count': len(items), 'total_cells': cells, 'truth_value': row['box_value'],
            'items': [{'item_id': i.item_id, 'quality': i.quality, 'value': i.value, 'cells': i.occupied_cells}
                      for i in items],
        }
    training = fit_training_prior(catalog, sessions, list(sessions), profile_points=3)
    parameters = catalog_parameters(training, venue)
    catalog.set_parameters(**parameters)
    # E[sum V] under the learned count distribution and learned item distribution.
    weights = [catalog.item_weight(i) for i in catalog.items]
    mean_value = math.fsum(i.value*w for i, w in zip(catalog.items, weights)) / math.fsum(weights)
    mean_count = math.fsum(n*p for n, p in catalog.item_count_distribution.items())
    return {'mean_box': mean_value * mean_count, 'mean_count': mean_count,
            'item_count': training['training_item_count'], 'match_count': len(sessions),
            'parameters': parameters, 'engine': 'zzz_auction.calibration.fit_training_prior',
            'engine_version': __version__,
            'catalog_sha256': hashlib.sha256(catalog_path.read_bytes()).hexdigest(),
            'fit_sha256': training['training_input_sha256']}


if __name__ == '__main__':
    payload = json.load(sys.stdin)
    result = fit(Path(sys.argv[1]), payload['venue'], payload['rows'])
    json.dump(result, sys.stdout, allow_nan=False)

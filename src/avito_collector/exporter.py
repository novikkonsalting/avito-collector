from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from statistics import median

from openpyxl import Workbook
from openpyxl.utils import get_column_letter

from . import EXPORT_SCHEMA_VERSION, __version__
from .visual import hamming


REQUIRED_ROOT_FILES = {
    'manifest.json',
    'quality.json',
    'seller.json',
    'catalog.json',
    'reviews.json',
    'changes.json',
    'summary.json',
    'report.xlsx',
    'detailed_items/index.json',
    'seller/index.json',
    'catalog/index.json',
    'reviews/index.json',
}
FORBIDDEN_PATH_FRAGMENTS = (
    'browser_profile',
    'cookies',
    '.venv',
    'local storage',
    'session_secret',
)
FORBIDDEN_SUFFIXES = ('.db', '.sqlite', '.sqlite3', '.db-wal', '.db-shm', '-wal', '-shm')


def _json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')


def _safe(value):
    if isinstance(value, dict) and 'state' in value:
        return value.get('value') if value.get('state') == 'KNOWN' else None
    return value


def _sheet(ws, headers, rows) -> None:
    ws.append(headers)
    for row in rows:
        ws.append(row)
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions
    for index, header in enumerate(headers, 1):
        values = [len(str(header))] + [
            len(str(ws.cell(row, index).value or ''))
            for row in range(2, min(ws.max_row, 200) + 1)
        ]
        ws.column_dimensions[get_column_letter(index)].width = min(max(values) + 2, 60)


def _known_yes_no_share(catalog: list[dict], field: str):
    yes = sum(1 for item in catalog if item.get(field) == 'YES')
    no = sum(1 for item in catalog if item.get(field) == 'NO')
    denominator = yes + no
    return yes, no, (yes / denominator if denominator else None)


def build_excel(
    path: Path,
    seller: dict,
    quality: dict,
    catalog: list[dict],
    details: list[dict],
    reviews: list[dict],
    changes: list[dict],
    visual_rows: list[dict],
    duplicate_rows: list[tuple],
) -> None:
    wb = Workbook()
    wb.remove(wb.active)

    _sheet(
        wb.create_sheet('seller'),
        ['field', 'state', 'value', 'source', 'evidence'],
        [
            (
                key,
                value.get('state'),
                value.get('value'),
                value.get('source'),
                value.get('evidence'),
            )
            if isinstance(value, dict) and 'state' in value
            else (key, 'KNOWN', value, None, None)
            for key, value in seller.items()
        ],
    )
    _sheet(
        wb.create_sheet('quality'),
        [
            'contour',
            'state',
            'history_eligible',
            'history_reason',
            'expected_count_state',
            'expected_count',
            'expected_count_source',
            'collected',
            'parsed',
            'failed',
            'coverage_pct',
            'stop_reason',
            'completion_evidence',
            'warnings',
            'diagnostics',
        ],
        [
            (
                q['contour'],
                q['state'],
                q['history_eligible'],
                q.get('history_reason'),
                q.get('expected_count_state'),
                q.get('expected_count'),
                q.get('expected_count_source'),
                q.get('collected_unique_count'),
                q.get('parsed_count'),
                q.get('failed_count'),
                q.get('coverage_pct'),
                q.get('stop_reason'),
                '; '.join(q.get('completion_evidence', [])),
                '; '.join(q.get('warnings', [])),
                json.dumps(q.get('diagnostics', {}), ensure_ascii=False, sort_keys=True),
            )
            for q in quality.values()
        ],
    )

    normal_prices = [
        item['price']['price_value']
        for item in catalog
        if item.get('price', {}).get('price_type') == 'NORMAL'
        and item['price'].get('price_value') is not None
    ]
    delivery_yes, delivery_no, delivery_share = _known_yes_no_share(catalog, 'delivery_state')
    warranty_yes, warranty_no, warranty_share = _known_yes_no_share(catalog, 'warranty_state')
    installment_yes, installment_no, installment_share = _known_yes_no_share(catalog, 'installment_state')
    rated_reviews = sum(1 for review in reviews if review.get('rating', {}).get('state') == 'KNOWN')
    unrated_reviews = sum(1 for review in reviews if review.get('rating', {}).get('state') == 'NOT_APPLICABLE')
    unknown_rating_reviews = len(reviews) - rated_reviews - unrated_reviews
    displayed_reviews = _safe(seller.get('reviews_displayed')) if isinstance(seller.get('reviews_displayed'), dict) else None
    summary = [
        ('catalog_count', len(catalog)),
        ('known_normal_price_count', len(normal_prices)),
        ('min_price', min(normal_prices) if normal_prices else None),
        ('avg_price', round(sum(normal_prices) / len(normal_prices), 2) if normal_prices else None),
        ('median_price', median(normal_prices) if normal_prices else None),
        ('max_price', max(normal_prices) if normal_prices else None),
        ('free_price_count', sum(1 for item in catalog if item.get('price', {}).get('price_type') == 'FREE')),
        ('reviews_records_total', len(reviews)),
        ('reviews_with_rating', rated_reviews),
        ('reviews_without_rating', unrated_reviews),
        ('reviews_rating_unknown', unknown_rating_reviews),
        ('seller_reviews_displayed_badge', displayed_reviews),
        ('details_count', len(details)),
        ('delivery_yes', delivery_yes),
        ('delivery_no', delivery_no),
        ('delivery_yes_share_known', delivery_share),
        ('warranty_yes', warranty_yes),
        ('warranty_no', warranty_no),
        ('warranty_yes_share_known', warranty_share),
        ('installment_yes', installment_yes),
        ('installment_no', installment_no),
        ('installment_yes_share_known', installment_share),
    ]
    _sheet(wb.create_sheet('competitor_summary'), ['metric', 'value'], summary)

    _sheet(
        wb.create_sheet('current_items'),
        [
            'item_id',
            'identity_quality',
            'position_first_seen',
            'title',
            'url',
            'price_type',
            'price_value',
            'price_text',
            'location',
            'published_text',
            'short_description',
            'delivery',
            'warranty',
            'installment',
            'promoted',
            'cover_url',
            'cover_hash',
        ],
        [
            (
                item['item_id'],
                item.get('identity_quality'),
                item.get('position_first_seen'),
                item.get('title'),
                item.get('item_url'),
                item.get('price', {}).get('price_type'),
                item.get('price', {}).get('price_value'),
                item.get('price', {}).get('price_text'),
                _safe(item.get('location')),
                _safe(item.get('published_text')),
                _safe(item.get('short_description')),
                item.get('delivery_state'),
                item.get('warranty_state'),
                item.get('installment_state'),
                item.get('promoted_state'),
                _safe(item.get('cover_url')),
                item.get('cover_hash'),
            )
            for item in catalog
        ],
    )

    _sheet(
        wb.create_sheet('detailed_items'),
        [
            'item_id',
            'title',
            'url',
            'price_type',
            'price_value',
            'description_state',
            'description_full',
            'characteristics_state',
            'commercial_terms_state',
            'commercial_terms_text',
            'photo_count_total_state',
            'photo_count_total',
            'photos_downloaded',
            'gallery_state',
            'captured_at',
        ],
        [
            (
                detail['item_id'],
                detail.get('title'),
                detail.get('item_url'),
                detail.get('price', {}).get('price_type'),
                detail.get('price', {}).get('price_value'),
                detail['description_full']['state'],
                detail['description_full'].get('value'),
                detail['characteristics']['state'],
                detail['commercial_terms_text']['state'],
                detail['commercial_terms_text'].get('value'),
                detail['photo_count_total']['state'],
                _safe(detail.get('photo_count_total')),
                detail.get('photos_downloaded'),
                detail.get('gallery_state'),
                detail.get('captured_at'),
            )
            for detail in details
        ],
    )
    characteristic_rows = []
    for detail in details:
        characteristics = detail.get('characteristics', {})
        if characteristics.get('state') == 'KNOWN' and isinstance(characteristics.get('value'), dict):
            for key, value in characteristics['value'].items():
                characteristic_rows.append((detail['item_id'], key, value))
    _sheet(
        wb.create_sheet('item_characteristics'),
        ['item_id', 'key', 'value'],
        characteristic_rows,
    )

    _sheet(
        wb.create_sheet('changes'),
        [
            'event_type',
            'entity_key',
            'reason',
            'reference_snapshot_id',
            'current_snapshot_id',
        ],
        [
            (
                event.get('event_type'),
                event.get('entity_key'),
                event.get('event_reason'),
                event.get('reference_snapshot_id'),
                event.get('current_snapshot_id'),
            )
            for event in changes
        ],
    )

    _sheet(
        wb.create_sheet('reviews_all'),
        [
            'review_key',
            'native_review_id',
            'identity_quality',
            'rating',
            'date',
            'author',
            'text_state',
            'text',
            'seller_reply_state',
            'seller_reply',
            'seller_reply_date',
            'item_title',
            'item_url',
            'deal_status',
            'helpful_count',
        ],
        [
            (
                review['review_key'],
                review.get('native_review_id'),
                review['identity_quality'],
                _safe(review['rating']),
                _safe(review['review_date']),
                _safe(review['author_display_name']),
                review['review_text']['state'],
                _safe(review['review_text']),
                review['seller_reply']['state'],
                _safe(review['seller_reply']),
                _safe(review['seller_reply_date']),
                _safe(review['item_title']),
                _safe(review['item_url']),
                _safe(review['deal_status']),
                _safe(review['helpful_count']),
            )
            for review in reviews
        ],
    )
    known_replies = sum(1 for review in reviews if review['seller_reply']['state'] == 'KNOWN')
    known_absent = sum(
        1 for review in reviews if review['seller_reply']['state'] == 'ABSENT_CONFIRMED'
    )
    reply_denominator = known_replies + known_absent
    _sheet(
        wb.create_sheet('reviews_summary'),
        ['metric', 'value'],
        [
            ('reviews_records_total', len(reviews)),
            ('reviews_with_rating', sum(1 for review in reviews if review.get('rating', {}).get('state') == 'KNOWN')),
            ('reviews_without_rating', sum(1 for review in reviews if review.get('rating', {}).get('state') == 'NOT_APPLICABLE')),
            ('reviews_rating_unknown', sum(1 for review in reviews if review.get('rating', {}).get('state') == 'UNKNOWN')),
            ('seller_reviews_displayed_badge', _safe(seller.get('reviews_displayed')) if isinstance(seller.get('reviews_displayed'), dict) else None),
            ('seller_reply_known', known_replies),
            ('seller_reply_absent_confirmed', known_absent),
            (
                'seller_reply_share',
                known_replies / reply_denominator if reply_denominator else None,
            ),
            (
                'ambiguous_identity_count',
                sum(1 for review in reviews if review.get('identity_quality') == 'AMBIGUOUS'),
            ),
        ],
    )
    _sheet(
        wb.create_sheet('review_changes'),
        ['event_type', 'review_key', 'reason'],
        [
            (event.get('event_type'), event.get('entity_key'), event.get('event_reason'))
            for event in changes
            if event.get('event_type')
            in {'NEW_REVIEW', 'SELLER_REPLY_ADDED', 'REVIEW_CHANGED', 'REVIEW_REMOVED'}
        ],
    )

    _sheet(
        wb.create_sheet('visual_overview'),
        ['entity_type', 'entity_key', 'role', 'file_path', 'hash', 'method', 'metadata'],
        [
            (
                visual.get('entity_type'),
                visual.get('entity_key'),
                visual.get('role'),
                visual.get('file_path'),
                visual.get('visual_hash'),
                visual.get('hash_method'),
                visual.get('metadata_json'),
            )
            for visual in visual_rows
        ],
    )
    _sheet(
        wb.create_sheet('visual_index'),
        ['file_path', 'entity_type', 'entity_key', 'role', 'hash_method'],
        [
            (
                visual.get('file_path'),
                visual.get('entity_type'),
                visual.get('entity_key'),
                visual.get('role'),
                visual.get('hash_method'),
            )
            for visual in visual_rows
        ],
    )
    _sheet(
        wb.create_sheet('visual_duplicates'),
        ['entity_a', 'entity_b', 'role', 'distance'],
        duplicate_rows,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def _path_forbidden(relative: str) -> bool:
    lowered = relative.lower()
    if any(fragment in lowered for fragment in FORBIDDEN_PATH_FRAGMENTS):
        return True
    return any(lowered.endswith(suffix) for suffix in FORBIDDEN_SUFFIXES)


def _packable_files(root: Path) -> list[str]:
    files: list[str] = []
    for path in root.rglob('*'):
        if not path.is_file():
            continue
        relative = str(path.relative_to(root)).replace('\\', '/')
        if path.name == 'competitor_research_pack.zip':
            continue
        if relative.startswith('debug/'):
            continue
        if _path_forbidden(relative):
            continue
        files.append(relative)
    return sorted(files)


def _validate_pack(root: Path, manifest: dict) -> list[str]:
    errors: list[str] = []
    declared = set(manifest.get('included_files', []))
    missing_required = REQUIRED_ROOT_FILES - declared
    if missing_required:
        errors.append('required files not declared: ' + ', '.join(sorted(missing_required)))

    for relative in manifest.get('included_files', []):
        rel_path = Path(relative)
        if rel_path.is_absolute() or '..' in rel_path.parts:
            errors.append(f'unsafe path: {relative}')
            continue
        if _path_forbidden(relative):
            errors.append(f'forbidden artifact: {relative}')
        path = root / relative
        if not path.exists():
            errors.append(f'missing: {relative}')
            continue
        if path.suffix.lower() == '.json':
            try:
                json.loads(path.read_text(encoding='utf-8'))
            except Exception as exc:
                errors.append(f'invalid json {relative}: {exc}')
        expected_checksum = manifest.get('checksums', {}).get(relative)
        if expected_checksum and expected_checksum != 'SELF_EXCLUDED_FROM_CHECKSUM_STABILITY':
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            if actual != expected_checksum:
                errors.append(f'checksum mismatch: {relative}')

    index = root / 'detailed_items' / 'index.json'
    if index.exists():
        for record in json.loads(index.read_text(encoding='utf-8')):
            item_json = record.get('item_json')
            if not item_json:
                errors.append(f'detailed item index entry lacks item_json: {record}')
                continue
            item_path = root / item_json
            if not item_path.exists():
                errors.append(f'missing item json {item_json}')
                continue
            data = json.loads(item_path.read_text(encoding='utf-8'))
            references = set(data.get('evidence_files', []))
            references.update(data.get('gallery_files', []))
            for key in ('item_screenshot', 'cover_file', 'listing_screenshot'):
                if data.get(key):
                    references.add(data[key])
            for reference in references:
                ref_path = Path(reference)
                if ref_path.is_absolute() or '..' in ref_path.parts:
                    errors.append(f'unsafe internal evidence reference {reference}')
                elif not (root / reference).exists():
                    errors.append(f'unresolved evidence {reference}')

    for visual in manifest.get('visual_index', []):
        path = visual.get('file_path')
        if path and not (root / path).exists():
            errors.append(f'unresolved visual reference {path}')
    return errors


def _evidence_index(visual_rows: list[dict], entity_type: str | None = None, role_prefix: str | None = None):
    result = []
    for visual in visual_rows:
        if entity_type is not None and visual.get('entity_type') != entity_type:
            continue
        if role_prefix is not None and not str(visual.get('role', '')).startswith(role_prefix):
            continue
        result.append(
            {
                'entity_type': visual.get('entity_type'),
                'entity_key': visual.get('entity_key'),
                'role': visual.get('role'),
                'file_path': visual.get('file_path'),
                'visual_hash': visual.get('visual_hash'),
                'hash_method': visual.get('hash_method'),
            }
        )
    return result


def export_research_pack(
    run_dir: Path,
    run: dict,
    seller: dict,
    qualities: dict,
    catalog: list[dict],
    details: list[dict],
    reviews: list[dict],
    changes: list[dict],
    requested_scope: dict,
    sampling_method: str,
    visual_rows: list[dict],
    visual_duplicate_distance: int = 4,
    visual_change_distance: int = 8,
):
    root = run_dir
    root.mkdir(parents=True, exist_ok=True)
    seller_data = seller
    catalog_data = {'items': catalog}
    reviews_data = {'reviews': reviews}
    quality_json = {
        'requested_scope': requested_scope,
        'contours': qualities,
        'sampling_scope': sampling_method,
    }
    _json(root / 'seller.json', seller_data)
    _json(root / 'catalog.json', catalog_data)
    _json(root / 'reviews.json', reviews_data)
    _json(root / 'changes.json', {'events': changes})
    _json(root / 'quality.json', quality_json)
    _json(
        root / 'summary.json',
        {
            'seller_key': seller.get('seller_key'),
            'catalog_items': len(catalog),
            'detailed_items': len(details),
            'reviews': len(reviews),
            'reviews_records_total': len(reviews),
            'reviews_with_rating': sum(1 for review in reviews if review.get('rating', {}).get('state') == 'KNOWN'),
            'reviews_without_rating': sum(1 for review in reviews if review.get('rating', {}).get('state') == 'NOT_APPLICABLE'),
            'reviews_rating_unknown': sum(1 for review in reviews if review.get('rating', {}).get('state') == 'UNKNOWN'),
            'seller_reviews_displayed_badge': _safe(seller.get('reviews_displayed')) if isinstance(seller.get('reviews_displayed'), dict) else None,
            'change_events': len(changes),
            'contour_states': {key: value.get('state') for key, value in qualities.items()},
        },
    )

    detail_index = []
    for detail in details:
        relative = f"detailed_items/{detail['item_id']}/item.json"
        _json(root / relative, detail)
        detail_index.append({'item_id': detail['item_id'], 'item_json': relative})
    _json(root / 'detailed_items' / 'index.json', detail_index)

    _json(root / 'seller' / 'index.json', _evidence_index(visual_rows, entity_type='seller'))
    _json(
        root / 'catalog' / 'index.json',
        [
            visual
            for visual in _evidence_index(visual_rows, entity_type='item')
            if visual.get('role') in {'cover', 'listing_card', 'catalog_contact_sheet'}
        ],
    )
    _json(
        root / 'reviews' / 'index.json',
        [
            visual
            for visual in _evidence_index(visual_rows)
            if visual.get('entity_type') == 'review' or visual.get('role') in {'reviews_full', 'reviews_contact_sheet'}
        ],
    )

    duplicate_rows: list[tuple] = []
    hashed = [visual for visual in visual_rows if visual.get('visual_hash')]
    for index, left in enumerate(hashed):
        for right in hashed[index + 1 :]:
            # Duplicate comparisons are meaningful only for comparable observation roles/methods.
            if left.get('hash_method') != right.get('hash_method'):
                continue
            if left.get('role') != right.get('role'):
                continue
            distance = hamming(left['visual_hash'], right['visual_hash'])
            if distance <= visual_duplicate_distance:
                duplicate_rows.append(
                    (
                        f"{left['entity_type']}:{left['entity_key']}",
                        f"{right['entity_type']}:{right['entity_key']}",
                        left.get('role'),
                        distance,
                    )
                )
    build_excel(
        root / 'report.xlsx',
        seller_data,
        qualities,
        catalog,
        details,
        reviews,
        changes,
        visual_rows,
        duplicate_rows,
    )

    contour_keys = ('PROFILE', 'CATALOG', 'DETAILS', 'REVIEWS', 'VISUAL')
    requested_contours = [key for key in contour_keys if requested_scope.get(key) is True]
    research_ready = all(
        qualities.get(contour, {}).get('state') == 'COMPLETE' for contour in requested_contours
    )

    # First write all non-manifest files/checksums.
    files = _packable_files(root)
    manifest = {
        'export_schema_version': EXPORT_SCHEMA_VERSION,
        'collector_version': __version__,
        'run_id': run['run_id'],
        'seller_key': seller.get('seller_key'),
        'started_at': run['started_at'],
        'finished_at': run.get('finished_at'),
        'requested_scope': requested_scope,
        'contour_states': {key: value['state'] for key, value in qualities.items()},
        'history_eligibility': {
            key: value['history_eligible'] for key, value in qualities.items()
        },
        'history_reasons': {
            key: value.get('history_reason') for key, value in qualities.items()
        },
        'pack_valid': True,
        'research_ready': research_ready,
        'sampling_method': sampling_method,
        'visual_comparison': {
            'hash_method': 'visualhash-64-v2',
            'change_distance_threshold': visual_change_distance,
            'duplicate_distance_threshold': visual_duplicate_distance,
        },
        'included_files': sorted(files),
        'checksums': {
            relative: hashlib.sha256((root / relative).read_bytes()).hexdigest()
            for relative in files
        },
        'visual_index': _evidence_index(visual_rows),
    }
    _json(root / 'manifest.json', manifest)
    manifest['included_files'] = sorted(set(files + ['manifest.json']))
    manifest['checksums']['manifest.json'] = 'SELF_EXCLUDED_FROM_CHECKSUM_STABILITY'
    _json(root / 'manifest.json', manifest)

    errors = _validate_pack(root, manifest)
    if errors:
        manifest['pack_valid'] = False
        manifest['export_errors'] = errors
        _json(root / 'manifest.json', manifest)

    zip_path = root / 'competitor_research_pack.zip'
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as archive:
        for relative in manifest['included_files']:
            path = root / relative
            if path.exists():
                archive.write(path, relative)
    return zip_path, manifest


def validate_research_pack_zip(zip_path: str | Path) -> dict:
    """Independent downstream-style validation of a generated research pack ZIP."""
    import tempfile

    zip_path = Path(zip_path)
    errors: list[str] = []
    if not zip_path.exists():
        return {'valid': False, 'errors': [f'ZIP not found: {zip_path}'], 'manifest': None}
    try:
        with zipfile.ZipFile(zip_path, 'r') as archive:
            names = archive.namelist()
            for name in names:
                path = Path(name)
                if path.is_absolute() or '..' in path.parts:
                    errors.append(f'unsafe ZIP path: {name}')
                if _path_forbidden(name):
                    errors.append(f'forbidden ZIP artifact: {name}')
            if errors:
                return {'valid': False, 'errors': errors, 'manifest': None}
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                archive.extractall(root)
                manifest_path = root / 'manifest.json'
                if not manifest_path.exists():
                    return {
                        'valid': False,
                        'errors': ['manifest.json missing'],
                        'manifest': None,
                    }
                try:
                    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
                except Exception as exc:
                    return {
                        'valid': False,
                        'errors': [f'invalid manifest.json: {exc}'],
                        'manifest': None,
                    }
                errors.extend(_validate_pack(root, manifest))
                undeclared = sorted(set(names) - set(manifest.get('included_files', [])))
                if undeclared:
                    errors.append('ZIP contains undeclared files: ' + ', '.join(undeclared))
                return {'valid': not errors, 'errors': errors, 'manifest': manifest}
    except zipfile.BadZipFile as exc:
        return {'valid': False, 'errors': [f'bad ZIP: {exc}'], 'manifest': None}

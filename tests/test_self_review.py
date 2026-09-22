from __future__ import annotations

import json
import sqlite3
import zipfile
from pathlib import Path

import pytest
from openpyxl import load_workbook

from avito_collector import EXTRACTION_SEMANTIC_VERSION
from avito_collector.config import CollectorConfig
from avito_collector.db import Database, MIGRATIONS
from avito_collector.enums import Contour, ContourState
from avito_collector.exporter import export_research_pack, validate_research_pack_zip
from avito_collector.history import history_events_for
from avito_collector.models import ContourQuality


def _item(item_id='1'):
    return {
        'item_id': item_id,
        'item_url': f'https://example.invalid/item_{item_id}',
        'title': 'item',
        'price': {'price_type': 'UNKNOWN', 'price_value': None, 'price_text': None},
    }


def test_catalog_and_detailed_observations_are_separate(tmp_path):
    db = Database(tmp_path / 'separate.db')
    db.upsert_seller('s', 'u', '1', 'HIGH')
    db.create_run('r', 's', 'IN_PROGRESS', '2', EXTRACTION_SEMANTIC_VERSION, {})
    db.save_item('r', '1', {'kind': 'catalog', **_item()})
    db.save_detailed_item('r', '1', {'kind': 'detail', **_item()})
    catalog = json.loads(db.conn.execute('SELECT item_json FROM item_observations').fetchone()[0])
    detail = json.loads(db.conn.execute('SELECT item_json FROM detailed_item_observations').fetchone()[0])
    assert catalog['kind'] == 'catalog'
    assert detail['kind'] == 'detail'
    db.close()


def test_history_commit_is_atomic_on_event_failure(tmp_path):
    db = Database(tmp_path / 'atomic.db')
    db.upsert_seller('s', 'u', '1', 'HIGH')
    db.create_run('r', 's', 'IN_PROGRESS', '2', EXTRACTION_SEMANTIC_VERSION, {})
    quality = ContourQuality(Contour.CATALOG, True, ContourState.COMPLETE, True, 'ok').to_dict()
    sid = db.save_snapshot(
        'r', 'CATALOG', quality, {'run_id': 'r', 'items': [_item()]}, EXTRACTION_SEMANTIC_VERSION
    )
    with pytest.raises(KeyError):
        db.commit_history(
            's',
            'CATALOG',
            sid,
            [{'event_type': 'NEW', 'entity_key': '1'}],  # event_reason deliberately missing
        )
    assert db.reference('s', 'CATALOG') is None
    assert db.conn.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 0
    db.close()


def test_history_rejects_incompatible_semantics(tmp_path):
    db = Database(tmp_path / 'semantic.db')
    db.upsert_seller('s', 'u', '1', 'HIGH')
    q = ContourQuality(Contour.CATALOG, True, ContourState.COMPLETE, True, 'ok').to_dict()
    db.create_run('a', 's', 'COMPLETED', '2', '1.0.0', {})
    a = db.save_snapshot('a', 'CATALOG', q, {'run_id': 'a', 'items': [_item()]}, '1.0.0')
    ev, _ = history_events_for(db, 's', 'CATALOG', a)
    db.commit_history('s', 'CATALOG', a, ev)
    db.create_run('b', 's', 'COMPLETED', '2', '2.0.0', {})
    b = db.save_snapshot('b', 'CATALOG', q, {'run_id': 'b', 'items': [_item()]}, '2.0.0')
    with pytest.raises(ValueError, match='Incompatible extraction semantics'):
        db.commit_history('s', 'CATALOG', b, [])
    assert db.reference('s', 'CATALOG')['snapshot_id'] == a
    db.close()


def test_migration_records_no_guess_note_for_legacy_items(tmp_path):
    path = tmp_path / 'legacy.db'
    conn = sqlite3.connect(path)
    conn.executescript(MIGRATIONS[1])
    conn.executescript(MIGRATIONS[2])
    conn.execute("INSERT INTO schema_meta(version,applied_at,notes) VALUES(1,'x','legacy')")
    conn.execute("INSERT INTO schema_meta(version,applied_at,notes) VALUES(2,'x','legacy')")
    conn.commit()
    conn.close()
    db = Database(path)
    notes = [row[0] for row in db.conn.execute('SELECT note FROM migration_notes').fetchall()]
    assert any('not guessed/copied' in note for note in notes)
    db.close()


def test_pack_independent_validator_and_excel_contract(tmp_path):
    run = {'run_id': 'r', 'started_at': '2026-01-01', 'finished_at': '2026-01-02'}
    seller = {'seller_key': 's', 'seller_name': {'state': 'KNOWN', 'value': 'Seller'}}
    qualities = {
        name: ContourQuality(
            Contour(name),
            name in {'PROFILE', 'CATALOG'},
            ContourState.COMPLETE if name in {'PROFILE', 'CATALOG'} else ContourState.NOT_REQUESTED,
            name in {'PROFILE', 'CATALOG'},
            'ok',
        ).to_dict()
        for name in ['PROFILE', 'CATALOG', 'DETAILS', 'REVIEWS', 'VISUAL']
    }
    zip_path, manifest = export_research_pack(
        tmp_path,
        run,
        seller,
        qualities,
        [_item()],
        [],
        [],
        [],
        {'PROFILE': True, 'CATALOG': True, 'DETAILS': False, 'REVIEWS': False, 'VISUAL': False},
        '0',
        [],
    )
    assert manifest['pack_valid'] is True
    checked = validate_research_pack_zip(zip_path)
    assert checked['valid'] is True, checked['errors']
    wb = load_workbook(tmp_path / 'report.xlsx', read_only=True)
    assert set(wb.sheetnames) == {
        'seller', 'quality', 'competitor_summary', 'current_items', 'detailed_items',
        'item_characteristics', 'changes', 'reviews_all', 'reviews_summary',
        'review_changes', 'visual_overview', 'visual_index', 'visual_duplicates'
    }
    wb.close()


def test_pack_validator_rejects_undeclared_file(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    (root / 'manifest.json').write_text(
        json.dumps({'included_files': ['manifest.json'], 'checksums': {'manifest.json': 'SELF_EXCLUDED_FROM_CHECKSUM_STABILITY'}}),
        encoding='utf-8',
    )
    (root / 'secret.txt').write_text('x', encoding='utf-8')
    z = tmp_path / 'bad.zip'
    with zipfile.ZipFile(z, 'w') as archive:
        archive.write(root / 'manifest.json', 'manifest.json')
        archive.write(root / 'secret.txt', 'secret.txt')
    result = validate_research_pack_zip(z)
    assert result['valid'] is False
    assert any('undeclared' in error for error in result['errors'])


def test_config_rejects_boolean_for_integer():
    with pytest.raises(ValueError, match='catalog_stable_rounds must be an integer'):
        CollectorConfig(catalog_stable_rounds=True).validate()

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import EXTRACTION_SEMANTIC_VERSION, __version__
from .browser import AccessBlocked, BrowserClosed, NavigationFailed, BrowserSession
from .config import CollectorConfig
from .db import Database
from .enums import Contour, ContourState, ObservationState, RunState
from .exporter import export_research_pack
from .extractors.catalog import crawl_catalog, enter_catalog_context
from .extractors.item import extract_detailed_item
from .extractors.reviews import _blocks, crawl_reviews, parse_review, semantic_review_card_locators
from .extractors.seller import apply_structured_signals, extract_seller_profile, refresh_seller_identity
from .history import history_events_for
from .logging_setup import log, setup_logging
from .models import (
    CatalogItem,
    ContourQuality,
    DetailedItem,
    ObservedValue,
    Review,
    SellerProfile,
)
from .sampling import ALGORITHM_VERSION, representative_sample
from .state import collect_page_state
from .visual import HASH_METHOD, contact_sheet, hash_file


def _fallback_seller(url: str) -> SellerProfile:
    key = 'url_' + hashlib.sha256(url.split('?')[0].rstrip('/').encode()).hexdigest()[:20]
    unknown = lambda: ObservedValue(ObservationState.UNKNOWN)
    return SellerProfile(
        key,
        url,
        unknown(),
        unknown(),
        unknown(),
        unknown(),
        unknown(),
        unknown(),
        unknown(),
        unknown(),
        unknown(),
        unknown(),
        unknown(),
        unknown(),
        unknown(),
        unknown(),
        'LOW',
    )


def _profile_quality(profile: SellerProfile) -> ContourQuality:
    """Assess PROFILE from resolved observations, not merely from a parsed seller name.

    v3.1 could emit COMPLETE while visible description/address were parser misses, and it could
    accept weak global-regex values as authoritative KNOWN.  v3.2 requires every normative
    non-optional profile field to be resolved (KNOWN or ABSENT_CONFIRMED) and critical identity/
    counter fields to come from non-LOW evidence before PROFILE can be COMPLETE.
    """
    required = {
        'seller_name': profile.seller_name,
        'rating': profile.rating,
        'reviews_displayed': profile.reviews_displayed,
        'active_items_displayed': profile.active_items_displayed,
        'followers_count': profile.followers_count,
        'member_since': profile.member_since,
        'verification_status': profile.verification_status,
        'response_time': profile.response_time,
        'profile_description': profile.profile_description,
        'address': profile.address,
    }
    unresolved = [
        name for name, value in required.items()
        if value.state not in {ObservationState.KNOWN, ObservationState.ABSENT_CONFIRMED}
    ]
    critical = {
        'seller_name': profile.seller_name,
        'rating': profile.rating,
        'reviews_displayed': profile.reviews_displayed,
        'active_items_displayed': profile.active_items_displayed,
    }
    weak_critical = [
        name for name, value in critical.items()
        if value.state == ObservationState.KNOWN and str(value.confidence).upper() == 'LOW'
    ]
    complete = not unresolved and not weak_critical
    eligible = complete and profile.identity_quality == 'HIGH'
    warnings = []
    if unresolved:
        warnings.append('profile_unresolved_fields=' + ','.join(unresolved))
    if weak_critical:
        warnings.append('profile_weak_critical_evidence=' + ','.join(weak_critical))
    return ContourQuality(
        Contour.PROFILE,
        True,
        ContourState.COMPLETE if complete else ContourState.PARTIAL,
        eligible,
        'STABLE_SELLER_ID_AND_PROFILE_OBSERVED'
        if eligible
        else (
            'SELLER_IDENTITY_LOW'
            if complete and profile.identity_quality != 'HIGH'
            else ('WEAK_CRITICAL_PROFILE_EVIDENCE' if weak_critical else 'PROFILE_NOT_SUFFICIENTLY_OBSERVED')
        ),
        collected_unique_count=1,
        parsed_count=1,
        completion_evidence=['PROFILE_REQUIRED_FIELDS_RESOLVED'] if complete else [],
        warnings=warnings,
        structural_ambiguity=bool(weak_critical),
        diagnostics={
            'unresolved_fields': unresolved,
            'weak_critical_fields': weak_critical,
            'seller_identity_quality': profile.identity_quality,
            'critical_sources': {
                name: {'source': value.source, 'confidence': value.confidence, 'state': value.state.value}
                for name, value in critical.items()
            },
        },
    )


def _force_seller_identity_safety(quality: ContourQuality, profile: SellerProfile) -> ContourQuality:
    if quality.history_eligible and profile.identity_quality != 'HIGH':
        quality.history_eligible = False
        quality.history_reason = 'SELLER_IDENTITY_LOW'
    return quality


def _force_semantic_compatibility(
    db: Database,
    seller_key: str,
    contour: str,
    quality: ContourQuality,
) -> ContourQuality:
    """Annotate a semantic-version boundary without disabling a valid current snapshot.

    An authoritative reference from an older extraction semantic version must never be compared
    as if it were directly compatible with the current parser.  However, making the current
    snapshot history-ineligible would permanently pin the old reference and prevent recovery.
    The history layer therefore emits a baseline-only event for the first eligible snapshot on
    the new semantic version and atomically advances the reference to it.
    """
    if not quality.history_eligible:
        return quality
    reference = db.reference(seller_key, contour)
    if reference and reference['semantic_version'] != EXTRACTION_SEMANTIC_VERSION:
        quality.warnings.append(
            'Authoritative reference uses extraction semantic version '
            f"{reference['semantic_version']}; current={EXTRACTION_SEMANTIC_VERSION}. "
            'The current eligible snapshot will establish a new semantic baseline; no cross-version business changes are generated.'
        )
    return quality


def _quality_from_snapshot(row) -> ContourQuality:
    return ContourQuality.from_dict(json.loads(row['quality_json']))


def _snapshot_data(row) -> dict:
    return json.loads(row['data_json'])


class Collector:
    def __init__(self, cfg: CollectorConfig):
        self.cfg = cfg.validate()
        self.db = Database(cfg.database_path)

    def close(self) -> None:
        self.db.close()

    def _capture_debug_dom(self, session: BrowserSession, run_dir: Path, run_id: str, contour: str, logger) -> None:
        if not self.cfg.debug:
            return
        try:
            paths = session.capture_debug_regions(contour, run_dir / 'debug' / contour.lower())
            if paths:
                log(
                    logger, logging.INFO, 'DOM', 'Debug extraction fragments saved',
                    run_id=run_id, contour=contour, reason=f'count={len(paths)}',
                )
        except Exception as exc:
            log(
                logger, logging.WARNING, 'DOM', 'Debug extraction capture failed',
                run_id=run_id, contour=contour, reason=repr(exc),
            )

    def _audit_quality(self, logger, run_id: str, contour: str, snapshot_id: str, quality: ContourQuality):
        log(
            logger,
            logging.INFO,
            'QUALITY',
            f'{contour} state={quality.state.value} history_eligible={quality.history_eligible}',
            run_id=run_id,
            contour=contour,
            snapshot_id=snapshot_id,
            reason=json.dumps(
                {
                    'history_reason': quality.history_reason,
                    'completion_evidence': quality.completion_evidence,
                    'stop_reason': quality.stop_reason.value if quality.stop_reason else None,
                    'warnings': quality.warnings,
                },
                ensure_ascii=False,
            ),
        )

    def _save_snapshot_and_history(
        self,
        logger,
        run_id: str,
        seller_key: str,
        contour: str,
        quality: ContourQuality,
        data: dict,
    ) -> tuple[str, list[dict]]:
        quality = _force_semantic_compatibility(self.db, seller_key, contour, quality)
        snapshot_id = self.db.save_snapshot(
            run_id, contour, quality.to_dict(), data, EXTRACTION_SEMANTIC_VERSION
        )
        self._audit_quality(logger, run_id, contour, snapshot_id, quality)
        events: list[dict] = []
        if quality.history_eligible:
            reference = self.db.reference(seller_key, contour)
            expected_reference = reference['snapshot_id'] if reference else None
            events, _baseline = history_events_for(
                self.db,
                seller_key,
                contour,
                snapshot_id,
                self.cfg.visual_change_distance,
            )
            self.db.commit_history(
                seller_key,
                contour,
                snapshot_id,
                events,
                expected_reference_snapshot_id=expected_reference,
            )
            log(
                logger,
                logging.INFO,
                'HISTORY',
                f'{contour} history committed: {len(events)} event(s)',
                run_id=run_id,
                contour=contour,
                snapshot_id=snapshot_id,
                reference_snapshot_id=expected_reference,
                reason=';'.join(event['event_reason'] for event in events) or 'NO_BUSINESS_CHANGE',
            )
        return snapshot_id, events

    def _capture_catalog_visuals(
        self,
        session: BrowserSession,
        run_dir: Path,
        run_id: str,
        seller_key: str,
        items: list[CatalogItem],
        logger,
    ) -> None:
        card_paths: list[Path] = []
        for index, item in enumerate(items):
            self.db.save_checkpoint(
                run_id,
                'visual_downloads',
                {'phase': 'catalog', 'index': index, 'item_id': item.item_id},
            )
            if item.cover_url.state == ObservationState.KNOWN and item.cover_url.value:
                target = run_dir / 'catalog' / 'covers' / f'{item.item_id}.jpg'
                if target.exists() or session.download(item.cover_url.value, target):
                    try:
                        item.cover_hash = hash_file(target)
                        item.cover_hash_method = HASH_METHOD
                        self.db.save_visual(
                            run_id,
                            'item',
                            item.item_id,
                            'cover',
                            str(target.relative_to(run_dir)).replace('\\', '/'),
                            item.cover_hash,
                            HASH_METHOD,
                            {'source_url': item.cover_url.value},
                        )
                    except Exception as exc:
                        log(
                            logger,
                            logging.ERROR,
                            'VISUAL',
                            'Cover fingerprint failed',
                            run_id=run_id,
                            contour='VISUAL',
                            entity=item.item_id,
                            url=item.cover_url.value,
                            reason=repr(exc),
                        )

            # Card screenshot must be tied to the identified card, never a page-wide image scrape.
            try:
                anchor = session.page.locator(f'a[href*="{item.item_id}"]').first
                if anchor.count():
                    card = anchor.locator('xpath=ancestor::*[@data-marker="item"][1]')
                    if not card.count():
                        card = anchor.locator('xpath=ancestor::div[1]')
                    target = run_dir / 'catalog' / 'cards' / f'{item.item_id}.png'
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if not target.exists():
                        card.screenshot(path=str(target))
                    item.listing_screenshot = str(target.relative_to(run_dir)).replace('\\', '/')
                    card_paths.append(target)
                    self.db.save_visual(
                        run_id,
                        'item',
                        item.item_id,
                        'listing_card',
                        item.listing_screenshot,
                        None,
                        None,
                        {},
                    )
            except Exception as exc:
                log(
                    logger,
                    logging.ERROR,
                    'VISUAL',
                    'Listing card screenshot failed',
                    run_id=run_id,
                    contour='VISUAL',
                    entity=item.item_id,
                    url=item.item_url,
                    reason=repr(exc),
                )

        if card_paths:
            destination = run_dir / 'catalog' / 'contact_sheet.jpg'
            if contact_sheet(card_paths, destination):
                self.db.save_visual(
                    run_id,
                    'seller',
                    seller_key,
                    'catalog_contact_sheet',
                    str(destination.relative_to(run_dir)).replace('\\', '/'),
                    None,
                    None,
                    {'cards': len(card_paths)},
                )
        self.db.clear_checkpoint(run_id, 'visual_downloads')

    def _capture_review_visuals(
        self,
        session: BrowserSession,
        run_dir: Path,
        run_id: str,
        seller_key: str,
        reviews: list[Review],
        logger,
    ) -> None:
        full = run_dir / 'reviews' / 'reviews_full.png'
        session.screenshot(full, True)
        self.db.save_visual(
            run_id,
            'seller',
            seller_key,
            'reviews_full',
            str(full.relative_to(run_dir)).replace('\\', '/'),
            None,
            None,
            {},
        )
        review_map = {review.review_key: review for review in reviews}
        card_paths: list[Path] = []
        try:
            blocks, selector = _blocks(session.page)
            pairs = []
            if blocks is not None:
                for index in range(blocks.count()):
                    block = blocks.nth(index)
                    parsed = parse_review(
                        block,
                        index,
                        session.page.url,
                        trusted_structure=(
                            selector == '[data-marker="review"]'
                            or bool(block.get_attribute('data-review-id'))
                        ),
                    )
                    if parsed:
                        pairs.append((parsed, block))
            else:
                pairs.extend(semantic_review_card_locators(session.page))

            seen_keys = set()
            for parsed, block in pairs:
                review = review_map.get(parsed.review_key)
                if review is None or review.review_key in seen_keys:
                    continue
                seen_keys.add(review.review_key)
                path = run_dir / 'reviews' / f'{review.review_key}.png'
                path.parent.mkdir(parents=True, exist_ok=True)
                if not path.exists():
                    block.screenshot(path=str(path))
                review.screenshot = str(path.relative_to(run_dir)).replace('\\', '/')
                card_paths.append(path)
                self.db.save_visual(
                    run_id,
                    'review',
                    review.review_key,
                    'review_card',
                    review.screenshot,
                    None,
                    None,
                    {},
                )
        except Exception as exc:
            log(
                logger,
                logging.ERROR,
                'VISUAL',
                'Review card screenshot pass failed',
                run_id=run_id,
                contour='VISUAL',
                reason=repr(exc),
            )
        if card_paths:
            destination = run_dir / 'reviews' / 'contact_sheet.jpg'
            if contact_sheet(card_paths, destination):
                self.db.save_visual(
                    run_id,
                    'seller',
                    seller_key,
                    'reviews_contact_sheet',
                    str(destination.relative_to(run_dir)).replace('\\', '/'),
                    None,
                    None,
                    {'reviews': len(card_paths)},
                )

    def _visual_quality(
        self,
        profile: SellerProfile,
        catalog_items: list[CatalogItem],
        details: list[DetailedItem],
        reviews: list[Review],
        qualities: dict[str, ContourQuality],
        visual_rows: list[dict],
    ) -> ContourQuality:
        if not self.cfg.collect_visuals:
            return ContourQuality(
                Contour.VISUAL,
                False,
                ContourState.NOT_REQUESTED,
                False,
                'NOT_REQUESTED',
            )
        present = {
            (row.get('entity_type'), row.get('entity_key'), row.get('role'))
            for row in visual_rows
            if row.get('file_path')
        }
        required: set[tuple[str, str, str]] = {
            ('seller', profile.seller_key, 'storefront')
        }
        unknown_obligations: list[str] = []

        for item in catalog_items:
            required.add(('item', item.item_id, 'listing_card'))
            if item.cover_url.state == ObservationState.KNOWN:
                required.add(('item', item.item_id, 'cover'))
            elif item.cover_url.state == ObservationState.UNKNOWN:
                unknown_obligations.append(f'cover:{item.item_id}')

        for detail in details:
            required.add(('item', detail.item_id, 'item_view'))
            if detail.cover_file:
                required.add(('item', detail.item_id, 'detail_cover'))
            for index in range(1, detail.photos_downloaded + 1):
                required.add(('item', detail.item_id, f'gallery_{index:03d}'))
            if detail.photos_downloaded:
                required.add(('item', detail.item_id, 'contact_sheet'))
            if detail.gallery_state == ObservationState.UNKNOWN:
                unknown_obligations.append(f'gallery:{detail.item_id}')
            elif detail.photo_count_total.state == ObservationState.UNKNOWN:
                unknown_obligations.append(f'gallery_count:{detail.item_id}')

        if self.cfg.collect_reviews:
            # The TЗ requires review screenshots, but not a screenshot of every individual row.
            # A full reviews evidence capture is therefore the completeness obligation; per-card
            # screenshots/contact sheets remain linked optional evidence. This avoids making a
            # 300+ review run permanently VISUAL=PARTIAL when Avito virtualizes old DOM rows.
            required.add(('seller', profile.seller_key, 'reviews_full'))

        if catalog_items:
            required.add(('seller', profile.seller_key, 'catalog_contact_sheet'))

        missing = sorted(required - present)
        source_contours_complete = qualities.get('CATALOG') is not None and qualities['CATALOG'].state == ContourState.COMPLETE
        if self.cfg.collect_reviews:
            source_contours_complete = source_contours_complete and qualities.get('REVIEWS') is not None and qualities['REVIEWS'].state == ContourState.COMPLETE
        if qualities.get('DETAILS') and qualities['DETAILS'].requested:
            source_contours_complete = source_contours_complete and qualities['DETAILS'].state == ContourState.COMPLETE

        expected_known = source_contours_complete and not unknown_obligations
        collected = len(required & present)
        expected_count = len(required) if expected_known else None
        coverage = (
            round(collected / len(required) * 100, 2)
            if expected_known and required
            else (100.0 if expected_known and not required else None)
        )
        complete = source_contours_complete and not missing and not unknown_obligations
        state = (
            ContourState.COMPLETE
            if complete
            else (ContourState.PARTIAL if present else ContourState.UNKNOWN)
        )
        warnings = []
        if missing:
            examples = [':'.join(x) for x in missing[:20]]
            warnings.append(
                f'missing_visual_evidence_count={len(missing)}; examples=' + ','.join(examples)
            )
        if unknown_obligations:
            warnings.append(
                f'unknown_visual_obligations_count={len(unknown_obligations)}; examples='
                + ','.join(unknown_obligations[:20])
            )
        if not source_contours_complete:
            warnings.append('source_contours_not_complete')
        stable_visual_identity = all(
            item.identity_quality in {'NATIVE', 'URL_ID'} for item in catalog_items
        )
        visual_history_eligible = (
            complete
            and profile.identity_quality == 'HIGH'
            and stable_visual_identity
        )
        if complete and not stable_visual_identity:
            warnings.append('item_identity_not_stable_enough_for_visual_history')
        return ContourQuality(
            Contour.VISUAL,
            True,
            state,
            history_eligible=visual_history_eligible,
            history_reason=(
                'VISUAL_SCOPE_COMPLETE_AND_COMPARABLE'
                if visual_history_eligible
                else (
                    'ITEM_IDENTITY_NOT_STABLE_ENOUGH_FOR_HISTORY'
                    if complete and not stable_visual_identity
                    else ('SELLER_IDENTITY_LOW' if complete else 'VISUAL_EVIDENCE_INCOMPLETE')
                )
            ),
            expected_count=expected_count,
            expected_count_state=(
                ObservationState.KNOWN if expected_known else ObservationState.UNKNOWN
            ),
            collected_unique_count=collected,
            parsed_count=collected,
            failed_count=len(missing),
            coverage_pct=coverage,
            completion_evidence=(['VISUAL_REQUIRED_EVIDENCE_PRESENT'] if complete else []),
            warnings=warnings,
            diagnostics={
                'required_visual_count': len(required),
                'present_required_count': collected,
                'missing_required_count': len(missing),
                'unknown_obligation_count': len(unknown_obligations),
                'review_card_screenshots_observed': sum(1 for row in visual_rows if row.get('entity_type') == 'review' and row.get('role') == 'review_card' and row.get('file_path')),
                'review_records': len(reviews),
                'source_contours_complete': source_contours_complete,
            },
        )

    def collect(
        self,
        seller_url: str,
        details_mode: str | None = None,
        n: int | None = None,
        resume_run_id: str | None = None,
        lifecycle_cb=None,
    ):
        cfg = self.cfg
        details_mode = details_mode or cfg.details_mode
        n = cfg.effective_details_n() if n is None else n
        if details_mode not in {'0', 'N', 'all'}:
            raise ValueError('details must be 0, N or all')
        if details_mode == 'N' and n < 1:
            raise ValueError('details=N requires --n >= 1; use --details 0 to skip details')

        requested = {
            'PROFILE': True,
            'CATALOG': True,
            'DETAILS': details_mode != '0',
            'REVIEWS': cfg.collect_reviews,
            'VISUAL': cfg.collect_visuals,
            'DETAILS_MODE': details_mode,
            'DETAILS_N': n,
        }
        run_id = resume_run_id or uuid.uuid4().hex
        preliminary = _fallback_seller(seller_url)
        seller_key = preliminary.seller_key
        run_dir = Path(cfg.output_dir) / 'runs' / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        logger = setup_logging(run_dir / 'run.log', cfg.debug)

        if resume_run_id:
            row = self.db.get_run(run_id)
            if not row:
                raise ValueError(f'Run not found: {run_id}')
            original_scope = json.loads(row['requested_scope_json'])
            requested = original_scope
            details_mode = original_scope.get('DETAILS_MODE') or (
                'N' if original_scope.get('DETAILS') else '0'
            )
            n = original_scope.get('DETAILS_N', cfg.effective_details_n())
            seller_key = row['seller_key']
            seller_row = self.db.conn.execute(
                'SELECT seller_url FROM sellers WHERE seller_key=?', (seller_key,)
            ).fetchone()
            if seller_row:
                seller_url = seller_row['seller_url']
            self.db.update_run(run_id, RunState.IN_PROGRESS.value, resumed=True)
            log(
                logger,
                logging.INFO,
                'DATABASE',
                'Resuming existing run',
                run_id=run_id,
                reason='checkpoint/resume within coherent observation window',
            )
        else:
            self.db.upsert_seller(seller_key, seller_url, None, 'LOW')
            self.db.create_run(
                run_id,
                seller_key,
                RunState.IN_PROGRESS.value,
                __version__,
                EXTRACTION_SEMANTIC_VERSION,
                requested,
            )

        if lifecycle_cb:
            try:
                lifecycle_cb({
                    'event': 'run_started',
                    'run_id': run_id,
                    'seller': seller_url,
                    'requested_scope': requested,
                })
            except Exception:
                # UI/progress callbacks are diagnostic only and must never alter collection semantics.
                pass

        qualities: dict[str, ContourQuality] = {}
        catalog_items: list[CatalogItem] = []
        details: list[DetailedItem] = []
        reviews: list[Review] = []
        profile = preliminary

        try:
            with BrowserSession(cfg, logger) as session:
                # PROFILE
                existing_profile = self.db.snapshot_for_run(run_id, 'PROFILE') if resume_run_id else None
                if existing_profile and self.db.snapshot_locked(existing_profile['snapshot_id']):
                    profile = SellerProfile.from_dict(_snapshot_data(existing_profile))
                    qualities['PROFILE'] = _quality_from_snapshot(existing_profile)
                    log(
                        logger,
                        logging.INFO,
                        'DATABASE',
                        'Reused immutable authoritative PROFILE snapshot during resume',
                        run_id=run_id,
                        contour='PROFILE',
                        snapshot_id=existing_profile['snapshot_id'],
                    )
                else:
                    try:
                        session.goto(seller_url)
                        profile = extract_seller_profile(session.page, seller_url)
                        profile = refresh_seller_identity(profile, session.page, seller_url)
                        # Some slug storefronts expose sellerId only after the real catalog tab
                        # is activated.  Probe that public UI before committing PROFILE history,
                        # then return to the seller page.  Failure only preserves LOW identity.
                        if profile.identity_quality != "HIGH":
                            try:
                                _identity_target, _identity_confirmed, _identity_source = enter_catalog_context(
                                    session, seller_url, profile.active_items_displayed
                                )
                                profile = refresh_seller_identity(profile, session.page, seller_url)
                                if session.page.url.rstrip("/") != seller_url.rstrip("/"):
                                    session.goto(seller_url)
                            except Exception as identity_exc:
                                log(logger, logging.WARNING, 'PARSER', 'Seller identity probe did not resolve a stable id',
                                    run_id=run_id, contour='PROFILE', url=seller_url, reason=repr(identity_exc))
                        log(
                            logger,
                            logging.INFO,
                            'PARSER',
                            'Seller profile parsed',
                            run_id=run_id,
                            contour='PROFILE',
                            entity=profile.seller_key,
                            url=seller_url,
                        )
                        if profile.seller_key != seller_key and not resume_run_id:
                            self.db.upsert_seller(
                                profile.seller_key,
                                seller_url,
                                profile.seller_id.value
                                if profile.seller_id.state == ObservationState.KNOWN
                                else None,
                                profile.identity_quality,
                            )
                            self.db.conn.execute(
                                'UPDATE runs SET seller_key=? WHERE run_id=?',
                                (profile.seller_key, run_id),
                            )
                            self.db.conn.commit()
                            seller_key = profile.seller_key
                        else:
                            self.db.upsert_seller(
                                seller_key,
                                seller_url,
                                profile.seller_id.value
                                if profile.seller_id.state == ObservationState.KNOWN
                                else None,
                                profile.identity_quality,
                            )
                        # The page's own structured state, where it publishes one, is read
                        # after the DOM adapters have had their say. It can only fill gaps, and
                        # its shape is recorded either way so an unmapped state blob becomes
                        # evidence for a future mapping instead of an invisible missed chance.
                        page_state = collect_page_state(session.page)
                        structured_conflicts = apply_structured_signals(profile, page_state)
                        if structured_conflicts:
                            log(logger, logging.WARNING, 'PARSER',
                                'Structured page state disagrees with DOM observations',
                                run_id=run_id, contour='PROFILE', url=seller_url,
                                reason=';'.join(structured_conflicts[:10]))

                        self.db.save_seller_obs(run_id, profile.to_dict())
                        quality = _profile_quality(profile)
                        quality.diagnostics['structured_state'] = page_state.diagnostics()
                        if structured_conflicts:
                            quality.diagnostics['structured_disagreements'] = structured_conflicts[:20]
                            quality.warnings.append(
                                'structured_state_disagreement=' + ','.join(
                                    c.split(':', 1)[0] for c in structured_conflicts[:10]
                                )
                            )
                        qualities['PROFILE'] = quality
                        if quality.state != ContourState.COMPLETE or quality.structural_ambiguity:
                            self._capture_debug_dom(session, run_dir, run_id, 'PROFILE', logger)
                        self._save_snapshot_and_history(
                            logger,
                            run_id,
                            seller_key,
                            'PROFILE',
                            quality,
                            profile.to_dict(),
                        )
                    except BrowserClosed:
                        raise
                    except AccessBlocked as exc:
                        quality = ContourQuality(
                            Contour.PROFILE,
                            True,
                            ContourState.UNKNOWN,
                            False,
                            'ACCESS_ISSUE',
                            access_issue=True,
                            warnings=[str(exc)],
                        )
                        qualities['PROFILE'] = quality
                        self.db.save_snapshot(
                            run_id,
                            'PROFILE',
                            quality.to_dict(),
                            profile.to_dict(),
                            EXTRACTION_SEMANTIC_VERSION,
                        )
                    except Exception as exc:
                        log(
                            logger, logging.ERROR, 'PARSER', 'Profile collection failed',
                            run_id=run_id, contour='PROFILE', operation='collect_profile',
                            url=seller_url, reason=repr(exc),
                        )
                        quality = ContourQuality(
                            Contour.PROFILE, True, ContourState.FAILED, False,
                            'TECHNICAL_ERROR', warnings=[repr(exc)],
                        )
                        qualities['PROFILE'] = quality
                        self.db.save_snapshot(
                            run_id, 'PROFILE', quality.to_dict(), profile.to_dict(),
                            EXTRACTION_SEMANTIC_VERSION,
                        )

                if cfg.collect_visuals:
                    try:
                        storefront = run_dir / 'seller' / 'storefront.png'
                        if not storefront.exists():
                            if session.page.url != seller_url:
                                session.goto(seller_url)
                            else:
                                session.assert_access()
                            session.screenshot(storefront, True)
                        self.db.save_visual(
                            run_id,
                            'seller',
                            seller_key,
                            'storefront',
                            str(storefront.relative_to(run_dir)).replace('\\', '/'),
                            None,
                            None,
                            {},
                        )
                    except BrowserClosed:
                        raise
                    except Exception as exc:
                        log(
                            logger,
                            logging.ERROR,
                            'VISUAL',
                            'Storefront screenshot failed',
                            run_id=run_id,
                            contour='VISUAL',
                            entity=seller_key,
                            url=seller_url,
                            reason=repr(exc),
                        )

                # CATALOG
                existing_catalog = self.db.snapshot_for_run(run_id, 'CATALOG') if resume_run_id else None
                if existing_catalog and self.db.snapshot_locked(existing_catalog['snapshot_id']):
                    catalog_items = [
                        CatalogItem.from_dict(item)
                        for item in _snapshot_data(existing_catalog).get('items', [])
                    ]
                    qualities['CATALOG'] = _quality_from_snapshot(existing_catalog)
                    log(
                        logger,
                        logging.INFO,
                        'DATABASE',
                        'Reused immutable authoritative CATALOG snapshot during resume',
                        run_id=run_id,
                        contour='CATALOG',
                        snapshot_id=existing_catalog['snapshot_id'],
                    )
                else:
                    try:
                        if session.page.url != seller_url:
                            session.goto(seller_url)
                        seed = (
                            [CatalogItem.from_dict(item) for item in self.db.catalog_item_dicts(run_id)]
                            if resume_run_id
                            else []
                        )
                        self.db.save_checkpoint(
                            run_id,
                            'catalog',
                            {'phase': 'starting', 'seed_count': len(seed)},
                        )
                        catalog_target, catalog_context_confirmed, catalog_route_source = enter_catalog_context(
                            session, seller_url, profile.active_items_displayed
                        )
                        profile = refresh_seller_identity(profile, session.page, seller_url)
                        if profile.identity_quality == "HIGH":
                            self.db.upsert_seller(profile.seller_key, seller_url, profile.seller_id.value, profile.identity_quality)
                            if profile.seller_key != seller_key:
                                self.db.conn.execute('UPDATE runs SET seller_key=? WHERE run_id=?', (profile.seller_key, run_id))
                                self.db.conn.commit()
                                seller_key = profile.seller_key
                                self.db.save_seller_obs(run_id, profile.to_dict())
                        catalog_items, quality, _, _ = crawl_catalog(
                            session,
                            profile.active_items_displayed,
                            cfg,
                            lambda data: self.db.save_checkpoint(run_id, 'catalog', data),
                            seed_items=seed,
                        )
                        quality.diagnostics["route_source"] = catalog_route_source
                        quality.diagnostics["catalog_context_confirmed"] = catalog_context_confirmed
                        quality = _force_seller_identity_safety(quality, profile)
                        log(
                            logger,
                            logging.INFO,
                            'CATALOG',
                            f'Catalog crawl stopped with {len(catalog_items)} unique item(s)',
                            run_id=run_id,
                            contour='CATALOG',
                            reason=quality.stop_reason.value if quality.stop_reason else 'UNKNOWN',
                        )
                        if cfg.collect_visuals and catalog_items:
                            self._capture_catalog_visuals(
                                session,
                                run_dir,
                                run_id,
                                seller_key,
                                catalog_items,
                                logger,
                            )
                        for item in catalog_items:
                            self.db.save_item(run_id, item.item_id, item.to_dict())
                        qualities['CATALOG'] = quality
                        if quality.state != ContourState.COMPLETE or quality.structural_ambiguity:
                            self._capture_debug_dom(session, run_dir, run_id, 'CATALOG', logger)
                        self._save_snapshot_and_history(
                            logger,
                            run_id,
                            seller_key,
                            'CATALOG',
                            quality,
                            {'run_id': run_id, 'items': [item.to_dict() for item in catalog_items]},
                        )
                        if quality.state == ContourState.COMPLETE:
                            self.db.clear_checkpoint(run_id, 'catalog')
                    except BrowserClosed:
                        raise
                    except AccessBlocked as exc:
                        quality = ContourQuality(
                            Contour.CATALOG,
                            True,
                            ContourState.UNKNOWN,
                            False,
                            'ACCESS_ISSUE',
                            access_issue=True,
                            warnings=[str(exc)],
                        )
                        qualities['CATALOG'] = quality
                        self.db.save_snapshot(
                            run_id,
                            'CATALOG',
                            quality.to_dict(),
                            {'run_id': run_id, 'items': [item.to_dict() for item in catalog_items]},
                            EXTRACTION_SEMANTIC_VERSION,
                        )
                    except Exception as exc:
                        log(
                            logger,
                            logging.ERROR,
                            'CATALOG',
                            'Catalog failure',
                            run_id=run_id,
                            contour='CATALOG',
                            operation='crawl',
                            url=seller_url,
                            reason=repr(exc),
                        )
                        quality = ContourQuality(
                            Contour.CATALOG,
                            True,
                            ContourState.FAILED,
                            False,
                            'TECHNICAL_ERROR',
                            warnings=[repr(exc)],
                        )
                        qualities['CATALOG'] = quality
                        self.db.save_snapshot(
                            run_id,
                            'CATALOG',
                            quality.to_dict(),
                            {'run_id': run_id, 'items': [item.to_dict() for item in catalog_items]},
                            EXTRACTION_SEMANTIC_VERSION,
                        )

                # DETAILS
                if details_mode == '0':
                    quality = ContourQuality(
                        Contour.DETAILS,
                        False,
                        ContourState.NOT_REQUESTED,
                        False,
                        'NOT_REQUESTED',
                    )
                    qualities['DETAILS'] = quality
                    self.db.save_snapshot(
                        run_id,
                        'DETAILS',
                        quality.to_dict(),
                        {'run_id': run_id, 'items': []},
                        EXTRACTION_SEMANTIC_VERSION,
                    )
                else:
                    existing_details = self.db.snapshot_for_run(run_id, 'DETAILS') if resume_run_id else None
                    if existing_details and self.db.snapshot_locked(existing_details['snapshot_id']):
                        details = [
                            DetailedItem.from_dict(item)
                            for item in _snapshot_data(existing_details).get('items', [])
                        ]
                        qualities['DETAILS'] = _quality_from_snapshot(existing_details)
                    else:
                        selected = (
                            catalog_items
                            if details_mode == 'all'
                            else representative_sample(catalog_items, n)
                        )
                        existing_detail_map = {
                            item['item_id']: DetailedItem.from_dict(item)
                            for item in self.db.detailed_item_dicts(run_id)
                        }
                        failure_count = 0
                        for index, item in enumerate(selected):
                            self.db.save_checkpoint(
                                run_id,
                                'detailed_items',
                                {
                                    'index': index,
                                    'item_id': item.item_id,
                                    'selected_ids': [selected_item.item_id for selected_item in selected],
                                },
                            )
                            if item.item_id in existing_detail_map:
                                details.append(existing_detail_map[item.item_id])
                                continue
                            try:
                                detail = None
                                last_detail_exc = None
                                for detail_attempt in range(1, cfg.detail_item_retries + 2):
                                    try:
                                        detail = extract_detailed_item(session, item, run_dir, cfg)
                                        break
                                    except BrowserClosed:
                                        raise
                                    except (AccessBlocked, NavigationFailed) as detail_exc:
                                        last_detail_exc = detail_exc
                                        retryable = (
                                            isinstance(detail_exc, NavigationFailed)
                                            or "could not be confirmed" in str(detail_exc).lower()
                                        )
                                        if not retryable or detail_attempt >= cfg.detail_item_retries + 1:
                                            raise
                                        log(
                                            logger, logging.WARNING, 'ITEM',
                                            'Transient detail navigation/access issue; retrying item',
                                            run_id=run_id, contour='DETAILS', operation='detail_retry',
                                            entity=item.item_id, url=item.item_url,
                                            reason=f'attempt={detail_attempt}/{cfg.detail_item_retries + 1}; {detail_exc}',
                                        )
                                        try:
                                            session.page.wait_for_timeout(int(cfg.navigation_retry_delay_seconds * 1000))
                                        except Exception:
                                            pass
                                if detail is None:
                                    raise last_detail_exc or RuntimeError('detail extraction returned no result')
                                # Copy/link listing-card evidence into the item directory.
                                source_card = run_dir / 'catalog' / 'cards' / f'{item.item_id}.png'
                                if source_card.exists():
                                    import shutil

                                    destination = (
                                        run_dir
                                        / 'detailed_items'
                                        / item.item_id
                                        / 'listing_card.png'
                                    )
                                    shutil.copy2(source_card, destination)
                                    relative = str(destination.relative_to(run_dir)).replace('\\', '/')
                                    if relative not in detail.evidence_files:
                                        detail.evidence_files.append(relative)

                                if cfg.collect_visuals:
                                    if detail.item_screenshot:
                                        self.db.save_visual(
                                            run_id,
                                            'item',
                                            item.item_id,
                                            'item_view',
                                            detail.item_screenshot,
                                            None,
                                            None,
                                            {},
                                        )
                                    if detail.cover_file:
                                        cover_path = run_dir / detail.cover_file
                                        cover_hash = None
                                        try:
                                            cover_hash = hash_file(cover_path)
                                        except Exception as exc:
                                            log(
                                                logger, logging.WARNING, 'VISUAL',
                                                'Detail cover hash failed',
                                                run_id=run_id, contour='VISUAL',
                                                operation='hash_detail_cover', entity=item.item_id,
                                                url=item.item_url, reason=f'{type(exc).__name__}: {exc}',
                                            )
                                        self.db.save_visual(
                                            run_id,
                                            'item',
                                            item.item_id,
                                            'detail_cover',
                                            detail.cover_file,
                                            cover_hash,
                                            HASH_METHOD if cover_hash else None,
                                            {},
                                        )
                                    gallery_paths = []
                                    for gallery_index, relative in enumerate(
                                        detail.gallery_files, 1
                                    ):
                                        gallery_path = run_dir / relative
                                        gallery_paths.append(gallery_path)
                                        try:
                                            visual_hash = hash_file(gallery_path)
                                        except Exception as exc:
                                            visual_hash = None
                                            log(
                                                logger, logging.WARNING, 'VISUAL',
                                                'Gallery image hash failed',
                                                run_id=run_id, contour='VISUAL',
                                                operation='hash_gallery_image', entity=item.item_id,
                                                url=item.item_url, reason=f'{type(exc).__name__}: {exc}',
                                            )
                                        self.db.save_visual(
                                            run_id,
                                            'item',
                                            item.item_id,
                                            f'gallery_{gallery_index:03d}',
                                            relative,
                                            visual_hash,
                                            HASH_METHOD if visual_hash else None,
                                            {'gallery_index': gallery_index},
                                        )
                                    if gallery_paths:
                                        sheet = (
                                            run_dir
                                            / 'detailed_items'
                                            / item.item_id
                                            / 'contact_sheet.jpg'
                                        )
                                        if contact_sheet(gallery_paths, sheet):
                                            relative = str(sheet.relative_to(run_dir)).replace('\\', '/')
                                            if relative not in detail.evidence_files:
                                                detail.evidence_files.append(relative)
                                            self.db.save_visual(
                                                run_id,
                                                'item',
                                                item.item_id,
                                                'contact_sheet',
                                                relative,
                                                None,
                                                None,
                                                {'photos': len(gallery_paths)},
                                            )
                                if cfg.debug and any(
                                    obs.state == ObservationState.UNKNOWN
                                    for obs in (detail.description_full, detail.characteristics, detail.commercial_terms_text, detail.photo_count_total)
                                ):
                                    self._capture_debug_dom(session, run_dir, run_id, 'DETAILS', logger)
                                details.append(detail)
                                self.db.save_detailed_item(
                                    run_id, item.item_id, detail.to_dict()
                                )
                                log(
                                    logger,
                                    logging.INFO,
                                    'ITEM',
                                    'Detailed item captured',
                                    run_id=run_id,
                                    contour='DETAILS',
                                    entity=item.item_id,
                                    url=item.item_url,
                                )
                            except BrowserClosed:
                                raise
                            except AccessBlocked as exc:
                                failure_count += 1
                                log(
                                    logger,
                                    logging.WARNING,
                                    'ACCESS_CHECK',
                                    str(exc),
                                    run_id=run_id,
                                    contour='DETAILS',
                                    entity=item.item_id,
                                    url=item.item_url,
                                )
                                # One inaccessible item is not evidence that subsequent selected items
                                # are inaccessible. Preserve the failure and continue the sample.
                            except Exception as exc:
                                failure_count += 1
                                log(
                                    logger,
                                    logging.ERROR,
                                    'ITEM',
                                    'Detailed item extraction failed',
                                    run_id=run_id,
                                    contour='DETAILS',
                                    operation='extract_detailed_item',
                                    entity=item.item_id,
                                    url=item.item_url,
                                    reason=repr(exc),
                                )
                            time.sleep(cfg.delay_between_item_pages)

                        # Deduplicate resume-loaded/current details deterministically by selected order.
                        by_id = {detail.item_id: detail for detail in details}
                        details = [by_id[item.item_id] for item in selected if item.item_id in by_id]
                        catalog_complete = (
                            qualities.get('CATALOG') is not None
                            and qualities['CATALOG'].state == ContourState.COMPLETE
                        )
                        complete = (
                            catalog_complete
                            and len(details) == len(selected)
                            and failure_count == 0
                        )
                        state = (
                            ContourState.COMPLETE
                            if complete
                            else (
                                ContourState.PARTIAL
                                if details or selected or not catalog_complete
                                else ContourState.FAILED
                            )
                        )
                        stable_selected_identities = all(
                            item.identity_quality in {'NATIVE', 'URL_ID'} for item in selected
                        )
                        detail_history_eligible = (
                            complete
                            and profile.identity_quality == 'HIGH'
                            and stable_selected_identities
                        )
                        detail_history_reason = (
                            'ALL_SELECTED_ITEMS_PROCESSED'
                            if detail_history_eligible
                            else (
                                'ITEM_IDENTITY_NOT_STABLE_ENOUGH_FOR_HISTORY'
                                if complete and not stable_selected_identities
                                else (
                                    'SELLER_IDENTITY_LOW'
                                    if complete and profile.identity_quality != 'HIGH'
                                    else 'DETAIL_EXTRACTION_INCOMPLETE'
                                )
                            )
                        )
                        quality = ContourQuality(
                            Contour.DETAILS,
                            True,
                            state,
                            detail_history_eligible,
                            detail_history_reason,
                            expected_count=len(selected),
                            expected_count_state=ObservationState.KNOWN,
                            collected_unique_count=len(details),
                            parsed_count=len(details),
                            failed_count=failure_count,
                            coverage_pct=(
                                100.0
                                if len(selected) == 0
                                else round(len(details) / len(selected) * 100, 2)
                            ),
                            completion_evidence=(
                                ['ALL_SELECTED_ITEMS_PROCESSED'] if complete else []
                            ),
                            diagnostics={
                                'catalog_complete': catalog_complete,
                                'selected_count': len(selected),
                                'processed_count': len(details),
                                'failure_count': failure_count,
                                'stable_selected_identities': stable_selected_identities,
                                'gallery_total_unknown_count': sum(1 for detail in details if detail.photo_count_total.state == ObservationState.UNKNOWN),
                                'description_unknown_count': sum(1 for detail in details if detail.description_full.state == ObservationState.UNKNOWN),
                                'characteristics_unknown_count': sum(1 for detail in details if detail.characteristics.state == ObservationState.UNKNOWN),
                            },
                        )
                        qualities['DETAILS'] = quality
                        self._save_snapshot_and_history(
                            logger,
                            run_id,
                            seller_key,
                            'DETAILS',
                            quality,
                            {
                                'run_id': run_id,
                                'items': [detail.to_dict() for detail in details],
                                'sampling_method': (
                                    ALGORITHM_VERSION if details_mode == 'N' else details_mode
                                ),
                                'selected_ids': [item.item_id for item in selected],
                            },
                        )
                        if complete:
                            self.db.clear_checkpoint(run_id, 'detailed_items')

                # REVIEWS
                if cfg.collect_reviews:
                    existing_reviews = self.db.snapshot_for_run(run_id, 'REVIEWS') if resume_run_id else None
                    if existing_reviews and self.db.snapshot_locked(existing_reviews['snapshot_id']):
                        reviews = [
                            Review.from_dict(review)
                            for review in _snapshot_data(existing_reviews).get('reviews', [])
                        ]
                        qualities['REVIEWS'] = _quality_from_snapshot(existing_reviews)
                    else:
                        try:
                            seed_reviews = (
                                [Review.from_dict(review) for review in self.db.review_dicts(run_id)]
                                if resume_run_id
                                else []
                            )
                            self.db.save_checkpoint(
                                run_id,
                                'reviews',
                                {'phase': 'starting', 'seed_count': len(seed_reviews)},
                            )
                            reviews, quality = crawl_reviews(
                                session,
                                seller_url,
                                profile.reviews_displayed,
                                cfg,
                                lambda data: self.db.save_checkpoint(run_id, 'reviews', data),
                                seed_reviews=seed_reviews,
                                seller_name=(profile.seller_name.value if profile.seller_name.state == ObservationState.KNOWN else None),
                            )
                            quality = _force_seller_identity_safety(quality, profile)
                            log(
                                logger, logging.INFO, 'REVIEWS',
                                'Reviews crawl finished',
                                run_id=run_id, contour='REVIEWS', operation='crawl_reviews',
                                entity=seller_key, url=seller_url,
                                reason=f'state={quality.state.value}; stop={quality.stop_reason.value if quality.stop_reason else None}; collected={len(reviews)}; failed={quality.failed_count}',
                            )
                            if cfg.collect_visuals:
                                self._capture_review_visuals(
                                    session,
                                    run_dir,
                                    run_id,
                                    seller_key,
                                    reviews,
                                    logger,
                                )
                            for review in reviews:
                                self.db.save_review(run_id, review.review_key, review.to_dict())
                            qualities['REVIEWS'] = quality
                            if quality.state != ContourState.COMPLETE or quality.structural_ambiguity:
                                self._capture_debug_dom(session, run_dir, run_id, 'REVIEWS', logger)
                            self._save_snapshot_and_history(
                                logger,
                                run_id,
                                seller_key,
                                'REVIEWS',
                                quality,
                                {
                                    'run_id': run_id,
                                    'reviews': [review.to_dict() for review in reviews],
                                },
                            )
                            if quality.state == ContourState.COMPLETE:
                                self.db.clear_checkpoint(run_id, 'reviews')
                        except BrowserClosed:
                            raise
                        except AccessBlocked as exc:
                            quality = ContourQuality(
                                Contour.REVIEWS,
                                True,
                                ContourState.UNKNOWN,
                                False,
                                'ACCESS_ISSUE',
                                access_issue=True,
                                warnings=[str(exc)],
                            )
                            qualities['REVIEWS'] = quality
                            self.db.save_snapshot(
                                run_id,
                                'REVIEWS',
                                quality.to_dict(),
                                {
                                    'run_id': run_id,
                                    'reviews': [review.to_dict() for review in reviews],
                                },
                                EXTRACTION_SEMANTIC_VERSION,
                            )
                        except Exception as exc:
                            log(
                                logger, logging.ERROR, 'REVIEWS', 'Reviews collection failed',
                                run_id=run_id, contour='REVIEWS', operation='crawl_reviews',
                                entity=seller_key, url=seller_url, reason=repr(exc),
                            )
                            quality = ContourQuality(
                                Contour.REVIEWS, True, ContourState.FAILED, False,
                                'TECHNICAL_ERROR', warnings=[repr(exc)],
                            )
                            qualities['REVIEWS'] = quality
                            self.db.save_snapshot(
                                run_id, 'REVIEWS', quality.to_dict(),
                                {'run_id': run_id, 'reviews': [review.to_dict() for review in reviews]},
                                EXTRACTION_SEMANTIC_VERSION,
                            )
                else:
                    quality = ContourQuality(
                        Contour.REVIEWS,
                        False,
                        ContourState.NOT_REQUESTED,
                        False,
                        'NOT_REQUESTED',
                    )
                    qualities['REVIEWS'] = quality
                    self.db.save_snapshot(
                        run_id,
                        'REVIEWS',
                        quality.to_dict(),
                        {'run_id': run_id, 'reviews': []},
                        EXTRACTION_SEMANTIC_VERSION,
                    )

                # VISUAL: evaluate only after all evidence attempts and persist comparable observations.
                visual_rows = [
                    dict(row)
                    for row in self.db.conn.execute(
                        'SELECT * FROM visual_observations WHERE run_id=?', (run_id,)
                    ).fetchall()
                ]
                existing_visual = self.db.snapshot_for_run(run_id, 'VISUAL') if resume_run_id else None
                if existing_visual and self.db.snapshot_locked(existing_visual['snapshot_id']):
                    qualities['VISUAL'] = _quality_from_snapshot(existing_visual)
                else:
                    visual_quality = self._visual_quality(
                        profile,
                        catalog_items,
                        details,
                        reviews,
                        qualities,
                        visual_rows,
                    )
                    qualities['VISUAL'] = visual_quality
                    self._save_snapshot_and_history(
                        logger,
                        run_id,
                        seller_key,
                        'VISUAL',
                        visual_quality,
                        {
                            'run_id': run_id,
                            'observations': visual_rows,
                        },
                    )
                    if visual_quality.state == ContourState.COMPLETE:
                        self.db.clear_checkpoint(run_id, 'visual_downloads')

            self.db.update_run(run_id, RunState.COMPLETED.value, finished=True)
        except BrowserClosed as exc:
            self.db.update_run(
                run_id,
                RunState.ABORTED.value,
                finished=True,
                error=f'BROWSER_CLOSED: {exc}',
            )
            log(
                logger, logging.WARNING, 'ACCESS_CHECK',
                'Run aborted because the interactive browser was closed',
                run_id=run_id, operation='orchestrator', reason=repr(exc),
            )
            raise
        except KeyboardInterrupt:
            self.db.update_run(
                run_id,
                RunState.ABORTED.value,
                finished=True,
                error='USER_ABORT',
            )
            raise
        except Exception as exc:
            self.db.update_run(
                run_id,
                RunState.FAILED.value,
                finished=True,
                error=repr(exc),
            )
            log(
                logger,
                logging.ERROR,
                'DATABASE',
                'Run failed',
                run_id=run_id,
                operation='orchestrator',
                reason=repr(exc),
            )
            raise

        try:
            run_row = dict(self.db.get_run(run_id))
            history = []
            for row in self.db.history_for_run(run_id):
                event = json.loads(row['event_json'])
                event['current_snapshot_id'] = row['current_snapshot_id']
                event['reference_snapshot_id'] = row['reference_snapshot_id']
                history.append(event)
            visual_rows = [
                dict(row)
                for row in self.db.conn.execute(
                    'SELECT * FROM visual_observations WHERE run_id=?', (run_id,)
                ).fetchall()
            ]
            zip_path, manifest = export_research_pack(
                run_dir,
                run_row,
                profile.to_dict(),
                {key: value.to_dict() for key, value in qualities.items()},
                [item.to_dict() for item in catalog_items],
                [detail.to_dict() for detail in details],
                [review.to_dict() for review in reviews],
                history,
                requested,
                ALGORITHM_VERSION if details_mode == 'N' else details_mode,
                visual_rows,
                cfg.visual_duplicate_distance,
                visual_change_distance=cfg.visual_change_distance,
            )
            log(
                logger,
                logging.INFO if manifest['pack_valid'] else logging.ERROR,
                'EXPORT',
                f"Research pack created pack_valid={manifest['pack_valid']} research_ready={manifest['research_ready']}",
                run_id=run_id,
                operation='export_research_pack',
                entity=str(zip_path),
                reason=';'.join(manifest.get('export_errors', [])) or 'OK',
            )
        except Exception as exc:
            self.db.update_run(
                run_id,
                RunState.FAILED.value,
                finished=True,
                error=f'EXPORT_FAILED: {exc!r}',
            )
            log(
                logger,
                logging.ERROR,
                'EXPORT',
                'Research pack export failed',
                run_id=run_id,
                operation='export_research_pack',
                reason=repr(exc),
            )
            raise

        return {
            'run_id': run_id,
            'seller_key': seller_key,
            'run_dir': str(run_dir),
            'zip_path': str(zip_path),
            'manifest': manifest,
            'qualities': {key: value.to_dict() for key, value in qualities.items()},
        }

    def _collect_preserving_scope(self, seller_url: str, scope: dict, resume_run_id=None):
        old_reviews = self.cfg.collect_reviews
        old_visuals = self.cfg.collect_visuals
        try:
            self.cfg.collect_reviews = bool(scope.get('REVIEWS', old_reviews))
            self.cfg.collect_visuals = bool(scope.get('VISUAL', old_visuals))
            mode = scope.get('DETAILS_MODE') or ('N' if scope.get('DETAILS') else '0')
            n = scope.get('DETAILS_N', self.cfg.effective_details_n())
            return self.collect(seller_url, mode, n, resume_run_id=resume_run_id)
        finally:
            self.cfg.collect_reviews = old_reviews
            self.cfg.collect_visuals = old_visuals

    def resume(self, run_id: str):
        row = self.db.get_run(run_id)
        if not row:
            raise ValueError(f'Run not found: {run_id}')
        seller = self.db.conn.execute(
            'SELECT * FROM sellers WHERE seller_key=?', (row['seller_key'],)
        ).fetchone()
        if not seller:
            raise ValueError(f'Seller for run {run_id} not found')
        seller_url = seller['seller_url']
        scope = json.loads(row['requested_scope_json'])

        checkpoints = self.db.conn.execute(
            'SELECT updated_at FROM checkpoints WHERE run_id=? ORDER BY updated_at DESC',
            (run_id,),
        ).fetchall()
        if row['status'] == RunState.COMPLETED.value and not checkpoints:
            raise ValueError('Completed run has no resumable checkpoint; start a new run instead')

        # A historical run may never be resumed on top of a newer authoritative reference.
        newer_reference = self.db.conn.execute(
            """
            SELECT 1
            FROM reference_snapshots rs
            JOIN contour_snapshots cs ON cs.snapshot_id=rs.snapshot_id
            JOIN runs rr ON rr.run_id=cs.run_id
            WHERE rs.seller_key=? AND rr.started_at>? AND rr.run_id<>?
            LIMIT 1
            """,
            (row['seller_key'], row['started_at'], run_id),
        ).fetchone()

        anchor = (
            checkpoints[0]['updated_at']
            if checkpoints
            else (row['resumed_at'] or row['finished_at'] or row['started_at'])
        )
        age_minutes = (
            datetime.now(timezone.utc) - datetime.fromisoformat(anchor)
        ).total_seconds() / 60
        force_new = bool(newer_reference) or age_minutes > self.cfg.resume_freshness_minutes
        if force_new:
            reason = (
                'NEWER_REFERENCE_EXISTS'
                if newer_reference
                else (
                    f'STALE_CHECKPOINT age={age_minutes:.1f}m > '
                    f'freshness={self.cfg.resume_freshness_minutes}m'
                )
            )
            if row['status'] != RunState.COMPLETED.value:
                self.db.update_run(
                    run_id,
                    RunState.ABORTED.value,
                    finished=True,
                    error=reason,
                )
            else:
                self.db.update_run(run_id, RunState.COMPLETED.value, error=reason)
            return self._collect_preserving_scope(seller_url, scope, resume_run_id=None)
        return self._collect_preserving_scope(seller_url, scope, resume_run_id=run_id)

    def batch(
        self,
        sellers_file: str,
        details_mode: str | None = None,
        n: int | None = None,
        progress_cb=None,
    ):
        path = Path(sellers_file)
        if not path.exists():
            raise ValueError(f'sellers file not found: {sellers_file}')
        urls: list[str] = []
        seen_urls: set[str] = set()
        for raw in path.read_text(encoding='utf-8').splitlines():
            value = raw.strip().strip('<>\"\'')
            if not value or value.startswith('#'):
                continue
            if value.lower().startswith(('avito.ru/', 'www.avito.ru/')):
                value = 'https://' + value
            key = value.rstrip('/')
            if key in seen_urls:
                continue
            seen_urls.add(key)
            urls.append(value)
        if not urls:
            raise ValueError(f'sellers file contains no seller URLs: {sellers_file}')
        results = []
        total = len(urls)
        for index, url in enumerate(urls, 1):
            if progress_cb:
                progress_cb({'event': 'start', 'index': index, 'total': total, 'seller': url})
            current_run_id = None

            def lifecycle(event: dict) -> None:
                nonlocal current_run_id
                if event.get('run_id'):
                    current_run_id = event['run_id']
                if progress_cb:
                    progress_cb({
                        'index': index,
                        'total': total,
                        'seller': url,
                        **event,
                    })

            try:
                import inspect
                collect_params = inspect.signature(self.collect).parameters
                if 'lifecycle_cb' in collect_params:
                    result = self.collect(url, details_mode, n, lifecycle_cb=lifecycle)
                else:
                    # Compatibility for test doubles / third-party wrappers built against <=3.5.0.
                    result = self.collect(url, details_mode, n)
                current_run_id = result.get('run_id') or current_run_id
                row = {
                    'seller': url,
                    'run_id': current_run_id,
                    'run_status': 'COMPLETED',
                    'contour_states': {
                        key: value['state'] for key, value in result['qualities'].items()
                    },
                    'research_ready': result['manifest']['research_ready'],
                    'output_path': result['zip_path'],
                    'error': None,
                }
                results.append(row)
                if progress_cb:
                    progress_cb({'event': 'done', 'index': index, 'total': total, **row})
            except Exception as exc:
                row = {
                    'seller': url,
                    'run_id': current_run_id,
                    'run_status': 'FAILED',
                    'contour_states': {},
                    'research_ready': False,
                    'output_path': None,
                    'error': repr(exc),
                }
                results.append(row)
                if progress_cb:
                    progress_cb({'event': 'done', 'index': index, 'total': total, **row})
        timestamp = datetime.now(timezone.utc).isoformat().replace(':', '').replace('-', '').replace('+', '_').replace('.', '_')
        output = Path(self.cfg.output_dir) / f'batch_summary_{timestamp}.json'
        output.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(results, ensure_ascii=False, indent=2)
        output.write_text(payload, encoding='utf-8')
        # Stable convenience path for the GUI/user, while timestamped summaries remain immutable.
        output_root = Path(self.cfg.output_dir)
        (output_root / 'batch_summary.json').write_text(payload, encoding='utf-8')

        # Produce one clean transport archive for exactly this batch.  It contains only the batch
        # summary/manifest and each seller's already-validated research pack, never unrelated run
        # folders, browser profile, DB/WAL or previous outputs.
        import zipfile
        safe_stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        batch_zip = output_root / f'batch_{safe_stamp}.zip'
        manifest = {
            'collector_version': __version__,
            'extraction_semantic_version': EXTRACTION_SEMANTIC_VERSION,
            'created_at': datetime.now(timezone.utc).isoformat(),
            'seller_count': len(results),
            'results': results,
        }
        with zipfile.ZipFile(batch_zip, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('batch_summary.json', payload)
            zf.writestr('batch_manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
            for idx, row in enumerate(results, 1):
                pack = row.get('output_path')
                if not pack:
                    continue
                import os
                pack_path = Path(str(pack).replace('\\', os.sep))
                if pack_path.exists() and pack_path.is_file():
                    run_id = pack_path.parent.name
                    zf.write(pack_path, f'sellers/{idx:03d}_{run_id}/competitor_research_pack.zip')
        latest = output_root / 'batch_latest.zip'
        latest.write_bytes(batch_zip.read_bytes())
        self.last_batch_bundle_path = batch_zip
        return results, output

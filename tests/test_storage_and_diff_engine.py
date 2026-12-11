"""M3 unit tests: SQLite WAL state storage, baseline first-run, dual-track diff, and anti-miss transactions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from strategy_monitor.core.collectors import CollectionBatch
from strategy_monitor.core.diff_engine import (
    DualTrackDiffEngine,
    canonicalize_url,
    compute_title_hash,
)
from strategy_monitor.core.storage import StateStorage
from strategy_monitor.models import (
    AppChangeKind,
    AppState,
    ConfidenceTier,
    PlatformName,
    RawItem,
    RunMode,
    RunStatus,
    SeverityLevel,
    SourceFetchStatus,
    SourceHealthRecord,
    SourceLayer,
)

T0 = datetime(2026, 12, 11, 8, 0, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(days=1)
T2 = T0 + timedelta(days=2)


def _make_article(
    *,
    title: str,
    url: str,
    source_id: str = "l1_baijing_rss",
    source_name: str = "白鲸出海 RSS",
    layer: SourceLayer = SourceLayer.L1,
    confidence: ConfidenceTier = ConfidenceTier.L2_AUTHORITATIVE,
    published_at: datetime | None = T0,
    fetched_at: datetime = T0,
    platforms: list[PlatformName] | None = None,
) -> RawItem:
    return RawItem(
        source_id=source_id,
        source_name=source_name,
        layer=layer,
        confidence_tier=confidence,
        title=title,
        url=url,
        published_at=published_at,
        fetched_at=fetched_at,
        summary=title,
        matched_platforms=platforms or [],
    )


def _make_seven_baseline_apps(captured_at: datetime = T0) -> list[AppState]:
    """Build baseline snapshots for all 7 locked L3 core Apps across the 5 platforms."""
    return [
        AppState(
            source_id="l3_itunes_tiktok_shop_seller_us",
            source_name="TikTok Shop Seller Center (iOS US)",
            track_id=1591003012,
            platform=PlatformName.TIKTOK_SHOP,
            track_name="TikTok Shop Seller Center",
            version="12.0.0",
            release_notes="We're frequently updating the app in order to give you the best experience.",
            is_boilerplate=True,
            captured_at=captured_at,
        ),
        AppState(
            source_id="l3_itunes_lazada_sg",
            source_name="Lazada 消费者主端 (iOS SG)",
            track_id=785385147,
            platform=PlatformName.LAZADA,
            track_name="Lazada | All Shipping On Us",
            version="8.12.0",
            release_notes="Don't miss out — Lazada 12.12 Sale!",
            is_boilerplate=False,
            captured_at=captured_at,
        ),
        AppState(
            source_id="l3_itunes_lazada_seller_sg",
            source_name="Lazada Seller Center (iOS SG)",
            track_id=1315605408,
            platform=PlatformName.LAZADA,
            track_name="Lazada Seller Center",
            version="3.58.1",
            release_notes="Bug fixes, performance optimization, and improved user experience",
            is_boilerplate=True,
            captured_at=captured_at,
        ),
        AppState(
            source_id="l3_itunes_temu_us",
            source_name="Temu 消费者主端 (iOS US)",
            track_id=1641486558,
            platform=PlatformName.TEMU,
            track_name="Temu: Shop Like a Billionaire",
            version="5.3.0",
            release_notes="We're committed to providing you with the best shopping experience!",
            is_boilerplate=True,
            captured_at=captured_at,
        ),
        AppState(
            source_id="l3_itunes_shein_us",
            source_name="SHEIN 消费者主端 (iOS US)",
            track_id=878577184,
            platform=PlatformName.SHEIN,
            track_name="SHEIN - Shopping Online",
            version="15.8.2",
            release_notes="1. Bug fixes 2. New trend discovery feed",
            is_boilerplate=False,
            captured_at=captured_at,
        ),
        AppState(
            source_id="l3_itunes_shopee_sg",
            source_name="Shopee 消费者主端 (iOS SG)",
            track_id=959840394,
            platform=PlatformName.SHOPEE,
            track_name="Shopee SG",
            version="3.87.12",
            release_notes="Bug fixes and stability improvements",
            is_boilerplate=True,
            captured_at=captured_at,
        ),
        AppState(
            source_id="l3_itunes_shopee_seller_sg",
            source_name="Shopee Seller Center (iOS SG)",
            track_id=6749287561,
            platform=PlatformName.SHOPEE,
            track_name="Shopee Seller Center",
            version="3.62.76",
            release_notes="- Improved communication channels between sellers and customers.",
            is_boilerplate=False,
            captured_at=captured_at,
        ),
    ]


# ---------------------------------------------------------------------------
# 1. URL canonicalization & title SHA-256 fingerprint tests
# ---------------------------------------------------------------------------


def test_url_canonicalization_strips_tracking_params_and_normalizes() -> None:
    u1 = "HTTPS://Example.COM:443/news/post-101/?utm_source=rss&spm=1001.2014&id=7&b=2&a=1#top"
    u2 = "https://example.com/news/post-101?a=1&b=2&id=7&fbclid=IwAR999&utm_campaign=daily"
    assert canonicalize_url(u1) == "https://example.com/news/post-101?a=1&b=2&id=7"
    assert canonicalize_url(u1) == canonicalize_url(u2)


def test_title_hash_normalizes_fullwidth_case_and_punctuation() -> None:
    t1 = "TikTok Shop：美区调整 12.12 跨境佣金政策！"
    t2 = "  ｔｉｋｔｏｋ　ｓｈｏｐ - 美区调整１２.１２跨境佣金政策 "
    assert compute_title_hash(t1) == compute_title_hash(t2)
    assert compute_title_hash(t1) != compute_title_hash("Shopee 美区调整 12.12 跨境佣金政策")


# ---------------------------------------------------------------------------
# 2. First-run baseline detection, WAL mode, and dry-run isolation
# ---------------------------------------------------------------------------


def test_first_run_baseline_wal_mode_and_dry_run_isolation(tmp_path: Path) -> None:
    storage = StateStorage(tmp_path / "db" / "state.sqlite3")
    storage.initialize()

    assert storage.get_journal_mode() == "wal"
    assert storage.has_completed_baseline() is False

    engine = DualTrackDiffEngine(storage)
    batch = CollectionBatch(
        articles=[
            _make_article(
                title="36氪出海｜Temu 半托管扩大欧洲仓配补贴",
                url="https://www.letschuhai.com/b8ef1023",
                source_id="l1_letschuhai_html",
                published_at=None,  # 36Kr Chuhai has no explicit published_at
                platforms=[PlatformName.TEMU],
            ),
            _make_article(
                title="SHEIN 开通美国至墨西哥直邮通道",
                url="https://www.egainnews.com/post/100",
                platforms=[PlatformName.SHEIN],
            ),
        ],
        app_states=_make_seven_baseline_apps(T0),
        source_health=[
            SourceHealthRecord(
                source_id="l1_baijing_rss",
                source_name="白鲸出海 RSS",
                layer=SourceLayer.L1,
                status=SourceFetchStatus.OK,
                raw_count=2,
                kept_count=2,
            )
        ],
        collected_at=T0,
    )

    # Dry-run before baseline must NOT establish baseline or write fingerprints
    dry_bundle = engine.compute_diff(batch, dry_run=True)
    assert dry_bundle.run_mode == RunMode.DRY_RUN
    assert all(d.change_kind == AppChangeKind.BASELINE for d in dry_bundle.app_diffs)
    dry_run_rec = storage.start_run(mode=RunMode.DRY_RUN, started_at=T0)
    storage.commit_run_state(dry_run_rec.run_id, dry_bundle, finished_at=T0)

    assert storage.has_completed_baseline() is False
    assert storage.count_seen_articles() == 0
    assert storage.count_app_snapshots() == 0

    # Real first run -> RunMode.BASELINE
    base_bundle = engine.compute_diff(batch, dry_run=False)
    assert base_bundle.run_mode == RunMode.BASELINE
    assert len(base_bundle.new_articles) == 2
    assert len(base_bundle.app_diffs) == 7
    assert all(d.change_kind == AppChangeKind.BASELINE for d in base_bundle.app_diffs)

    base_run = storage.start_run(mode=RunMode.BASELINE, started_at=T0)
    done_base = storage.commit_run_state(
        base_run.run_id,
        base_bundle,
        email_sent=True,
        archive_dir="data/archives/2026-12-11",
        finished_at=T0,
    )
    assert done_base.status == RunStatus.COMPLETED
    assert done_base.new_article_count == 2
    assert done_base.app_change_count == 0
    assert storage.has_completed_baseline() is True
    assert storage.count_seen_articles() == 2
    assert storage.count_app_snapshots() == 7

    # Second run immediately transitions to RunMode.INCREMENTAL
    mode_next, is_base_next = engine.determine_run_mode(dry_run=False)
    assert mode_next == RunMode.INCREMENTAL
    assert is_base_next is False


# ---------------------------------------------------------------------------
# 3. Dual-fingerprint article deduplication (historical + intra-batch)
# ---------------------------------------------------------------------------


def test_incremental_article_dual_fingerprint_and_intra_batch_dedup(tmp_path: Path) -> None:
    storage = StateStorage(tmp_path / "state.sqlite3")
    storage.initialize()
    engine = DualTrackDiffEngine(storage)

    # Establish baseline with 2 seen articles
    base_batch = CollectionBatch(
        articles=[
            _make_article(
                title="TikTok Shop 美区调整跨境佣金费率",
                url="https://www.baijing.cn/article/1001",
                platforms=[PlatformName.TIKTOK_SHOP],
            ),
            _make_article(
                title="Shopee 东南亚大促免运门槛下调",
                url="https://www.egainnews.com/article/2002",
                platforms=[PlatformName.SHOPEE],
            ),
        ],
        app_states=[],
        collected_at=T0,
    )
    base_run = storage.start_run(mode=RunMode.BASELINE, started_at=T0)
    storage.commit_run_state(base_run.run_id, engine.compute_diff(base_batch), finished_at=T0)

    # Incremental batch containing:
    # 1) Same URL as baseline with utm_* & spm tracking params -> filtered as duplicate
    # 2) Different URL from baseline, but exact normalized title hash -> filtered as duplicate
    # 3) Fresh event reported identically by L2 media AND L1 official source in same batch ->
    #    deduplicated to 1 item while upgrading confidence_tier to L1_官方实锤
    # 4) Different media outlet reporting same topic with DIFFERENT headline & URL ->
    #    preserved so M4 LLM merges events and keeps both links!
    inc_batch = CollectionBatch(
        articles=[
            _make_article(
                title="完全不同的标题但指向已读链接",
                url="https://www.baijing.cn/article/1001/?utm_source=wechat&spm=a21",
            ),
            _make_article(
                title="  shopee：东南亚大促免运门槛下调！ ",
                url="https://mirror-media.example.com/repost/999",
            ),
            _make_article(
                title="SHEIN Strengthens Marketplace Seller Compliance in EU",
                url="https://media.example.com/shein-eu",
                confidence=ConfidenceTier.L2_AUTHORITATIVE,
                platforms=[PlatformName.SHEIN],
            ),
            _make_article(
                title="SHEIN Strengthens Marketplace Seller Compliance in EU!",
                url="https://www.sheingroup.com/newsroom/shein-eu",
                layer=SourceLayer.L2,
                confidence=ConfidenceTier.L1_OFFICIAL,
                platforms=[PlatformName.SHEIN],
            ),
            _make_article(
                title="欧盟合规新规落地：希音升级第三方平台卖家培训体系",
                url="https://www.baijing.cn/article/shein-eu-analysis",
                confidence=ConfidenceTier.L2_AUTHORITATIVE,
                platforms=[PlatformName.SHEIN],
            ),
        ],
        app_states=[],
        collected_at=T1,
    )

    inc_bundle = engine.compute_diff(inc_batch)
    assert inc_bundle.run_mode == RunMode.INCREMENTAL
    assert inc_bundle.duplicate_count == 3
    assert len(inc_bundle.new_articles) == 2

    by_title = {item.title: item for item in inc_bundle.new_articles}
    # Intra-batch duplicate kept the L1_官方实锤 official Newsroom version!
    official_kept = [
        a for a in inc_bundle.new_articles if "sheingroup.com" in a.canonical_url
    ]
    assert len(official_kept) == 1
    assert official_kept[0].confidence_tier == ConfidenceTier.L1_OFFICIAL
    # Distinct Chinese analysis article with different headline & URL also kept for LLM merge
    assert "欧盟合规新规落地：希音升级第三方平台卖家培训体系" in by_title


# ---------------------------------------------------------------------------
# 4. L3 7 Core Apps three-field fine-grained Diff & pure-bugfix folding
# ---------------------------------------------------------------------------


def test_l3_seven_apps_three_field_diff_and_bugfix_folding(tmp_path: Path) -> None:
    storage = StateStorage(tmp_path / "state.sqlite3")
    storage.initialize()
    engine = DualTrackDiffEngine(storage)

    # Run 1: Commit baseline for all 7 core Apps
    base_apps = _make_seven_baseline_apps(T0)
    r1 = storage.start_run(mode=RunMode.BASELINE, started_at=T0)
    storage.commit_run_state(
        r1.run_id,
        engine.compute_diff(CollectionBatch(articles=[], app_states=base_apps, collected_at=T0)),
        finished_at=T0,
    )
    assert storage.count_app_snapshots() == 7

    # Run 2: Mutate specific fields across the 7 Apps
    day2_apps = [app.model_copy(update={"captured_at": T1}) for app in base_apps]
    by_id = {app.source_id: idx for idx, app in enumerate(day2_apps)}

    # Case A: Shopee consumer app changes ONLY trackName (e.g. campaign title) -> SUBSTANTIVE
    day2_apps[by_id["l3_itunes_shopee_sg"]] = day2_apps[
        by_id["l3_itunes_shopee_sg"]
    ].model_copy(update={"track_name": "Shopee 12.12 Birthday Sale"})

    # Case B: Lazada consumer app bumps version + substantive releaseNotes -> SUBSTANTIVE
    day2_apps[by_id["l3_itunes_lazada_sg"]] = day2_apps[
        by_id["l3_itunes_lazada_sg"]
    ].model_copy(
        update={
            "version": "8.13.0",
            "release_notes": "New cross-border Choice subsidy & LazFlash vouchers!",
            "is_boilerplate": False,
        }
    )

    # Case C: Shopee Seller Center updates substantive releaseNotes without version change -> SUBSTANTIVE
    day2_apps[by_id["l3_itunes_shopee_seller_sg"]] = day2_apps[
        by_id["l3_itunes_shopee_seller_sg"]
    ].model_copy(
        update={
            "release_notes": "- Added AI listing localization & commission fee breakdown tool.",
            "is_boilerplate": False,
        }
    )

    # Case D: Lazada Seller Center bumps version with pure-bugfix boilerplate notes -> ROUTINE_BUGFIX
    day2_apps[by_id["l3_itunes_lazada_seller_sg"]] = day2_apps[
        by_id["l3_itunes_lazada_seller_sg"]
    ].model_copy(
        update={
            "version": "3.58.2",
            "release_notes": "Bug fixes, performance optimization, and improved user experience",
            "is_boilerplate": True,
        }
    )

    # Remaining 3 Apps (TikTok Shop Seller, Temu, SHEIN) stay completely unchanged
    bundle2 = engine.compute_diff(
        CollectionBatch(articles=[], app_states=day2_apps, collected_at=T1)
    )
    assert bundle2.run_mode == RunMode.INCREMENTAL
    diff_by_id = {d.source_id: d for d in bundle2.app_diffs}

    assert diff_by_id["l3_itunes_shopee_sg"].change_kind == AppChangeKind.SUBSTANTIVE
    assert diff_by_id["l3_itunes_shopee_sg"].changed_fields == ["track_name"]

    assert diff_by_id["l3_itunes_lazada_sg"].change_kind == AppChangeKind.SUBSTANTIVE
    assert set(diff_by_id["l3_itunes_lazada_sg"].changed_fields) == {"version", "release_notes"}

    assert diff_by_id["l3_itunes_shopee_seller_sg"].change_kind == AppChangeKind.SUBSTANTIVE
    assert diff_by_id["l3_itunes_shopee_seller_sg"].changed_fields == ["release_notes"]

    assert diff_by_id["l3_itunes_lazada_seller_sg"].change_kind == AppChangeKind.ROUTINE_BUGFIX
    assert diff_by_id["l3_itunes_lazada_seller_sg"].changed_fields == ["version"]

    for unchanged_id in (
        "l3_itunes_tiktok_shop_seller_us",
        "l3_itunes_temu_us",
        "l3_itunes_shein_us",
    ):
        assert diff_by_id[unchanged_id].change_kind == AppChangeKind.UNCHANGED

    assert len(bundle2.substantive_app_diffs) == 3
    assert len(bundle2.routine_app_diffs) == 1

    # Commit Run 2 -> only the 4 changed Apps insert new snapshot rows (7 + 4 = 11)
    r2 = storage.start_run(mode=RunMode.INCREMENTAL, started_at=T1)
    rec2 = storage.commit_run_state(
        r2.run_id,
        bundle2,
        highest_severity=SeverityLevel.P1,
        finished_at=T1,
    )
    assert rec2.app_change_count == 4
    assert storage.count_app_snapshots() == 11

    # Run 3 with identical day2_apps -> all 7 Apps are now UNCHANGED (no repeated noise)
    bundle3 = engine.compute_diff(
        CollectionBatch(articles=[], app_states=day2_apps, collected_at=T2)
    )
    assert all(d.change_kind == AppChangeKind.UNCHANGED for d in bundle3.app_diffs)


# ---------------------------------------------------------------------------
# 5. Transactional anti-miss guarantee tests (失败不推进基线)
# ---------------------------------------------------------------------------


def test_failed_run_never_advances_baseline_or_loses_incremental_signals(
    tmp_path: Path,
) -> None:
    storage = StateStorage(tmp_path / "state.sqlite3")
    storage.initialize()
    engine = DualTrackDiffEngine(storage)

    # 1. First run fails mid-way (e.g., baseline email SMTP error) -> baseline NOT established
    initial_batch = CollectionBatch(
        articles=[
            _make_article(
                title="TikTok Shop 东南亚站点佣金调整公告",
                url="https://newsroom.tiktok.com/sea-commission",
            )
        ],
        app_states=_make_seven_baseline_apps(T0),
        collected_at=T0,
    )
    r1_fail = storage.start_run(mode=RunMode.BASELINE, started_at=T0)
    _ = engine.compute_diff(initial_batch)
    failed_rec = storage.fail_run(
        r1_fail.run_id, error_summary="SMTPAuthenticationError", finished_at=T0
    )
    assert failed_rec.status == RunStatus.FAILED
    assert storage.has_completed_baseline() is False
    assert storage.count_seen_articles() == 0
    assert storage.count_app_snapshots() == 0

    # Retry first run -> succeeds and commits baseline
    r1_ok = storage.start_run(mode=RunMode.BASELINE, started_at=T0)
    b1_ok = engine.compute_diff(initial_batch)
    assert b1_ok.run_mode == RunMode.BASELINE
    storage.commit_run_state(r1_ok.run_id, b1_ok, finished_at=T0)
    assert storage.has_completed_baseline() is True

    # 2. Incremental run detects P0 breaking news + App update, then LLM API fails!
    updated_apps = _make_seven_baseline_apps(T1)
    updated_apps[0] = updated_apps[0].model_copy(
        update={
            "version": "13.0.0",
            "release_notes": "New US semi-managed seller onboarding & FBT subsidy dashboard",
            "is_boilerplate": False,
        }
    )
    breaking_batch = CollectionBatch(
        articles=[
            _make_article(
                title="重磅：美国 T86 小额豁免关税新规正式落地",
                url="https://www.baijing.cn/t86-breaking",
            )
        ],
        app_states=updated_apps,
        collected_at=T1,
    )

    r2_fail = storage.start_run(mode=RunMode.INCREMENTAL, started_at=T1)
    b2_before_crash = engine.compute_diff(breaking_batch)
    assert len(b2_before_crash.new_articles) == 1
    assert len(b2_before_crash.substantive_app_diffs) == 1

    # Simulate LLM failure -> mark run failed without committing state
    storage.fail_run(r2_fail.run_id, error_summary="LLM API quota exceeded", finished_at=T1)
    assert storage.count_seen_articles() == 1
    assert storage.count_app_snapshots() == 7

    # 3. Subsequent retry MUST still detect both the T86 article and the v13.0.0 App update!
    b2_retry = engine.compute_diff(breaking_batch)
    assert b2_retry.run_mode == RunMode.INCREMENTAL
    assert len(b2_retry.new_articles) == 1
    assert b2_retry.new_articles[0].title == "重磅：美国 T86 小额豁免关税新规正式落地"
    assert len(b2_retry.substantive_app_diffs) == 1
    assert b2_retry.substantive_app_diffs[0].current.version == "13.0.0"

    # 4. Atomic rollback inside commit_run_state if an invalid payload triggers an exception
    r_corrupt = storage.start_run(mode=RunMode.INCREMENTAL, started_at=T2)
    corrupt_item = _make_article(
        title="未计算指纹的异常条目",
        url="https://www.baijing.cn/unfingerprinted",
    )  # article_uid / canonical_url / title_hash are empty -> raises ValueError mid-transaction
    corrupt_bundle = b2_retry.model_copy(
        update={"new_articles": [b2_retry.new_articles[0], corrupt_item]}
    )
    with pytest.raises(ValueError, match="missing computed fingerprints"):
        storage.commit_run_state(r_corrupt.run_id, corrupt_bundle, finished_at=T2)

    # Verify first article in corrupt_bundle was rolled back too (atomicity)
    assert storage.count_seen_articles() == 1
    assert storage.get_run(r_corrupt.run_id).status == RunStatus.RUNNING

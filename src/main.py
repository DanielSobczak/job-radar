"""CLI orchestrator — entry point for Job Radar.

Supports multiple profiles via --profile flag. Each profile has its own
config, database, and reports directory.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

from src.description_hydration import (
    SPARSE_DESCRIPTION_THRESHOLD,
    description_text_length,
    merge_hydrated_description,
    should_hydrate_description,
)
from src.models import CandidateJob, RawJob
from src.providers.ats_resolvers import SINGLE_JOB_FETCHERS
from src.providers import PROVIDER_REGISTRY, ProviderContext
from src.duplicates import collapse_candidates
from src.prefilter import IGNORED_COMPANY_REASON, ignored_company_names, prefilter
from src.reporter import (
    print_candidates,
    print_results,
    print_stats,
    print_scan_summary,
    send_telegram,
    write_report,
)
from src.llm import LLMConfigError, check_scoring_config, load_model_overrides, sdk_logger_names
from src.log_file import attach_file_log
from src.scorer import score_jobs
from src.store import Store

logger = logging.getLogger("job_radar")
LEGACY_ARCHIVE_MIN_DAYS = 90


def setup_logging(verbose: bool = False) -> None:
    """Configure logging for the application."""
    level = logging.DEBUG if verbose else logging.INFO
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    datefmt = "%H:%M:%S"
    logging.basicConfig(level=level, format=fmt, datefmt=datefmt, stream=sys.stderr)
    # Quiet noisy libraries
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    for name in sdk_logger_names():
        logging.getLogger(name).setLevel(logging.WARNING)
    log_path = attach_file_log()
    if log_path:
        logger.info("Pipeline started (argv=%s); debug log at %s", sys.argv[1:], log_path)


def load_config(profile_dir: Path) -> dict[str, Any]:
    """Load search_config.yaml from the profile directory."""
    config_path = profile_dir / "search_config.yaml"
    if not config_path.exists():
        logger.error("Profile config not found: %s", config_path)
        sys.exit(1)

    with open(config_path, encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}

    logger.debug("Loaded config from %s", config_path)
    return config


def load_companies(profile_dir: Path) -> dict[str, list[dict[str, str]]]:
    """Load companies.yaml from the profile directory."""
    companies_path = profile_dir / "companies.yaml"
    if not companies_path.exists():
        logger.error("Companies config not found: %s", companies_path)
        sys.exit(1)

    with open(companies_path, encoding="utf-8") as f:
        companies = yaml.safe_load(f) or {}

    total = sum(len(v) for v in companies.values())
    logger.info("Loaded %d companies from %s", total, companies_path)
    return companies


def load_profile_doc(profile_dir: Path) -> str:
    """Load profile_doc.md from the profile directory."""
    doc_path = profile_dir / "profile_doc.md"
    if not doc_path.exists():
        logger.error("Profile doc not found: %s", doc_path)
        sys.exit(1)

    return doc_path.read_text(encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Job Radar — personalized job monitor powered by an LLM",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
  python src/main.py                          # Daily scan (default profile)
  python src/main.py --profile android-dev    # Scan with a different profile
  python src/main.py --dry-run -v             # Collect & filter only, verbose
  python src/main.py --history 7              # Show last 7 days of scores
  python src/main.py --stats                  # Database statistics
  python src/main.py --open 42               # Open job #42 in browser
  python src/main.py --mark-applied 42       # Track application for job #42
""",
    )

    parser.add_argument(
        "--profile", "-p", type=str, default="default",
        help="Profile name (loads profiles/<name>/). Default: 'default'",
    )
    parser.add_argument(
        "--source", nargs="+", default=["aggregator", "local"],
        help="Data source provider name(s) (e.g. 'aggregator', 'local'). Must match registered providers.",
    )
    parser.add_argument(
        "--json-progress", action="store_true",
        help="Output structured JSON progress lines (for web UI)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Collect and filter only, skip LLM scoring",
    )
    parser.add_argument(
        "--slow", action="store_true",
        help="Run providers in a slower, more conservative mode for large scans",
    )
    parser.add_argument(
        "--rescore", action="store_true",
        help="Re-score previously scored jobs",
    )
    parser.add_argument(
        "--rescore-scope",
        choices=["all", "failed_recent", "unscored_new", "recent_scored"],
        default="all",
        help="Scope for --rescore. Default: all",
    )
    parser.add_argument(
        "--rescore-days", type=int, default=7,
        help="Lookback window for recent rescore scopes. Default: 7",
    )
    parser.add_argument(
        "--history", type=int, metavar="DAYS",
        help="Show scored jobs from last N days",
    )
    parser.add_argument(
        "--stats", action="store_true",
        help="Show database statistics",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true",
        help="Verbose logging",
    )
    parser.add_argument(
        "--min-score", type=int, default=50,
        help="Minimum score to display (default: 50)",
    )
    parser.add_argument(
        "--open", type=int, metavar="JOB_ID",
        help="Open a job URL in browser",
    )
    parser.add_argument(
        "--mark-applied", type=int, metavar="JOB_ID",
        help="Track an application for a job",
    )
    parser.add_argument(
        "--dismiss", type=int, metavar="JOB_ID",
        help="Dismiss a job",
    )
    parser.add_argument(
        "--archived", action="store_true",
        help="Show archived jobs that disappeared from ATS feeds",
    )
    parser.add_argument(
        "--job-id", type=int,
        help="Target a specific job ID for the operation",
    )

    return parser


import time

# ... (inside run() function usually, but I'll define it locally or use simple variables)
class PipelineTimer:
    def __init__(self):
        self.start_time = time.time()
        self.stage_start_time = time.time()
    
    def reset_stage(self):
        self.stage_start_time = time.time()
    
    def get_stage_duration(self):
        return time.time() - self.stage_start_time
        
    def get_total_duration(self):
        return time.time() - self.start_time

def format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes = int(seconds // 60)
    rem_seconds = int(seconds % 60)
    return f"{minutes}m {rem_seconds}s"


def emit_progress(step: int, name: str, detail: str = "", stats: dict | None = None, duration: float | None = None) -> None:
    """Emit structured progress for web UI."""
    import json as _json
    msg: dict = {"progress": {"step": step, "name": name}}
    if detail:
        msg["progress"]["detail"] = detail
    if stats:
        msg["progress"]["stats"] = stats
    if duration is not None:
        msg["progress"]["duration"] = duration
    print(_json.dumps(msg), flush=True)


def _advance_metadata_boundary(
    store: Store,
    *,
    current_key: str,
    previous_key: str,
) -> None:
    """Shift the current metadata timestamp into the previous slot before updating it."""
    previous_value = store.get_metadata(current_key)
    if previous_value:
        store.set_metadata(previous_key, previous_value)
    store.set_metadata(current_key, datetime.utcnow().isoformat())


async def run() -> None:
    """Main entry point — runs the full pipeline or handles subcommands."""
    # Load .env early
    load_dotenv()

    timer = PipelineTimer()

    parser = build_parser()
    args = parser.parse_args()

    setup_logging(args.verbose)

    # Resolve profile paths
    profile_dir = Path("profiles") / args.profile
    if not profile_dir.exists():
        logger.error("Profile directory not found: %s", profile_dir)
        print(f"\n  ✗ Profile '{args.profile}' not found at {profile_dir}/")
        print(f"    Available profiles: {', '.join(p.name for p in Path('profiles').iterdir() if p.is_dir()) if Path('profiles').exists() else 'none'}")
        sys.exit(1)

    db_path = f"data/{args.profile}.db"
    store = Store(db_path)

    logger.info("Profile: %s | DB: %s", args.profile, db_path)

    def mark_collection_completed() -> None:
        _advance_metadata_boundary(
            store,
            current_key="last_collection_run_at",
            previous_key="previous_collection_run_at",
        )

    # ── Subcommands (no collection needed) ──────────────────────────

    if args.stats:
        stats = store.get_stats()
        print_stats(stats)
        return

    if args.history is not None:
        scored = store.get_recent_scored(days=args.history, min_score=args.min_score)
        print_results(scored, title=f"Job Radar — Last {args.history} Days")
        return

    if args.open is not None:
        job = store.get_job_by_id(args.open)
        if job:
            print(f"\n  Opening: {job.title} @ {job.company_name}")
            print(f"  URL: {job.url}\n")
            webbrowser.open(job.url)
        else:
            print(f"\n  ✗ Job #{args.open} not found\n")
        return

    if args.mark_applied is not None:
        if store.update_application_status(args.mark_applied, "applied"):
            job = store.get_job_by_id(args.mark_applied)
            name = f"{job.title} @ {job.company_name}" if job else f"#{args.mark_applied}"
            print(f"\n  ✓ Tracked application: {name}\n")
        else:
            print(f"\n  ✗ Job #{args.mark_applied} not found\n")
        return

    if args.dismiss is not None:
        if store.update_status(args.dismiss, "dismissed"):
            job = store.get_job_by_id(args.dismiss)
            name = f"{job.title} @ {job.company_name}" if job else f"#{args.dismiss}"
            print(f"\n  ✓ Dismissed: {name}\n")
        else:
            print(f"\n  ✗ Job #{args.dismiss} not found\n")
        return

    if args.archived:
        archived_jobs = store.get_archived(days=30)
        print_results(archived_jobs, title="Job Radar — Archived Jobs")
        return

    if args.job_id and not (args.rescore or args.open or args.mark_applied or args.dismiss):
        # If ONLY job_id is provided, default to 'show' or 'rescore' depending on case
        # But for pipeline use, we usually want it with --rescore.
        pass

    # ── Full pipeline ───────────────────────────────────────────────

    config = load_config(profile_dir)
    runtime_config = dict(config.get("runtime", {})) if isinstance(config.get("runtime", {}), dict) else {}
    runtime_config["slow_mode"] = bool(args.slow or runtime_config.get("slow_mode"))
    config = {**config, "runtime": runtime_config}
    profile_doc = load_profile_doc(profile_dir)
    keywords_config = config.get("keywords", {})

    scoring_step = 1 if args.rescore else 4
    done_step = 2 if args.rescore else 5

    # A run that will score checks its AI setup first, before any Job Provider is called.
    if not args.dry_run:
        try:
            check_scoring_config(
                profile_model=config.get("scoring", {}).get("model"),
                settings_overrides=load_model_overrides(store),
            )
        except LLMConfigError as error:
            error_msg = f"{error} Run stopped before fetching."
            logger.error(error_msg)
            if args.json_progress:
                emit_progress(scoring_step, "Error", error_msg)
            sys.exit(1)

    skip_collection = bool(args.job_id or args.rescore)
    aggregator_requested = not skip_collection and "aggregator" in args.source
    aggregator_version = None

    # If targeting a single job ID, we skip collection and pre-filtering
    if args.job_id:
        logger.info("Targeting single job ID: %d", args.job_id)
        job = store.get_job_by_id(args.job_id)
        if not job:
            logger.error("Job #%d not found", args.job_id)
            sys.exit(1)
        
        # Convert ScoredJob back to CandidateJob for the pipeline
        candidates_raw = [CandidateJob(
            db_id=job.db_id,
            ats_platform=job.ats_platform,
            company_slug=job.company_slug,
            company_name=job.company_name,
            job_id=job.job_id,
            title=job.title,
            location=job.location,
            company_metadata=job.company_metadata,
            location_metadata=job.location_metadata,
            url=job.url,
            description=job.description,
            posted_at=job.posted_at,
            first_seen_at=job.first_seen_at
        )]
        raw_jobs = candidates_raw # For stats
        new_jobs_count = 0
        companies_scanned = "single-job"
    elif args.rescore:
        raw_jobs = []
        new_jobs_count = 0
        companies_scanned = "rescore-all"
        
    if skip_collection:
        # Skip collection stages in JSON progress
        if args.json_progress and not args.rescore:
            target_str = "single-job target"
            emit_progress(1, "Collecting", f"Skipping collection ({target_str})")
            emit_progress(2, "Deduplicating", f"Skipping deduplication ({target_str})")
        
    def p_callback(current, total, prefix=""):
        if args.json_progress:
            emit_progress(1, "Collecting", f"{prefix}{current}/{total}", duration=timer.get_stage_duration())

    def pre_p_callback(current, total, step=3, name="Pre-filtering", prefix=""):
        if args.json_progress:
            emit_progress(step, name, f"{prefix}{current}/{total}", duration=timer.get_stage_duration())

    if not skip_collection:
        companies = load_companies(profile_dir)
        ctx = ProviderContext(
            companies=companies,
            profile_dir=profile_dir,
            config=config,
            is_known_job=store.is_known_job,
        )

        logger.info("Step 1: Collecting jobs (sources=%s)...", args.source)
        raw_jobs = []
        
        for source_name in args.source:
            if source_name not in PROVIDER_REGISTRY:
                logger.error("Unknown source '%s'. Available: %s", source_name, list(PROVIDER_REGISTRY))
                continue

            provider = PROVIDER_REGISTRY[source_name]
            logger.info("Source '%s': Fetching jobs...", provider.name)
            
            provider_jobs = await provider.fetch_jobs(
                ctx,
                progress_callback=lambda c, t, p_name=provider.display_name: p_callback(c, t, f"[{p_name}] "),
            )
            
            if source_name == "aggregator":
                last_updated = getattr(provider, "last_updated", "unknown")
                aggregator_version = last_updated if last_updated != "unknown" else None
            
            logger.info("Source '%s': %d jobs fetched", provider.name, len(provider_jobs))
            for job in provider_jobs:
                job.collection_provider = source_name
            raw_jobs.extend(provider_jobs)

        # Soft pre-filter (Title/Loc) to avoid bloating DB
        if args.json_progress:
            emit_progress(1, "Collecting", f"Filtering {len(raw_jobs)} raw candidates...")

        survivors, rejected = prefilter(
            raw_jobs, keywords_config,
            progress_callback=lambda c, t: pre_p_callback(c, t, step=1, name="Collecting"),
        )
        for rj, reason in rejected:
            rj.status = "dismissed"
            rj.dismissal_reason = reason

        all_to_save = survivors + [j for j, _ in rejected]
        if args.json_progress:
            emit_progress(2, "Deduplicating", f"Saving {len(all_to_save)} jobs...", duration=timer.get_stage_duration())
        new_jobs_count = store.upsert_jobs(
            all_to_save,
            progress_callback=(
                lambda phase, current, total: emit_progress(
                    2,
                    "Deduplicating",
                    f"{phase} ({current}/{total})",
                    duration=timer.get_stage_duration(),
                )
            ) if args.json_progress else None,
        )
        if args.json_progress:
            emit_progress(2, "Deduplicating", f"{new_jobs_count} new jobs identified", duration=timer.get_stage_duration())
        logger.info("Found %d new jobs (from %d raw)", new_jobs_count, len(raw_jobs))

        # Apply Ignored Companies to saved postings before new postings are read.
        store.apply_ignored_companies(ignored_company_names(keywords_config))

        companies_scanned = ", ".join(args.source)
        timer.reset_stage()

    if aggregator_version is not None:
        archive_after_days = int(runtime_config.get("archive_after_days", 14))
        store.archive_stale_jobs(
            stale_days=archive_after_days,
            collection_provider="aggregator",
            legacy_stale_days=max(archive_after_days, LEGACY_ARCHIVE_MIN_DAYS),
        )
        store.set_metadata("aggregator_version", aggregator_version)

    aggregator_incomplete = aggregator_requested and aggregator_version is None
    warnings: list[str] = []
    if aggregator_incomplete:
        warning = "Aggregator refresh incomplete. Archiving skipped."
        logger.warning(warning)
        warnings.append(warning)
    if not skip_collection and not aggregator_incomplete:
        mark_collection_completed()

    # 3. Pre-filter
    # If we have a single targeted job, we use it directly
    if args.job_id:
        pass # Already populated in candidates_raw
    elif args.rescore:
        candidates_raw = store.get_jobs_for_rescore(
            scope=args.rescore_scope,
            days=args.rescore_days,
        )
        logger.info(
            "Scoring/rescoring %d persisted jobs (scope=%s, days=%d)",
            len(candidates_raw),
            args.rescore_scope,
            args.rescore_days,
        )
    else:
        # Convert new RawJobs to CandidateJobs via the store
        candidates_raw = store.get_all_new_jobs()
        logger.info("Found %d unscored jobs for filtering", len(candidates_raw))
        
    if not args.rescore:
        # Providers like aggregator/remotive/remoteok/hackernews may need description hydration
        if candidates_raw:
            original_descriptions = {
                j.db_id: j.description
                for j in candidates_raw
                if j.db_id is not None
            }

            # Hydrate missing and sparse descriptions so short HN comments can be enriched.
            to_fetch = [j for j in candidates_raw if should_hydrate_description(j)]
            if to_fetch:
                from src.fetcher import populate_descriptions
                
                def desc_p_callback(curr, tot):
                    if args.json_progress:
                        emit_progress(3, "Pre-filtering", f"Fetching Descriptions: {curr}/{tot}", duration=timer.get_stage_duration())
                
                # This updates the objects in-place
                await populate_descriptions(to_fetch, progress_callback=desc_p_callback)
                
                # Persist successfully fetched descriptions to DB for future UI/detail views
                for j in to_fetch:
                    if j.description:
                        if j.ats_platform in SINGLE_JOB_FETCHERS:
                            merged_description = j.description
                        else:
                            merged_description = merge_hydrated_description(
                                original_descriptions.get(j.db_id, ""),
                                j.description,
                            )
                        j.description = merged_description
                        store.refresh_job_from_resolved_fetch(
                            j.db_id,
                            RawJob(
                                ats_platform=j.ats_platform,
                                company_slug=j.company_slug,
                                company_name=j.company_name,
                                job_id=j.job_id,
                                title=j.title,
                                location=j.location,
                                url=j.url,
                                description=merged_description,
                                posted_at=j.posted_at,
                                fetched_at=datetime.utcnow().isoformat(),
                                company_metadata=j.company_metadata,
                                location_metadata=j.location_metadata,
                                salary=j.salary,
                                salary_min=j.salary_min,
                                salary_max=j.salary_max,
                                salary_currency=j.salary_currency,
                            ),
                        )

            # Filter out jobs that still have no description (fetch failed)
            # We skip these as the LLM fits will be poor without content.
            to_dismiss_no_desc = [
                j.db_id
                for j in candidates_raw
                if description_text_length(j.description) == 0
            ]
            if to_dismiss_no_desc:
                logger.info("Dismissing %d jobs due to missing descriptions", len(to_dismiss_no_desc))
                store.bulk_update_status(to_dismiss_no_desc, "dismissed", reason="Missing Description")
            
            candidates_raw = [j for j in candidates_raw if j.description]

        candidates, rejected = prefilter(candidates_raw, keywords_config, progress_callback=pre_p_callback)

        # Tracked postings and manual imports are never dismissed as an Ignored Company.
        ignored_rejects = [j for j, r in rejected if r == IGNORED_COMPANY_REASON and j.db_id]
        if ignored_rejects:
            info = store.get_duplicate_member_info([j.db_id for j in ignored_rejects])
            kept = {j.db_id for j in ignored_rejects if info.get(j.db_id, {}).get("protected")}
            if kept:
                candidates.extend(j for j in ignored_rejects if j.db_id in kept)
                rejected = [(j, r) for j, r in rejected if j.db_id not in kept]

        if args.json_progress:
            emit_progress(3, "Pre-filtering", f"Finalizing {len(rejected) + len(candidates)} results...")

        if rejected:
            to_dismiss_with_reasons = [(j.db_id, r) for j, r in rejected if j.db_id]
            store.bulk_update_status_with_reasons(to_dismiss_with_reasons)
        
        if args.json_progress:
            emit_progress(3, "Pre-filtering", f"{len(candidates)} candidates")
        logger.info("%d candidates after full pre-filter", len(candidates))

        if not skip_collection:
            collapsed = collapse_candidates(candidates, store, keywords_config)
            candidates = collapsed.candidates
            duplicates_found = collapsed.among_candidates
            saved_duplicates_found = collapsed.among_saved
            logger.info(
                "Found %d Duplicate Postings among this Run's candidates; %d go to scoring",
                duplicates_found,
                len(candidates),
            )
            logger.info("Found %d Duplicate Postings among saved postings", saved_duplicates_found)
    else:
        # For rescore, we skip pre-filtering entirely
        candidates = candidates_raw
        logger.info("Skipping pre-filtering for rescore run (%d candidates)", len(candidates))
        if args.json_progress:
            emit_progress(0, "Starting", "Bypassing pre-filtering for rescore")

    scan_stats = {
        "sources": companies_scanned,
        "total_market_jobs": len(raw_jobs),
        "new_jobs": new_jobs_count,
        "candidates": len(candidates),
        "total_duration": format_duration(timer.get_total_duration()),
    }
    if not skip_collection:
        scan_stats["duplicate_postings"] = duplicates_found
        scan_stats["saved_duplicate_postings"] = saved_duplicates_found
    if aggregator_requested:
        scan_stats["aggregator_sync"] = "incomplete" if aggregator_incomplete else "complete"

    def finish_run() -> None:
        store.set_metadata("last_pipeline_run_at", datetime.utcnow().isoformat())
        if args.json_progress:
            emit_progress(done_step, "Done", " ".join(warnings), stats=scan_stats, duration=timer.get_total_duration())

    # 4. Dry run — stop before scoring
    if args.dry_run:
        print_scan_summary(scan_stats)
        print_candidates(candidates, label="DRY RUN")
        if args.json_progress:
            emit_progress(scoring_step, "Skipped", "Scoring skipped (Dry Run)", duration=timer.get_stage_duration())
        finish_run()
        return

    # 5. Score with the active LLM Provider
    timer.reset_stage()
    if candidates:
        if args.json_progress:
            emit_progress(scoring_step, "Scoring", f"Starting LLM scoring for {len(candidates)} jobs", duration=timer.get_stage_duration())

        def score_p_callback(curr, tot):
            if args.json_progress:
                emit_progress(scoring_step, "Scoring", f"{curr}/{tot} processed", duration=timer.get_stage_duration())

        scoring_config = config.get("scoring", {})
        scored = await score_jobs(
            candidates,
            profile_doc,
            scoring_config,
            store,
            profile_dir=profile_dir,
            profile_config={
                "keywords": config.get("keywords", {}),
                "scoring_context": config.get("scoring_context", {}),
            },
            progress_callback=score_p_callback,
            concurrency=scoring_config.get("concurrency", 25),
            batch_size=scoring_config.get("batch_size", 5),
        )

        # 6. Report
        successful_scores = [job for job in scored if job.scoring_error is None]
        failed = [job for job in scored if job.scoring_error is not None]
        failed_count = len(failed)
        scan_stats["scored"] = len(successful_scores)
        scan_stats["scoring_failed"] = failed_count
        scan_stats["total_duration"] = format_duration(timer.get_total_duration())
        print_scan_summary(scan_stats)

        if failed_count:
            logger.warning("Scoring failed for %d jobs. Retry with --rescore --rescore-scope failed_recent.", failed_count)
            warnings.append(
                f"{failed_count} scoring attempts failed and can be retried. First error: {failed[0].scoring_error}"
            )

        good_matches = [j for j in successful_scores if j.fit_score >= args.min_score]
        good_matches.sort(key=lambda j: j.fit_score, reverse=True)
        scan_stats["good_matches"] = len(good_matches)

        print_results(good_matches)

        # Write markdown report (all scored, not just good)
        output_config = config.get("output", {})
        if successful_scores and output_config.get("markdown_report", True):
            write_report(successful_scores, profile_name=args.profile, scan_stats=scan_stats)

        # Optional Telegram
        telegram_config = output_config.get("telegram", {})
        if telegram_config.get("enabled", False):
            top_n = telegram_config.get("top_n", 5)
            await send_telegram(good_matches, top_n=top_n)
    else:
        print("\n  No new candidates today. Run --history to see past results.\n")
        scan_stats["scored"] = 0
        scan_stats["good_matches"] = 0
        scan_stats["total_duration"] = format_duration(timer.get_total_duration())
    finish_run()


def main() -> None:
    """Sync wrapper for the async entry point."""
    try:
        asyncio.run(run())
    except Exception:
        # The API discards this subprocess's output, so make sure crashes reach the log file.
        logger.exception("Pipeline crashed")
        raise


if __name__ == "__main__":
    main()

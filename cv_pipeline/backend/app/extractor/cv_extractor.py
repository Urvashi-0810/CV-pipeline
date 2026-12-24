from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from app.core.config import CV_EXTENSIONS, settings
from app.core.control import RunCancelled, checkpoint
from app.core.logger import get_logger
from app.core.models import Candidate
from app.core.state import JsonState, file_sha256, manifest_entry
from app.extractor import converter
from app.extractor.prompts import cv_extraction_system_prompt
from app.llm.client import get_llm
from app.storage.excel_store import candidate_to_row, load_candidates, upsert_rows
from app.storage.s3_store import upload_cv_to_s3
import re
import tempfile
import time
import traceback

log = get_logger("extractor")

MAX_TEXT_CHARS = 60_000   # safety cap: ~15k tokens is far more than any real CV

"""
STEP 2 - Process every CV in the CV folder:  file -> text -> LLM -> Candidate -> Excel.

For each file:
  1. Compute its SHA-256 hash. If data/state/processed_files.json says that hash
     was already extracted successfully -> skip (so re-running is cheap and safe).
  2+3. The LLM parses the resume (converter.prepare_for_llm decides what it receives):
        CV_PARSER=llm (default): PDF/image -> the original file is sent to the LLM   ("llm-file")
                                 DOCX      -> its raw text is sent                     ("docx-text")
        CV_PARSER=docling:       Docling Markdown is sent; scans fall back to the file ("docling")
  4. Validated Candidate -> one row in Excel (upsert by hash).
  5. Mark the hash as processed. Failures are recorded and retried next run.

Any text that was sent is cached in data/state/text_cache/<hash>.md so the job-fit step can
reuse it; for PDFs/images in llm mode the job-fit step attaches the original file again.
"""

@dataclass
class ExtractResult:
    found: int = 0
    extracted: int = 0
    skipped_already_done: int = 0
    failed: int = 0
    skipped_protected: int = 0       # password-protected PDFs: nobody can read them, so they aren't retried
    total_rows_in_excel: int = 0
    errors: dict[str, str] = field(default_factory=dict)
    # Per file hash: which candidate the CV joined and what it changed (talent database only)
    placements: dict[str, dict] = field(default_factory=dict)
    excel_note: Optional[str] = None
    cancelled: bool = False          # stopped by Cancel; files not reached are done by the next Extract

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def _store_in_talent_db(candidate: Candidate, digest: str, final_path: Path, mail_meta: dict, method: str,
                        provider_name: str, s3_uploaded: bool, education: Optional[str]) -> dict:
    """Write one extracted CV to Postgres and run the matching rules. Raises on failure."""
    from dataclasses import asdict
    from datetime import timezone

    from app.db.session import session_scope
    from app.storage.s3_store import key_for, relative_cv_path
    from app.talent.ingest import extracted_from_model, place_cv

    relative_path = relative_cv_path(final_path)
    manual = mail_meta.get("source") == "manual"
    try:
        mail_date = datetime.fromisoformat(mail_meta["mail_date"]) if mail_meta.get("mail_date") else None
    except ValueError:
        mail_date = None
    now = datetime.now(timezone.utc)
    parts = relative_path.split("/") if relative_path else []
    document = {
        "file_hash": digest, "file_name": final_path.name, "local_rel_path": relative_path,
        "s3_key": key_for(relative_path) if relative_path else None,
        "s3_status": "success" if s3_uploaded else "failed",
        "source_type": "manual" if manual else "mail",
        "mail_account": parts[0] if len(parts) > 1 and not manual else None,
        "mail_from": mail_meta.get("from") or None, "mail_from_name": mail_meta.get("from_name") or None,
        "mail_subject": mail_meta.get("subject") or None, "mail_date": mail_date,
        # Newer means a later mail date; a manual upload counts from when it was uploaded.
        "received_at": mail_date or now,
        "extraction_method": method, "llm": provider_name, "extracted_at": now,
    }
    with session_scope() as session:
        placement = place_cv(session, document, extracted_from_model(candidate, education))
    return asdict(placement)


def _refresh_excel(res: ExtractResult, rows: list[dict]) -> None:
    """Rebuild the Excel from Postgres once per run. Never fails the run: the CVs are already stored."""
    from app.talent.excel_export import ExcelNotMigrated, regenerate_excel
    try:
        regenerate_excel()
    except ExcelNotMigrated as e:
        # Before the historical backfill the Excel can't be rebuilt without losing rows: add to it instead.
        upsert_rows(rows)
        res.excel_note = f"Rows added to the existing Excel. {e}"
    except Exception as e:  # noqa: BLE001 - e.g. the file is open in Excel
        res.excel_note = f"The Excel was not updated: {e}"
        log.error("Excel not updated: %s", e)


def text_cache_dir() -> Path:
    d = settings.state_folder / "text_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def list_cv_files(folder: Path) -> list[Path]:
    return sorted(
        p for p in folder.rglob("*")
        if p.is_file()
        and p.suffix.lower() in CV_EXTENSIONS
    )


PROTECTED_MESSAGE = "Password-protected PDF: it can't be opened without its password, so it was skipped."


def _is_account_level_llm_error(error: Exception) -> bool:
    """Identify account-level Gemini errors that should stop the batch."""
    message = str(error).upper()

    billing_indicators = (
        "403",
        "PERMISSION_DENIED",
        "OUTSTANDING BALANCE",
        "BILLING ACCOUNT",
    )

    return any(indicator in message for indicator in billing_indicators)


class PasswordProtected(RuntimeError):
    """The PDF needs a password to open. The AI services reject such files (Gemini: 400 INVALID_ARGUMENT)."""


def _unlocked_copy(path: Path, workdir: Path) -> Optional[Path]:
    """An encrypted PDF that opens without a password, rewritten without the encryption.

    Returns None for files that aren't encrypted PDFs (they are sent as they are).
    Raises PasswordProtected when a password is really needed.
    """
    if path.suffix.lower() != ".pdf":
        return None
    from pypdf import PdfReader, PdfWriter
    try:
        reader = PdfReader(str(path))
        if not reader.is_encrypted:
            return None
        if not reader.decrypt(""):
            raise PasswordProtected(PROTECTED_MESSAGE)
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
    except PasswordProtected:
        raise
    except Exception:  # noqa: BLE001 - unreadable or damaged: let the AI try the original
        log.debug("Could not check %s for encryption", path.name, exc_info=True)
        return None
    target = workdir / path.name
    with target.open("wb") as fh:
        writer.write(fh)
    log.info("Unlocked %s (encrypted, but opens without a password)", path.name)
    return target


def extract_one(path: Path, provider: Optional[str] = None) -> tuple[Candidate, str, str]:
    """Extract one CV. Returns (candidate, method, text_sent). Raises on failure."""
    llm = get_llm(provider)
    system = cv_extraction_system_prompt()

    with tempfile.TemporaryDirectory() as workdir:
        source = _unlocked_copy(path, Path(workdir)) or path

        # 1) decide what the LLM gets: the file itself (PDF/image) or text (DOCX / Docling)
        text, file, method = converter.prepare_for_llm(source)

        # 2) the LLM parses the resume and fills the Candidate schema
        candidate = llm.extract(
            Candidate, system,
            text=f"CV CONTENT:\n\n{text[:MAX_TEXT_CHARS]}" if text.strip() else None,
            file=file,
        )
    candidate.fill_age_from_dob()
    return candidate, method, text


def run_extraction(
    provider: Optional[str] = None,
    force: bool = False,
    only_file: Optional[str] = None,
    limit: Optional[int] = None,
    progress: Optional[Callable[[int, int, str], None]] = None,
    only_paths: Optional[list[str]] = None,
) -> ExtractResult:
    """
    provider : "claude" / "gemini" / None (= .env default)
    force    : re-extract files that were already processed
    only_file: process just this file name (debugging)
    limit    : stop after N extractions (testing / cost control)
    progress : optional callback(done, total, current_file) - used by the API to show progress
    """
    settings.ensure_dirs()
    processed = JsonState(settings.state_folder / "processed_files.json")
    manifest_state = JsonState(settings.state_folder / "attachments_manifest.json")
    manifest = manifest_state.get("by_hash", {})
    provider_name = (provider or settings.llm_provider).lower()

    if only_paths is not None:
    # Process only the files produced by the current email batch.
        files = [
            Path(p)
            for p in only_paths
            if Path(p).is_file()
        ]
    elif only_file:
        files = [
            f for f in list_cv_files(settings.cv_folder)
            if f.name == only_file
        ]
    else:
        files = list_cv_files(settings.cv_folder)
    res = ExtractResult(found=len(files))
    excel_rows: list[dict] = []
    log.info("Found %d CV file(s) in %s", len(files), settings.cv_folder)

    for i, path in enumerate(files, start=1):
        try:
            checkpoint()                 # Pause waits here; Cancel stops here, keeping the CVs already done
        except RunCancelled:
            res.cancelled = True
            break
        if progress:
            progress(i - 1, len(files), path.name)
        if limit is not None and res.extracted >= limit:
            break
        digest = file_sha256(path)
        prev = processed.get(digest)
        if prev and prev.get("status") in ("ok", "skipped") and not force:
            res.skipped_already_done += 1
            continue

        log.info("Extracting %s ...", path.name)
        t0 = time.time()
        try:
            candidate, method, text = extract_one(path, provider_name)

            # Rename the merged PDF after candidate details are extracted.
            final_path = rename_cv_file(path, candidate)
            _update_manifest_path(manifest_state, digest, final_path)

            if text:
                (text_cache_dir() / f"{digest}.md").write_text(
                    text, encoding="utf-8"
                )

            row = candidate_to_row(
                candidate,
                file_name=final_path.name,
                file_hash=digest,
                mail_meta=manifest_entry(manifest, digest),
                method=method,
                provider=provider_name,
            )
            
            # Upload the final renamed CV to S3
            s3_uploaded = upload_cv_to_s3(final_path)

            # Add S3 upload status to the Excel row
            row["Uploaded to S3"] = (
                "Success" if s3_uploaded else "Failed"
            )

            if settings.database_url:
                # PostgreSQL remains the source of truth.
                placement = _store_in_talent_db(
                    candidate,
                    digest,
                    final_path,
                    manifest_entry(manifest, digest),
                    method,
                    provider_name,
                    s3_uploaded,
                    row["Education"],
                )
                res.placements[digest] = placement

            # Collect rows and write them together after this extraction batch.
            excel_rows.append(row)

            # Save extraction and S3 status in processed_files.json
            processed.set(digest, {
                "status": "ok",
                "file": final_path.name,
                "path": str(final_path),
                "method": method,
                "llm": provider_name,
                "name": candidate.full_name,
                "s3_status": "Success" if s3_uploaded else "Failed",
                "at": datetime.now().isoformat(timespec="seconds"),
            })
            res.extracted += 1
            log.info("  OK  %-30s exp=%s  (%s, %.1fs)", candidate.full_name,
                     candidate.total_experience_years, method, time.time() - t0)
            
        except PasswordProtected as e:
            # Not a failure to retry: without the password nobody can read it. Usually not a CV at all.
            res.skipped_protected += 1
            processed.set(digest, {
                "status": "skipped", "file": path.name, "reason": str(e),
                "at": datetime.now().isoformat(timespec="seconds"),
            })
            log.warning("  SKIP %s: %s", path.name, e)
        
        except Exception as e:  # noqa: BLE001
            res.failed += 1
            res.errors[path.name] = str(e)

            processed.set(digest, {
                "status": "error",
                "file": path.name,
                "error": str(e)[:500],
                "at": datetime.now().isoformat(timespec="seconds"),
            })

            if _is_account_level_llm_error(e):
                log.critical(
                    "STOPPING EXTRACTION: Account-level LLM error detected. "
                    "File: %s | Error: %s",
                    path.name,
                    e,
                )
                break

            log.error("  FAIL %s: %s", path.name, e)
            log.debug(traceback.format_exc())

        finally:
            processed.save()


    # ========================================================
    # SAVE EXCEL ONCE AFTER EACH EXTRACTION BATCH
    # ========================================================

    if excel_rows:
        if settings.database_url:
            # Rebuild Excel from PostgreSQL.
            _refresh_excel(res, excel_rows)
        else:
            # Without PostgreSQL, append/update all batch rows together.
            try:
                res.total_rows_in_excel = upsert_rows(excel_rows)
                log.info(
                    "Excel updated successfully after batch: %d candidate(s)",
                    len(excel_rows),
                )
            except Exception as exc:
                res.excel_note = f"Excel update failed: {exc}"
                log.exception("Could not update candidate Excel.")

    if progress:
        if res.failed and any(
            _is_account_level_llm_error(
                Exception(error)
            )
            for error in res.errors.values()
        ):
            progress(i, len(files), "stopped: LLM billing/permission error")
        else:
            progress(len(files), len(files), "done")

    if not res.total_rows_in_excel:
        res.total_rows_in_excel = len(load_candidates())
    log.info("Extraction done: %s", {k: v for k, v in res.as_dict().items() if k != "errors"})
    return res

def _safe_filename_part(value: object) -> str:
    """Return a Windows-safe filename component."""
    value = str(value or "").strip()
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value)
    value = re.sub(r"\s+", "_", value)
    value = re.sub(r"_+", "_", value)
    return value.strip(" ._")[:100]



def rename_cv_file(path: Path, candidate: Candidate) -> Path:
    """Rename the merged CV using position_passport_name.pdf.
    
    Missing fields are replaced with 'Unknown' so the CV is
    still renamed.
    """

    position = _safe_filename_part(
        getattr(candidate, "current_job_title", "") or ""
    )
    passport = _safe_filename_part(
        getattr(candidate, "passport_number", "") or ""
    )
    name = _safe_filename_part(
        getattr(candidate, "full_name", "") or ""
    )

    # Replace missing values with Unknown
    position = position or "Unknown"
    passport = passport or "Unknown"
    name = name or "Unknown"

    new_name = f"{position}_{passport}_{name}.pdf"
    new_path = path.with_name(new_name)

    # Do not overwrite another candidate's document.
    counter = 1
    while new_path.exists() and new_path != path:
        new_path = path.with_name(
            f"{position}_{passport}_{name}_{counter}.pdf"
        )
        counter += 1

    if new_path != path:
        path.rename(new_path)
        log.info("Renamed CV: %s -> %s", path.name, new_path.name)

    return new_path


def _update_manifest_path(manifest_state: JsonState, digest: str, final_path: Path) -> None:
    """Keep the register pointing at the renamed file, so the fetcher's duplicate check finds it."""
    entry = manifest_entry(manifest_state.get("by_hash", {}), digest)
    if not entry:
        return
    try:
        relative_path = str(final_path.relative_to(settings.cv_folder))
    except ValueError:
        relative_path = str(final_path)
    if entry.get("file") != relative_path:
        entry["file"] = relative_path
        manifest_state.save()


from __future__ import annotations

import logging
import tempfile
from pathlib import Path

from .crypto import sign_detached, sign_embedded_pdf
from .models import SigningJob, SigningResult
from .pdf_tools import stamp_pdf
from .verification import verify_file

LOG = logging.getLogger(__name__)


def run_signing_job(job: SigningJob) -> list[SigningResult]:
    results: list[SigningResult] = []
    job.stamp.normalize()
    for source in job.pdf_paths:
        output_dir = source.parent if job.save_next_to_source else job.output_dir
        output_dir.mkdir(parents=True, exist_ok=True)
        if job.signature_mode not in ("embedded", "detached"):
            raise ValueError("Неизвестный режим подписи")
        embedded = job.signature_mode == "embedded"
        final_pdf = unique_path(output_dir / f"{source.stem}-signed.pdf", paired=not embedded)
        signature_path = None if embedded else final_pdf.with_suffix(".sig")
        with tempfile.TemporaryDirectory(dir=output_dir, prefix=".pdf-signer-") as directory:
            temp = Path(directory)
            staged = temp / final_pdf.name
            stamped = temp / "stamp.pdf" if embedded else staged
            stamp_pdf(source, stamped, job.certificate, job.stamp)
            if embedded:
                sign_embedded_pdf(stamped, staged, job.certificate, reason=job.stamp.reason)
            else:
                sign_detached(staged, staged.with_suffix(".sig"), job.certificate)
            # Publish completed files only; never replace another process's result.
            final_pdf.touch(exist_ok=False)
            try:
                if signature_path:
                    signature_path.touch(exist_ok=False)
            except OSError:
                final_pdf.unlink()
                raise
            try:
                staged.replace(final_pdf)
                if signature_path:
                    staged.with_suffix(".sig").replace(signature_path)
            except OSError:
                final_pdf.unlink(missing_ok=True)
                if signature_path:
                    signature_path.unlink(missing_ok=True)
                raise

        verified = None
        message = ""
        if job.verify_after_signing:
            target = signature_path or final_pdf
            report = verify_file(target)
            verified = report.status == "VALID"
            message = report.status_description
        results.append(SigningResult(source, final_pdf, signature_path, embedded, verified, message))
    return results


def unique_path(path: Path, *, paired: bool = False) -> Path:
    for index in range(1, 10000):
        candidate = path if index == 1 else path.with_stem(f"{path.stem}-{index}")
        if not candidate.exists() and not (paired and candidate.with_suffix(".sig").exists()):
            return candidate
    raise RuntimeError(f"Cannot create unique path for {path}")

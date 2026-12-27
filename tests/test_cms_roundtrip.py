"""Exercise both PDF workflows with a disposable CMS signer, not a CSP emulator."""
import shutil
import subprocess

import pytest
from pypdf import PdfWriter

from pdf_signer_nix import crypto, verification, workflow
from pdf_signer_nix.models import Certificate, SigningJob


@pytest.mark.skipif(not shutil.which("openssl"), reason="OpenSSL CLI not installed")
@pytest.mark.parametrize("mode", ["embedded", "detached"])
def test_cms_roundtrip(mode, tmp_path, monkeypatch):
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run([
        "openssl", "req", "-newkey", "rsa:2048", "-nodes", "-x509", "-days", "1",
        "-subj", "/CN=PDF Test", "-keyout", key, "-out", cert,
    ], check=True, capture_output=True)

    def sign(source, signature, *_):
        subprocess.run([
            "openssl", "cms", "-sign", "-binary", "-in", source, "-out", signature,
            "-outform", "DER", "-signer", cert, "-inkey", key,
        ], check=True, capture_output=True)

    def verify(signature, content):
        result = subprocess.run([
            "openssl", "cms", "-verify", "-binary", "-inform", "DER", "-in", signature,
            "-content", content, "-CAfile", cert,
        ], capture_output=True)
        return result.returncode == 0, result.stderr.decode(errors="replace")

    monkeypatch.setattr(crypto, "discover_tools", lambda: crypto.ToolPaths(None, tmp_path, None))
    monkeypatch.setattr(crypto, "sign_detached", sign)
    monkeypatch.setattr(workflow, "sign_detached", sign)
    monkeypatch.setattr(verification, "verify_signature", verify)
    source = tmp_path / "Договор.pdf"
    writer = PdfWriter()
    writer.add_blank_page(595, 842)
    writer.write(str(source))
    job = SigningJob([source], tmp_path, Certificate(subject="CN=PDF Test"),
                     signature_mode=mode, verify_after_signing=True)
    result, = workflow.run_signing_job(job)
    assert result.verified, result.message
    target = result.signature_path or result.output_pdf
    assert "PDF Test" in verification.verify_file(target).certificate.subject
    data = result.output_pdf.read_bytes()
    assert data.startswith(b"%PDF-")
    result.output_pdf.write_bytes(data[:7] + (b"5" if data[7:8] != b"5" else b"6") + data[8:])
    assert verification.verify_file(target).status == "INVALID"


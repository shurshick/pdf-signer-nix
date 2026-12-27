import pytest
from pypdf import PdfReader, PdfWriter

from pdf_signer_nix import workflow
from pdf_signer_nix.models import Certificate, SigningJob, StampSettings
from pdf_signer_nix.pdf_tools import stamp_lines, stamp_pdf, wrap_stamp_lines
from pdf_signer_nix.settings import load_settings, stamp_from_payload
from pdf_signer_nix.verification import verify_file


@pytest.fixture
def job(tmp_path):
    source = tmp_path / "Договор.pdf"
    writer = PdfWriter()
    writer.add_blank_page(842, 595)
    writer.write(str(source))
    return SigningJob([source], tmp_path, Certificate(subject="CN=Тест"))


@pytest.mark.parametrize("mode", ["embedded", "detached"])
def test_failed_job_leaves_no_unsigned_copy(job, monkeypatch, mode):
    def fail(source, dest, *args, **kwargs):
        dest.write_bytes(b"partial")
        raise RuntimeError("cancelled")

    job.signature_mode = mode
    monkeypatch.setattr(workflow, "sign_detached", fail)
    monkeypatch.setattr(workflow, "sign_embedded_pdf", fail)
    with pytest.raises(RuntimeError, match="cancelled"):
        workflow.run_signing_job(job)
    assert list(job.output_dir.iterdir()) == job.pdf_paths


def test_sig_collision(job, monkeypatch):
    job.signature_mode = "detached"
    old = job.output_dir / "Договор-signed.sig"
    old.write_bytes(b"old")
    monkeypatch.setattr(workflow, "sign_detached", lambda pdf, sig, cert: sig.write_bytes(b"new"))
    result, = workflow.run_signing_job(job)
    assert result.output_pdf.stem == result.signature_path.stem == "Договор-signed-2"
    assert result.signature_path.read_bytes() == b"new"
    assert old.read_bytes() == b"old"


def test_stamp_flags_and_zero_position():
    stamp = stamp_from_payload(dict(x=0, y=0, margin=0, include_serial=False, include_owner=False))
    assert stamp.x == stamp.y == stamp.margin == 0
    assert len(stamp_lines(Certificate(), stamp)) == 2
    assert all(len(line) <= 3 for line in wrap_stamp_lines(["MMMMMMM MMM"], 25, 10))


def test_landscape(job):
    pdf = job.output_dir / "landscape.pdf"
    stamp_pdf(job.pdf_paths[0], pdf, job.certificate, job.stamp)
    page = PdfReader(str(pdf)).pages[0]
    assert page.mediabox.width == 842
    assert "Владелец: Тест" in page.extract_text()
    assert b"842 595 re" in page.get_contents().get_data()


def test_invalid_config(tmp_path):
    config = tmp_path / "settings.json"
    config.write_text('{"stamp":{"font_size":"bad"}}')
    assert load_settings(config)["signature_mode"] == "embedded"


def test_missing_document_does_not_run_attached_check(tmp_path, monkeypatch):
    monkeypatch.setattr("pdf_signer_nix.verification.verify_signature", lambda *_: pytest.fail())
    path = tmp_path / "file.sig"
    path.write_bytes(b"sample")
    assert verify_file(path).status == "WARNING"


def test_desktop(monkeypatch, tmp_path):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("PDF_SIGNER_NIX_CONFIG_DIR", str(tmp_path))
    from pdf_signer_nix import gui
    cert = Certificate(subject="CN=Пример", not_after="01/01/2020 00:00:00 UTC", has_private_key=True)
    monkeypatch.setattr(gui, "list_certificates", lambda: [cert])
    app = gui.QApplication.instance() or gui.QApplication([])
    window = gui.MainWindow()
    window.show()
    assert window.cert_worker.wait(5000)
    app.processEvents()
    assert window.cert_table.item(0, 4).text() == "Истёк"
    window.cert_table.selectRow(0)
    assert window.selected_certificate() == cert
    assert not window.output_dir.isEnabled()
    window.save_next.click()
    assert window.output_dir.isEnabled()
    window.pdf_list.addItem("example.pdf")
    assert "Файлов: 1" in window.file_summary.text()
    window.signature_mode.setCurrentIndex(1)
    assert ".sig" in window.output_hint.text()
    editor = gui.StampEditorDialog(window.stamp_settings, window)
    editor.show()
    editor.toggle_zoom(True)
    editor.grab()
    assert not editor.preview._image.isNull()
    editor.reject()
    window.close()

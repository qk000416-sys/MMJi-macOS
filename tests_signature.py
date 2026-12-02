"""Synthetic regressions for unencrypted signature values inside encrypted PDFs."""
import io
import json
from pathlib import Path
import re
import subprocess
import sys

from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject, ByteStringObject, DecodedStreamObject, DictionaryObject,
    NameObject, NumberObject, TextStringObject,
)


def signed_fixture(algorithm, password="", layout="parent", appearance=True):
    writer = PdfWriter()
    page = writer.add_blank_page(200, 300)
    artwork = b"0 0 1 rg 20 60 120 160 re f\n"
    content = DecodedStreamObject()
    content.set_data(artwork)
    # Exercise an indirect array of page content streams, as used by real files.
    page[NameObject("/Contents")] = writer._add_object(
        ArrayObject([writer._add_object(content)])
    )
    signature = DictionaryObject({
        NameObject("/Type"): NameObject("/Sig"),
        NameObject("/Filter"): NameObject("/Adobe.PPKLite"),
        NameObject("/SubFilter"): NameObject("/adbe.pkcs7.detached"),
        NameObject("/ByteRange"): ArrayObject([NumberObject(0)] * 4),
        NameObject("/Contents"): ByteStringObject(bytes(8192)),
    })
    signature_ref = writer._add_object(signature)
    annotation = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/SM2:Annot"),
        NameObject("/Rect"): ArrayObject([NumberObject(v) for v in (10, 10, 90, 40)]),
    })
    if appearance:
        ap = DecodedStreamObject()
        ap.set_data(b"1 0 0 rg 0 0 80 30 re f\n")
        ap.update({
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/BBox"): ArrayObject([NumberObject(v) for v in (0, 0, 80, 30)]),
        })
        annotation[NameObject("/AP")] = DictionaryObject({
            NameObject("/N"): writer._add_object(ap),
        })
    annotation_ref = writer._add_object(annotation)
    if layout == "parent":
        field = DictionaryObject({
            NameObject("/FT"): NameObject("/Sig"),
            NameObject("/T"): TextStringObject("SyntheticSignature"),
            NameObject("/V"): signature_ref,
            NameObject("/Kids"): ArrayObject([annotation_ref]),
        })
        field_ref = writer._add_object(field)
        annotation[NameObject("/Parent")] = field_ref
    else:
        annotation[NameObject("/FT")] = NameObject("/Sig")
        annotation[NameObject("/V")] = signature_ref
        field_ref = annotation_ref
    if layout != "form_only":
        page[NameObject("/Annots")] = writer._add_object(ArrayObject([annotation_ref]))
    # A normal editable field must survive signature removal.
    text_field = writer._add_object(DictionaryObject({
        NameObject("/FT"): NameObject("/Tx"),
        NameObject("/T"): TextStringObject("KeepThisField"),
        NameObject("/V"): TextStringObject("unchanged"),
    }))
    if layout != "annotation_only":
        writer.root_object[NameObject("/AcroForm")] = DictionaryObject({
            NameObject("/Fields"): ArrayObject([field_ref, text_field]),
            NameObject("/SigFlags"): NumberObject(3),
        })
    writer.root_object[NameObject("/Perms")] = DictionaryObject({
        NameObject("/DocMDP"): signature_ref,
    })
    writer.encrypt(password, owner_password="test-owner", algorithm=algorithm)
    buffer = io.BytesIO()
    writer.write(buffer)
    data = buffer.getvalue()
    reader = PdfReader(io.BytesIO(data))
    assert reader.decrypt(password)
    start = reader.xref[0][signature_ref.idnum]
    end = data.index(b"endobj", start)
    match = re.search(rb"/Contents\s*<([0-9a-fA-F]+)>", data[start:end])
    assert match is not None
    # PDF signature /Contents is stored without encryption. Replace the writer's
    # encrypted placeholder at the same byte length, leaving all xrefs intact.
    # This is synthetic ASN.1 data, never a real certificate or customer file.
    a, b = start + match.start(1), start + match.end(1)
    clear = b"\x30\x03\x02\x01\x00" + bytes((b - a) // 2 - 5)
    data = data[:a] + clear.hex().encode("ascii") + data[b:]
    return data, artwork


def run_signature_regressions(resources, folder):
    from pdf_unlock import unlock_pdf, PdfUnlockError

    for algorithm in ("AES-128", "AES-256"):
        for layout in ("inline", "parent", "annotation_only", "form_only"):
            data, artwork = signed_fixture(algorithm, layout=layout)
            output, pages, count = unlock_pdf(data)
            reader = PdfReader(io.BytesIO(output))
            assert not reader.is_encrypted and pages == 1
            assert count == (0 if layout == "form_only" else 1)
            assert artwork in reader.pages[0].get_contents().get_data()
            assert "/Perms" not in reader.root_object
            assert not reader.pages[0].get("/Annots")
            if layout != "annotation_only":
                fields = reader.get_fields()
                assert set(fields) == {"KeepThisField"}
                assert fields["KeepThisField"]["/V"] == "unchanged"
            if count:
                ap = reader.pages[0]["/Resources"]["/XObject"]["/UnlockedSignature0"]
                assert b"1 0 0 rg" in ap.get_data()
            print("PASS plaintext signature", algorithm, layout)

    # Exercise the complete file replacement path, including password rejection.
    runtime = resources / "Python.framework/Versions/3.13/bin/python3.13"
    path = folder / "encrypted-signed-password.pdf"
    original, _ = signed_fixture("AES-128", password="test-open")
    path.write_bytes(original)
    for password, code in (("", "password_required"), ("wrong", "password_incorrect")):
        result = subprocess.run(
            [str(runtime), "-B", str(resources / "worker.py"), str(path)],
            input=json.dumps({"password": password}), text=True, capture_output=True,
        )
        assert result.returncode == 1 and code in result.stdout, (result.stdout, result.stderr)
        assert path.read_bytes() == original
    result = subprocess.run(
        [str(runtime), "-B", str(resources / "worker.py"), str(path)],
        input=json.dumps({"password": "test-open"}), text=True, capture_output=True,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert not PdfReader(path).is_encrypted
    print("PASS encrypted signature password checks and worker replacement")

    data, _ = signed_fixture("AES-128", appearance=False)
    try:
        unlock_pdf(data)
    except PdfUnlockError as exc:
        assert "外观" in str(exc)
    else:
        raise AssertionError("Missing signature appearance must be rejected")
    print("PASS missing signature appearance is rejected")

    # Only signature verification data is discarded. Corruption in an ordinary
    # field must still fail and leave the selected file untouched.
    data, _ = signed_fixture("AES-128")
    reader = PdfReader(io.BytesIO(data))
    assert reader.decrypt("")
    field = reader.root_object["/AcroForm"]["/Fields"][-1]
    start = reader.xref[0][field.idnum]
    end = data.index(b"endobj", start)
    match = re.search(rb"/V\s*<([0-9a-fA-F]+)>", data[start:end])
    assert match is not None
    # Whitespace is legal inside a PDF hex string. Removing one decoded byte
    # preserves xref offsets but deliberately breaks the AES block length.
    last = start + match.end(1)
    corrupt = data[:last - 2] + b"  " + data[last:]
    path = folder / "corrupt-nonsignature.pdf"
    path.write_bytes(corrupt)
    result = subprocess.run(
        [str(runtime), "-B", str(resources / "worker.py"), str(path)],
        input="{}", text=True, capture_output=True,
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert path.read_bytes() == corrupt
    print("PASS unrelated AES corruption is rejected without replacement")


if __name__ == "__main__":
    import tempfile
    resources = Path(sys.argv[1]).resolve()
    sys.path.insert(0, str(resources))
    with tempfile.TemporaryDirectory(prefix="mm-signature-tests-") as temporary:
        run_signature_regressions(resources, Path(temporary))

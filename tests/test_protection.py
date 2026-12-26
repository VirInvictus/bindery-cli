"""Signed and encrypted books are refused before a candidate exists (issue #320).

Every descriptor here is synthetic: no signature, key or cipher text is real.
"""

import contextlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from bindery import _protection, audit
from bindery._protection import ProtectedBook
from bindery.cli import main
from bindery.epub import RepairFlags, repair_epub
from tests.helpers import write_zip

IDPF = "http://www.idpf.org/2008/embedding"
ADOBE = "http://ns.adobe.com/pdf/enc#RC"
AES = "http://www.w3.org/2001/04/xmlenc#aes128-cbc"
CONTAINER = (
    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">'
    '<rootfiles><rootfile full-path="OPS/content.opf" '
    'media-type="application/oebps-package+xml"/></rootfiles></container>'
)
OPF = (
    '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
    'unique-identifier="{uid}"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
    "<dc:identifier{id_attr}>urn:uuid:kept</dc:identifier></metadata><manifest>"
    '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
    '<item id="font" href="{font}" media-type="{font_type}"/>'
    '</manifest><spine><itemref idref="c1"/></spine></package>'
)
# The leading junk is a core-pass defect, so an unprotected copy always repairs.
CHAPTER = "junk<html><body><p>Fish & chips</p></body></html>"
SIGNED = (
    '<signatures xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
    '<Signature xmlns="http://www.w3.org/2000/09/xmldsig#"/></signatures>'
)


def declare(*targets, inner=""):
    """An encryption.xml declaring each (algorithm, uri) pair."""
    data = "".join(
        '<e:EncryptedData xmlns:e="http://www.w3.org/2001/04/xmlenc#">'
        f'<e:EncryptionMethod Algorithm="{algorithm}"/>{inner}<e:CipherData>'
        f'<e:CipherReference URI="{uri}"/></e:CipherData></e:EncryptedData>'
        for algorithm, uri in targets
    )
    return (
        '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        f"{data}</encryption>"
    )


class ProtectionCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.src = self.base / "in.epub"
        self.out = self.base / "out.epub"

    def book(
        self,
        encryption=None,
        signatures=None,
        *,
        font="fonts/f.otf",
        font_type="application/vnd.ms-opentype",
        uid="bookid",
        id_attr=' id="bookid"',
        path=None,
    ):
        members = [
            ("META-INF/container.xml", CONTAINER),
            (
                "OPS/content.opf",
                OPF.format(uid=uid, id_attr=id_attr, font=font, font_type=font_type),
            ),
            ("OPS/c1.xhtml", CHAPTER),
            (f"OPS/{font.replace('%20', ' ')}", b"scrambled font bytes"),
        ]
        if encryption is not None:
            members.append(("META-INF/encryption.xml", encryption))
        if signatures is not None:
            members.append(("META-INF/signatures.xml", signatures))
        write_zip(path or self.src, members)
        return path or self.src


REFUSED = {
    "signed": (None, SIGNED, "signed"),
    "malformed signatures": (None, "<signatures>", "signatures.xml is unreadable"),
    "font algorithm on a chapter": (
        declare((IDPF, "OPS/c1.xhtml")),
        None,
        "not a font",
    ),
    "font algorithm on the package": (
        declare((ADOBE, "OPS/content.opf")),
        None,
        "not a font",
    ),
    "content algorithm": (declare((AES, "OPS/c1.xhtml")), None, "declared encrypted"),
    "content algorithm, absent target": (
        declare((AES, "OPS/gone.xhtml")),
        None,
        "declared encrypted",
    ),
    "unknown algorithm on a font": (
        declare(("urn:unknown", "OPS/fonts/f.otf")),
        None,
        "declared encrypted",
    ),
    "font and chapter mixed": (
        declare((IDPF, "OPS/fonts/f.otf"), (AES, "OPS/c1.xhtml")),
        None,
        "OPS/c1.xhtml is declared encrypted",
    ),
    "malformed encryption": ("<encryption><oops>", None, "unreadable"),
    "doctype": (
        '<!DOCTYPE encryption [<!ENTITY a "b">]>' + declare((IDPF, "OPS/fonts/f.otf")),
        None,
        "unreadable",
    ),
    "no target": (
        '<encryption><EncryptedData><EncryptionMethod Algorithm="'
        f'{IDPF}"/></EncryptedData></encryption>',
        None,
        "without a target",
    ),
    "bare key": (
        "<encryption><EncryptedKey/></encryption>",
        None,
        "unsupported EncryptedKey",
    ),
}
ALLOWED = {
    "no descriptors": (None, None),
    "empty descriptor": ("<encryption/>", None),
    "IDPF font": (declare((IDPF, "OPS/fonts/f.otf")), None),
    "Adobe font": (declare((ADOBE, "OPS/fonts/f.otf")), None),
    "stale font target": (declare((IDPF, "OPS/fonts/gone.otf")), None),
    # KeyInfo's nested method describes the wrapped key, not the payload.
    "nested key method": (
        declare(
            (IDPF, "OPS/fonts/f.otf"),
            inner=f'<KeyInfo><EncryptionMethod Algorithm="{AES}"/></KeyInfo>',
        ),
        None,
    ),
    "signature file with no signature": (None, "<signatures/>"),
}


class TestRepairPreflight(ProtectionCase):
    def test_refusals_happen_before_a_candidate_exists(self):
        for name, (encryption, signatures, reason) in REFUSED.items():
            for flags in (None, RepairFlags(reserialize=True)):
                with self.subTest(name=name, flags=bool(flags)):
                    before = self.book(encryption, signatures).read_bytes()
                    with self.assertRaises(ProtectedBook) as caught:
                        repair_epub(self.src, self.out, flags)
                    self.assertIn(reason, str(caught.exception))
                    self.assertFalse(self.out.exists())
                    self.assertEqual(self.src.read_bytes(), before)

    def test_allowed_descriptors_repair_and_survive_byte_for_byte(self):
        for name, (encryption, signatures) in ALLOWED.items():
            with self.subTest(name=name):
                self.book(encryption, signatures)
                self.assertTrue(repair_epub(self.src, self.out))
                with (
                    zipfile.ZipFile(self.src) as src,
                    zipfile.ZipFile(self.out) as out,
                ):
                    self.assertIn(b"&amp;", out.read("OPS/c1.xhtml"))
                    for entry in src.namelist():
                        if entry.startswith("META-INF/") or "fonts/" in entry:
                            self.assertEqual(out.read(entry), src.read(entry))

    def test_zip_level_encryption_is_refused_as_encrypted(self):
        raw = bytearray(self.book().read_bytes())
        at = raw.rfind(b"PK\x01\x02", 0, raw.rfind(b"OPS/c1.xhtml"))
        raw[at + 8] |= 1
        self.src.write_bytes(raw)
        with self.assertRaisesRegex(RuntimeError, "encrypted"):
            repair_epub(self.src, self.out)
        self.assertFalse(self.out.exists())

    def test_obfuscated_font_keeps_its_name_and_its_key(self):
        encryption = declare((IDPF, "OPS/fonts/my%20font.otf"))
        flags = RepairFlags(url_spaces=True, unique_identifier=True)
        for encrypted in (True, False):
            with self.subTest(encrypted=encrypted):
                self.book(
                    encryption if encrypted else None,
                    font="fonts/my%20font.otf",
                    uid="dangling",
                    id_attr="",
                )
                report = repair_epub(self.src, self.out, flags)
                with zipfile.ZipFile(self.out) as out:
                    self.assertEqual(
                        "OPS/fonts/my font.otf" in out.namelist(), encrypted
                    )
                    self.assertEqual(
                        b'id="dangling"' in out.read("OPS/content.opf"), not encrypted
                    )
                self.assertEqual("entries_renamed" in report.fixes, not encrypted)

    def test_target_role_needs_more_than_the_algorithm(self):
        for name, media_type, expected in (
            ("f.otf", None, True),
            ("f.otf", "application/octet-stream", True),
            ("f.dat", "application/x-font-ttf", True),
            ("f.dat", "application/font-sfnt", True),
            ("f.dat", None, False),
            ("f.otf", "application/xhtml+xml", False),
            ("c.xhtml", "font/otf", False),
            ("cover.jpg", "image/jpeg", False),
        ):
            with self.subTest(name=name, media_type=media_type):
                self.assertIs(_protection.is_font_target(name, media_type), expected)


class TestEveryEntryPoint(ProtectionCase):
    def _main(self, *argv):
        out = io.StringIO()
        with (
            mock.patch("bindery.cli.run_epubcheck") as oracle,
            mock.patch("bindery.cli.epubcheck_available", return_value=True),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            rc = main([str(arg) for arg in argv])
        oracle.assert_not_called()
        return rc, out.getvalue()

    def test_repair_refuses_with_and_without_validation(self):
        report = self.base / "r.json"
        before = self.book(None, SIGNED).read_bytes()
        for extra in (
            (),
            ("--no-validate",),
            ("--no-validate", "--all", "--diff"),
            ("--bisect-on-reject", "--fix-ids", "--add-img-alt"),
        ):
            with self.subTest(extra=extra):
                rc, out = self._main(
                    "repair", self.src, self.out, "--json", report, *extra
                )
                record = json.loads(report.read_text())
                self.assertEqual((rc, record["status"]), (1, "reject"))
                self.assertIn("protected: the book is signed", record["summary"])
                self.assertIsNone(record["candidate_sha256"])
                self.assertIn("REFUSED", out)
                self.assertFalse(self.out.exists())
                self.assertEqual(self.src.read_bytes(), before)

    def test_library_reports_the_book_and_keeps_going(self):
        root = self.base / "lib"
        root.mkdir()
        locked = self.book(REFUSED["content algorithm"][0], path=root / "a.epub")
        plain = self.book(path=root / "b.epub")
        before, plain_before = locked.read_bytes(), plain.read_bytes()
        report = self.base / "r.json"
        rc, out = self._main(
            "library", root, "--only", "all", "--apply", "--no-validate",
            "--backup", self.base / "bk", "--json", report,
        )  # fmt: skip
        books = {
            Path(b["path"]).name: b for b in json.loads(report.read_text())["books"]
        }
        self.assertEqual(rc, 2)
        self.assertEqual(books["a.epub"]["status"], "reject")
        self.assertFalse(books["a.epub"]["applied"])
        self.assertTrue(books["b.epub"]["applied"])
        self.assertEqual(locked.read_bytes(), before)
        self.assertNotEqual(plain.read_bytes(), plain_before)
        backups = [p.name for p in (self.base / "bk").rglob("*.epub")]
        self.assertEqual(backups, ["b.epub"])
        self.assertNotIn("None", out)


class TestAuditVerdict(ProtectionCase):
    def verdict(self, encryption=None, signatures=None):
        book = audit.load_book(self.book(encryption, signatures))
        return audit._corrupt_verdict(audit.analyze_corrupt(book))

    def test_contradictory_font_declaration_is_a_problem(self):
        problem, status, lines = self.verdict(declare((IDPF, "OPS/c1.xhtml")))
        self.assertEqual((problem, status), (True, "CONFLICT"))
        self.assertIn("OPS/c1.xhtml", lines[0])

    def test_font_beside_a_contradiction_stays_named(self):
        book = audit.load_book(
            self.book(declare((IDPF, "OPS/fonts/f.otf"), (IDPF, "OPS/c1.xhtml")))
        )
        self.assertEqual(book.obfuscated, ["OPS/fonts/f.otf"])
        self.assertEqual(book.conflicts, ["OPS/c1.xhtml"])

    def test_protected_but_readable_books_are_advisories(self):
        for name in ("signed", "content algorithm", "malformed encryption"):
            with self.subTest(name=name):
                problem, status, lines = self.verdict(*REFUSED[name][:2])
                self.assertEqual((problem, status), (False, "ADVISORY"))
                self.assertIn("repair refuses this book", lines[0])

    def test_valid_and_stale_font_declarations_stay_benign(self):
        self.assertEqual(self.verdict(ALLOWED["IDPF font"][0])[1], "OBFUSCATED")
        self.assertEqual(self.verdict(ALLOWED["stale font target"][0])[1], "OK")
        self.assertEqual(self.verdict()[1], "OK")


if __name__ == "__main__":
    unittest.main()

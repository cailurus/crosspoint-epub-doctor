import os
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(
    0,
    os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "skills", "crosspoint-epub-doctor", "scripts")
    ),
)
import crosspoint_epub_doctor as doc  # noqa: E402


CONTAINER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""


def make_epub(path: str, files: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", CONTAINER_XML.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        for name, data in files.items():
            zf.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)


class TestCrossPointEpubDoctor(unittest.TestCase):
    def test_audit_and_fix_malformed_xhtml_and_extensionless_spine(self):
        opf = """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>Test Book</dc:title>
  </metadata>
  <manifest>
    <item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="c2" href="Chapter_2" media-type="application/xhtml+xml"/>
  </manifest>
  <spine>
    <itemref idref="c1"/>
    <itemref idref="c2"/>
  </spine>
</package>
"""
        bad_ch1 = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            "<head><title/></head>"
            "<body><section><div><p>A & B<br>Line 2&nbsp;&mdash;ok</p>"
            "<p><![CDATA[Important <passage> & text]]></p>"
            "</body></html>"
        ).encode("utf-8")
        good_ch2 = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            "<head><title>Ch2</title></head>"
            "<body><p>Clean chapter</p></body></html>"
        ).encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "broken.epub")
            dst = os.path.join(td, "repaired.epub")
            make_epub(src, {
                "OEBPS/content.opf": opf.encode("utf-8"),
                "OEBPS/ch1.xhtml": bad_ch1,
                "OEBPS/Chapter_2": good_ch2,
            })

            before = doc.audit_epub(src)
            self.assertEqual(before.spine_count, 2)
            self.assertTrue(before.has_errors)
            codes = {i.code for i in before.issues}
            self.assertIn("EXPAT_XML_ERROR", codes)
            self.assertIn("EXTENSIONLESS_CHAPTERS", codes)

            out_path, actions, after = doc.fix_epub(src, dst_path=dst)
            self.assertEqual(out_path, dst)
            self.assertTrue(actions)
            self.assertFalse(after.has_errors, after.issues)
            self.assertFalse(after.has_warnings, after.issues)

            # Verify content preserved (title/CDATA/body not lost)
            with zipfile.ZipFile(dst, "r") as zf:
                fixed_ch1 = zf.read("OEBPS/ch1.xhtml").decode("utf-8")
                self.assertIn("A &amp; B", fixed_ch1)
                self.assertIn("Important <passage> & text", fixed_ch1)
                self.assertIn("<br />", fixed_ch1)
                self.assertIn("</div></section></body>", fixed_ch1)
                self.assertEqual(zf.namelist()[0], "mimetype")
                self.assertEqual(zf.getinfo("mimetype").compress_type, zipfile.ZIP_STORED)

    def test_detect_progressive_jpeg_header(self):
        # Minimal fake JPEG stream with SOF2 marker (0xFF 0xC2)
        sof2 = b"\xff\xd8\xff\xc2\x00\x0b\x08\x03\x18\x02\x10\x03\x01\x11\x00\xff\xd9"
        info = doc.inspect_jpeg(sof2)
        self.assertIsNotNone(info)
        self.assertEqual(info[0], 0xC2)
        self.assertEqual((info[1], info[2], info[3]), (528, 792, 3))

        sof0 = b"\xff\xd8\xff\xc0\x00\x0b\x08\x03\x18\x02\x10\x03\x01\x11\x00\xff\xd9"
        info0 = doc.inspect_jpeg(sof0)
        self.assertEqual(info0[0], 0xC0)


if __name__ == "__main__":
    unittest.main()

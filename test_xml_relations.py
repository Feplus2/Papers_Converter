"""XML 正向引用、显示文本冲突和多目标组的离线端到端回归。"""
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config
from pipeline import convert_xml

REFERENCES = """
<ref-list>
 <ref id="z88"><label>2</label><mixed-citation>Jones et al. (2023) Data.</mixed-citation></ref>
 <ref id="a71"><label>1</label><mixed-citation>Foo (2022) Study.</mixed-citation></ref>
</ref-list>"""


class TestXmlRelations(unittest.TestCase):
    def convert(self, body, refs=REFERENCES, *, elsevier=False):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        src = Path(folder.name) / "native.xml"
        if elsevier:
            data = body
        else:
            data = f'<article><body><sec id="methods"><title>Methods</title>{body}</sec></body><back>{refs}</back></article>'
        src.write_text(data, "utf-8")
        path = convert_xml(src, src.parent / "out", offline=True)
        text = path.read_text("utf-8")
        self.assertNotIn("\uffff", text)
        anchors = re.findall(r'<a id="([^"]+)"></a>', text)
        self.assertEqual(len(anchors), len(set(anchors)))
        self.audit = json.loads(path.with_name("conversion-audit.json").read_bytes())
        self.codes = [r["code"] for r in self.audit["review"]]
        for item in self.audit["links"]["bindings"]:
            self.assertIn(item["target"], anchors)
        payload = path.with_name("references.json")
        self.refs = json.loads(payload.read_bytes())["references"] if payload.exists() else None
        return text

    def test_forward_ids_are_not_list_ordinals(self):
        text = self.convert("""
        <p>Author <xref ref-type="bibr" rid="z88">Jones et al. (2023)</xref>.
           Multiple <xref ref-type="bibr" rid="a71 z88">1, 2</xref>.
           Sup <sup><xref ref-type="bibr" rid="a71">1</xref></sup>.</p>""")
        self.assertIn("[Jones et al. (2023)](#ref-2)", text)
        self.assertIn("[1](#ref-1), [2](#ref-2)", text)
        self.assertIn("<sup>[1](#ref-1)</sup>", text)
        self.assertEqual(self.codes, [])
        self.assertIn('<a id="ref-2"></a>[2] Jones', text)

    def test_reject_wrong_or_ambiguous_id_even_if_display_anchor_exists(self):
        text = self.convert("""
        <p>Conflict <xref ref-type="bibr" rid="z88">1</xref>.
           Missing <xref ref-type="bibr" rid="absent">1</xref>.
           Mixed <xref ref-type="bibr" rid="methods">1</xref>.
           Group <xref ref-type="bibr" rid="z88">2,3</xref>.
           Nested <xref ref-type="bibr" rid="a71"><xref rid="z88">1</xref></xref>.</p>""")
        self.assertNotIn("](#", text)
        self.assertIn("Conflict [1].", text)
        self.assertEqual(self.codes, ["xml.label_conflict", "xml.missing_target", "xml.wrong_type",
                                      "xml.ambiguous_group", "xml.nested_conflict"])

    def test_duplicate_id_fails_closed_while_unique_id_with_repeated_label_can_jump(self):
        body = '<p>See <xref ref-type="bibr" rid="z88">2</xref>.</p>'
        text = self.convert(body, REFERENCES.replace("a71", "z88"))
        self.assertNotIn("](#", text)
        self.assertIn("xml.duplicate_id", self.codes)
        text = self.convert(body, REFERENCES.replace(">1<", ">2<"))
        self.assertIn("[2](#ref-xml-1)", text)
        self.assertNotIn('id="ref-2"', text)
        self.assertEqual([r["n"] for r in self.refs], [None, None])
        self.assertIn("xml.duplicate_number", self.codes)

    def test_unnumbered_author_year_not_given_a_printed_number(self):
        refs = re.sub(r"<label>.*?</label>", "", REFERENCES)
        text = self.convert('<p><xref ref-type="bibr" rid="a71">Foo (2022)</xref></p>', refs)
        self.assertIn("[Foo (2022)](#ref-xml-2)", text)
        self.assertFalse(any(r["n"] is not None for r in self.refs))
        self.assertNotIn("[1] Jones", text)

    def test_mixed_or_multiple_unlabelled_lists_use_ids_without_inventing_card_numbers(self):
        refs = re.sub(r"<label>.*?</label>", "", REFERENCES)
        numbers = '<p><xref rid="z88">1</xref> and <xref rid="a71">2</xref>.</p>'
        for body, bibliography in ((numbers+'<p><xref rid="a71">Foo (2022)</xref>.</p>', refs),
                                   (numbers, refs.replace('</ref>', '</ref></ref-list><ref-list>', 1))):
            text = self.convert(body, bibliography)
            self.assertIn("[1](#ref-xml-1) and [2](#ref-xml-2)", text)
            self.assertEqual([r["n"] for r in self.refs], [None, None])
        self.assertIn("[1](#ref-1) and [2](#ref-2)", self.convert(numbers, refs))
        self.assertEqual([r["n"] for r in self.refs], [1, 2])

    def test_rejected_link_cannot_reintroduce_active_markup(self):
        text = self.convert('<p><xref rid="absent">[x](#ref-1)&lt;b&gt;</xref></p>')
        self.assertNotIn("[x](#ref-1)", text)
        self.assertNotIn("<b>", text)

    def test_publisher_table_graphic_survives_packaged_reparse(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            src = base / "paper.xml"
            src.write_text("""<article><body><table-wrap id="t"><label>Table 9</label>
              <alternatives><graphic href="original.png"/><table><tr><td>2.33</td></tr></table>
              </alternatives></table-wrap></body></article>""", "utf-8")
            graphic = Path(__file__).parent / "data/xml_fixtures/graphic.png"
            shutil.copyfile(graphic, base / "original.png")
            paper = convert_xml(src, base / "out", offline=True)
            again = convert_xml(paper.with_name("source.xml"), base / "again", offline=True)
            self.assertIn("出版方配图", paper.read_text("utf-8"))
            self.assertIn("<td>2.33</td>", paper.read_text("utf-8"))
            self.assertEqual(again.read_bytes(), paper.read_bytes())
            self.assertEqual((again.parent / "images/inline-1.png").read_bytes(), graphic.read_bytes())

    def test_external_link_injection_is_declined(self):
        text = self.convert("""<p>
            <ext-link href="https://example.org/a(1)?q=x&amp;y=2">visit</ext-link>
            <ext-link href="javascript:alert(1)">unsafe</ext-link>
            <ext-link href="https://a@b.com">userinfo</ext-link>
            <ext-link href="file:///etc/test">local</ext-link></p>""")
        self.assertIn("[visit](https://example.org/a%281%29?q=x&y=2)", text)
        self.assertIn("unsafe userinfo local", text)
        self.assertNotIn("javascript:", text)
        self.assertEqual(self.codes.count("xml.invalid_external"), 3)

    def test_raw_tables_captions_formula_section_and_note(self):
        text = self.convert("""
        <p>See <xref ref-type="sec" rid="methods">Methods</xref>,
        <xref ref-type="table" rid="X">Table 3</xref>, <xref ref-type="disp-formula" rid="Q">(7)</xref>.</p>
        <disp-formula id="Q"><label>7</label><tex-math>P=VI</tex-math></disp-formula>
        <table-wrap id="X"><label>Table 3</label><caption><p>See <xref ref-type="bibr" rid="a71">1</xref></p></caption>
        <table><tr><td rowspan="2"><xref ref-type="bibr" rid="z88">2</xref></td>
        <td><inline-formula><tex-math>x_1</tex-math></inline-formula></td></tr>
        <tr><td><xref ref-type="table-fn" rid="note">a</xref></td></tr></table>
        <table-wrap-foot><fn id="note"><label>a</label><p>Temperature.</p></fn></table-wrap-foot></table-wrap>""")
        self.assertIn("[Methods](#sec-xml-1)", text)
        self.assertIn("[Table 3](#tab-3)", text)
        self.assertIn("[(7)](#eq-7)", text)
        self.assertIn("See [1](#ref-1)", text)
        self.assertIn('<td rowspan="2"><a href="#table-ref-2">2</a>', text)
        self.assertIn('<div><a id="table-ref-2"></a></div>\n\n<a id="ref-2"></a>[2]', text)
        self.assertIn('<td>$x_1$</td>', text)
        self.assertIn('<a href="#table-fn-xml-1">a</a>', text)
        self.assertIn("a Temperature.", text)
        self.assertNotIn("<xref", text)
        self.assertEqual(self.codes, [])

    def test_elsevier_cross_ref_and_bracketed_number_without_sidecar(self):
        with patch.object(config, "REFS_JSON", False):
            text = self.convert("""<article xmlns:ce="urn:ce"><ce:sections>
              <ce:section><ce:section-title>Results</ce:section-title>
              <ce:para>See <ce:cross-ref refid="bib0190">[7]</ce:cross-ref>.</ce:para></ce:section>
              </ce:sections><ce:bibliography><ce:bib-reference id="bib0190">
              <ce:label>[7]</ce:label><ce:textref>Paper.</ce:textref>
              </ce:bib-reference></ce:bibliography></article>""", elsevier=True)
        self.assertIsNone(self.refs)
        self.assertIn(r"\[[7](#ref-7)\]", text)
        self.assertIn('<a id="ref-7"></a>[7] Paper.', text)


if __name__ == "__main__":
    unittest.main()

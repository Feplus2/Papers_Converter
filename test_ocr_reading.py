"""Regression controls for column shifts, consecutive figures and source-table regions."""
from pathlib import Path
import unittest
from unittest.mock import patch
import fitz

import link_extractor as links
from metadata import extract_metadata
from content_processor import ProcessedBlock, _merge_cross_page_tables, _rescue_prose_cells
from native_columns import check_right_edge, symbol_conflicts
from stage1_paddleocr import PaddleOcrProvider, _convert_scripts_outside_math
from stage1_layout import normalize_math
from table_sources import safe_math, proof_html
from table_citations import _annotated_refs


SENTENCE = ("A variable can have several names. A description can fill more than one printed line. " * 3).strip()


def adapt(rows):
    blocks = []
    images = {}
    for i, (label, text) in enumerate(rows):
        box = [12, i*55 + 5, 145, i*55 + 53]
        if label == "image":
            images["imgs/box_" + "_".join(map(str, box)) + ".jpg"] = "local"
        blocks.append(dict(block_label=label, block_content=text, block_bbox=box, block_id=i))
    page = dict(prunedResult=dict(parsing_res_list=blocks), markdown=dict(images=images))
    with patch("stage1_layout.download_image", side_effect=lambda url,name,out:name):
        return PaddleOcrProvider()._convert_page(page, 0, Path("."))


class ExcerptHeadings(unittest.TestCase):
    def test_late_section_does_not_define_article_metadata(self):
        for heading in ("2. Results and discussion", "3.2 Impact of co-factors", "Methods"):
            rows = [dict(type="text",text=SENTENCE*3),
                    dict(type="text",text=heading,text_level=1),
                    dict(type="text",text="Another section",text_level=1),
                    dict(type="text",text="By Tom Brown and John White"),
                    dict(type="text",text=SENTENCE*2)]
            result = extract_metadata(rows, use_llm=False, allow_crossref=False)
            self.assertEqual(result["title"], "Untitled")
            self.assertEqual(result["author"], [{"name":"Unknown"}])
            self.assertFalse(result["abstract"])
            authority = extract_metadata(rows, use_llm=False, allow_crossref=False,
                                         zotero_meta={"title":"A publication about catalysts"})
            self.assertEqual(authority["title"], "A publication about catalysts")

    def test_numbered_title_on_front_page_is_kept(self):
        title = "3.2 V Sodium Battery Cells"
        rows = [dict(type="text",text=title,text_level=1), dict(type="text",text=SENTENCE*3)]
        self.assertEqual(extract_metadata(rows, use_llm=False, allow_crossref=False)["title"], title)


class PreserveCells(unittest.TestCase):
    def test_full_html_wrappers_keep_two_readable_tables(self):
        body = "<table><tr><td>Column</td></tr><tr><td>Data</td></tr></table>"
        for invalid in ("<html><body>"+body+"</body></html>",body+body,body+"source",body[:-8]):
            for pair in ((invalid,body), (body,invalid)):
                rows = [dict(type="table",page_idx=i,table_caption=["Table 1 Data"],table_body=b)
                        for i,b in enumerate(pair)]
                self.assertEqual([b["table_body"] for b in _merge_cross_page_tables(rows)],list(pair))

    def test_continued_footer_only_disappears_on_matching_tables(self):
        def make(label, text="(Continued on following page)"):
            rows = []
            for p,num in enumerate([1,label]):
                if p:
                    rows.append(dict(type="text", text=text, page_idx=0))
                rows.append(dict(type="table",page_idx=p,table_caption=[f"Table {num} Values"],
                                 table_body="<table><tr><td>X</td><td>Y</td></tr>"
                                            f"<tr><td>A</td><td>{p}</td></tr></table>"))
            return _merge_cross_page_tables(rows)
        self.assertEqual(len(make(1)),1)
        self.assertEqual(len(make(2)),3)
        self.assertEqual(len(make(1,"Actual discussion (continued on following page)")),3)

    def test_prose_is_data_even_in_a_spanning_cell(self):
        for attrs in ("", ' colspan="2"', ' rowspan="2" colspan="3"'):
            for value in ("1 Introduction", SENTENCE):
                for more in ("", "<td>0.25</td><td>3</td><td>10</td>"):
                    body = f'<table class="grid"><tr data-id="7"><td>Cu</td><td{attrs}>{value}</td>{more}</tr></table>'
                    self.assertEqual(_rescue_prose_cells(body), (body, []))

    def test_abbreviation_table_right_column_is_actually_article_text(self):
        body = ('<table><tr><td colspan="2">Abbreviations</td><td>Q</td><td>Quantity</td></tr>'
                '<tr><td>A</td><td>Area</td><td colspan="2">1 Introduction</td></tr>'
                '<tr><td>B</td><td>Blank</td><td></td><td></td></tr>'
                f'<tr><td>C</td><td>Constant</td><td rowspan="2" colspan="2">{SENTENCE}</td></tr>'
                '<tr><td>D</td><td>Density</td></tr></table>')
        cleaned, moved = _rescue_prose_cells(body, page_idx=4)
        self.assertEqual([(b.kind,b.content,b.src_page) for b in moved],
                         [("heading","1 Introduction",4),("paragraph",SENTENCE,4)])
        self.assertIn("Constant", cleaned)
        self.assertIn("Density", cleaned)
        self.assertNotIn("Introduction", cleaned)
        self.assertNotIn(SENTENCE, cleaned)

    def test_equivalent_math_escaping(self):
        self.assertEqual(safe_math('x &lt; y $O_{2} &lt; 100$ $a &gt; b$'),
                         r'x &lt; y $O_{2} \lt 100$ $a \gt b$')
        self.assertEqual(safe_math("$A &amp; B$"), "$A &amp; B$")


class PageAdapter(unittest.TestCase):
    def test_author_id_keeps_two_separate_inline_spans(self):
        self.assertEqual(normalize_math("Yao $ ^{1,2} $ $ ^{ID} $, Wei"),
                         "Yao $^{1,2}$ $^{ID}$, Wei")
        self.assertEqual(normalize_math("$ x $ $ y $"), "$x$ $y$")
        self.assertEqual(normalize_math("Cost $100 or $200"), "Cost $100 or $200")

    def test_group_names_with_literal_underscores_stay_searchable(self):
        self.assertEqual(_convert_scripts_outside_math("MICE_ML MICE_syn Na_xCoO_2"),
                         "MICE_ML MICE_syn $Na_xCoO_2$")

    def test_paired_scripts_do_not_open_math_inside_math(self):
        self.assertEqual(_convert_scripts_outside_math("O₂⁰ and Fe³⁺"), "O$_{2}^{0}$ and Fe$^{3+}$")
        self.assertEqual(_convert_scripts_outside_math("$x_2$ and O₂"), "$x_2$ and O$_{2}$")

    def test_literal_newlines_preserve_math(self):
        body = r"<table><tr><td>Word\nImmunotherapy</td><td>$\nu \nRightarrow \nAlpha$</td></tr></table>"
        out = adapt([("table",body)])
        self.assertIn("Word Immunotherapy",out[0]["table_body"])
        self.assertIn(r"$\nu \nRightarrow \nAlpha$",out[0]["table_body"])

    def test_caption_between_two_runs_uses_its_own_run(self):
        image=("image","")
        out=adapt([image,image,("figure_title","Fig. 2 Capacity"),image,image,("figure_title","Fig. 3 Voltage")])
        self.assertEqual([b.get("image_caption") for b in out],
                         [[],["Fig. 2 Capacity"],[],["Fig. 3 Voltage"]])

    def test_title_first_layout_is_preserved(self):
        image=("image","")
        out=adapt([("figure_title","Figure 1. First"),image,image,("figure_title","Fig. 2 Next"),image])
        self.assertEqual([b.get("image_caption") for b in out],
                         [[],["Figure 1. First"],["Fig. 2 Next"]])

    def test_paddle_table_title_and_pixels(self):
        body="<table><tr><td>Material</td><td>Value</td></tr><tr><td>X</td><td>5</td></tr></table>"
        out=adapt([("figure_title","Table 1. Measurements"),("table",body),("text","Main paragraph")])
        self.assertEqual([b["type"] for b in out],["table","text"])
        self.assertEqual(out[0]["table_caption"],["Table 1. Measurements"])
        self.assertEqual(out[0]["bbox"],[12,60,145,108])
        self.assertEqual(out[1]["bbox"],[12,115,145,163])

    def test_table_reference_does_not_become_caption(self):
        out=adapt([("text","Table 1 shows results."),("table","<table><tr><td>A</td></tr></table>")])
        self.assertEqual([b["type"] for b in out],["text","table"])


class RightEdge(unittest.TestCase):
    def test_greek_symbol_conflicts_are_only_a_warning(self):
        source = "Na0.7Mn0.5O2-δ"
        ocr = "Na0.7Mn0.5O2-8"
        value = "<tr><td>$Na_{0.7}Mn_{0.5}O_{2-8}$</td></tr>"

        def check(rows,*tokens):
            return symbol_conflicts("<table>"+rows+"</table>",[(0,0,1,1,s) for s in tokens])

        self.assertEqual(check(value,source),[dict(row=1,pdf="δ",ocr="8")])
        self.assertEqual(check(value.replace("2-8","2-d"),source),[dict(row=1,pdf="δ",ocr="d")])
        self.assertFalse(check(value,source,ocr))
        self.assertFalse(check(value,source,source))
        self.assertFalse(check(value,source,source.replace("δ","β")))
        self.assertFalse(check(value*2,source))
        self.assertFalse(check(value.replace("2-8",r"2-\delta"),source))
        self.assertFalse(check(value,source.replace("0.7","0.8")))
        self.assertFalse(check("<tr><td>O2-8</td></tr>","O2-δ"))

    def setUp(self):
        doc = fitz.open()
        self.addCleanup(doc.close)
        self.page = doc.new_page()
        self.rect = fitz.Rect(40,40,420,155)
        self.headers = ["Group","","A","B","C","D"]
        self.data = [["10","X","1","2.0","3","4.50"], ["","Y","5","6","7","8"],
                     ["20","X","9","10","11","12"],["","Y","13","14","15","16"]]
        self.body = "<table><tr><td>Group</td><td>A</td><td>B</td><td>C</td><td>D</td></tr>"
        for values in self.data:
            first = ('<td rowspan="2">'+values[0]+'</td>') if values[0] else ""
            self.body += "<tr>"+first+"".join(f"<td>{x}</td>" for x in values[1:-1])+"</tr>"
        self.body += "</table>"

    def draw(self):
        for i,values in enumerate([self.headers]+self.data):
            for j,value in enumerate(values):
                if value:
                    self.page.insert_text((50+j*58,60+i*18),value,fontsize=9)

    def test_numeric_tail_requires_full_witness(self):
        self.draw()
        corrected, why = check_right_edge(self.body,self.page,self.rect)
        self.assertEqual(why["values"],["4.50","8","12","16"])
        self.assertIn("<td>Group</td><td></td><td>A</td>",corrected)
        self.assertIn("<td>3</td><td>4.50</td>",corrected)
        self.assertEqual(corrected.count('rowspan="2"'),2)
        self.assertIsNone(check_right_edge(corrected,self.page,self.rect))

    def test_ocr_disagreement_is_review_only(self):
        self.draw()
        wrong = self.body.replace("<td>5</td>","<td>6</td>")
        fixed, why = check_right_edge(wrong,self.page,self.rect)
        self.assertIsNone(fixed)
        self.assertEqual(why["conflicting_rows"],[2])
        self.assertIn("列可能错位", proof_html([dict(mode="crop",image="pic.png",page=1,right_edge="review")]))

    def test_refuse_ambiguous_or_nonliteral_data(self):
        self.assertIsNone(check_right_edge(self.body,self.page,self.rect))
        self.draw()
        for body in (self.body.replace(">A<",">Alpha<"),
                     self.body.replace(">3<","><a>3</a><"),
                     self.body.replace(">2.0<",">not numeric<"),
                     self.body.replace('rowspan','colspan')):
            self.assertIsNone(check_right_edge(body,self.page,self.rect))
        self.page.insert_text((108,60),"Name",fontsize=9)
        self.assertIsNone(check_right_edge(self.body,self.page,self.rect))

    def test_reject_added_unit_or_footnote_in_crop(self):
        self.data[2][-1] += "*"
        self.draw()
        self.assertIsNone(check_right_edge(self.body,self.page,self.rect))

    def test_no_text_layer_prompts_source_check(self):
        preview = proof_html([dict(mode="page", image="p.png", page=2, no_text_layer=True)])
        self.assertIn("按原图核对数值和列名",preview)
        self.assertNotIn("补齐末列",preview)


class AnnotatedCellLinks(unittest.TestCase):
    def table(self, values, header="Reference and Contents"):
        return (f"<table><tr><td>X</td><td>{header}</td></tr>"
                + "".join(f"<tr><td>A</td><td>Note, 2008 [{v}].</td></tr>" for v in values)
                + "</table>")

    def entries(self, values):
        return [(0, 160, 20+11*i, {}, {"number": n}) for i,n in enumerate(values)]

    def test_verified_physical_sequence_disambiguates_repeated_number(self):
        probes=self.entries([2,5,3,5])
        html=self.table([2,5,3,5,8])
        got=_annotated_refs(html,probes)
        self.assertEqual([c[3] for c in got],[2,3,4,5])
        self.assertTrue(all(html[c[5]:c[5]+len(c[6])]==c[6] for c in got))

    def test_no_misleading_link_from_unrelated_numbers(self):
        table=self.table([1,2,3])
        probes=self.entries([1,2,3])
        for html in [self.table([1,2,2,3]),self.table([1,3,2]),self.table([1,2,3],"Measurement"),
                     table.replace("2008 [2]", "N [2]"),table.replace("2008 [1].","$2008 [1].$")]:
            self.assertEqual(_annotated_refs(html,probes),[])
        self.assertEqual(_annotated_refs(table,probes[:2]),[])


class SuperscriptLostByOCR(unittest.TestCase):
    def evaluate(self, *, raised=True, count=2, actual="1,2", expected="1,2", offset=0, match=True,
                 paired=False):
        before, after = "Cells were first reported in 1980.", " The story continues."
        if paired:
            before = "High capacity was measured in LiCoO"
        first = "1. Smith, K. Nature Chemistry, 2, 510 (2010)."
        second = "2. Kumar, S. Energy Materials, 4, 512 (2022)."
        with fitz.open() as doc:
            p = doc.new_page()
            p.insert_text((30,120),before,fontsize=10)
            x = 30+fitz.get_text_length(before,fontsize=10)
            if paired:
                p.insert_text((x,122),"2",fontsize=7)
                x += fitz.get_text_length("2",fontsize=7)
            size = 7 if raised else 10
            p.insert_text((x,116.6 if raised else 120),expected,fontsize=size)
            p.insert_text((x+fitz.get_text_length(expected,fontsize=size),120),after,fontsize=10)
            p = doc.new_page()
            p.insert_text((30,110),first)
            p.insert_text((30,130),second)
            pages = [links._Page(p) for p in doc]
        marks = [links._Link(0,i,i+1,n,dest_page=1,dest_x=110,dest_y=105+j*20+offset,dest_name="R"+n)
                 for j,n in enumerate("12"[:count]) for i in [pages[0].raw.index(n,len(before))]]
        blocks = [ProcessedBlock("paragraph",content=before+actual+after,src_page=0),
                  ProcessedBlock("reference",content=first if match else first.replace("Smith","Wrong"),src_page=1),
                  ProcessedBlock("reference",content=second,src_page=1)]
        with patch.object(links,"extract_pdf_links",return_value=(pages,marks)):
            result=links.collect_paper_links(blocks,"unused")
        return blocks[0].content,result

    def test_only_printed_raised_complete_cluster(self):
        text,r = self.evaluate()
        self.assertIn("1980.<sup>[1](#ref-1),[2](#ref-2)</sup>",text)
        self.assertEqual(sum(x["raised_in_pdf"] for x in r.verification["superscripts"]),2)

    def test_unverified_flat_numbers_are_unchanged(self):
        for params in (dict(count=1),dict(raised=False),dict(offset=32),dict(match=False),
                       dict(actual="1-2"),dict(actual="[1,2](https://example.org)"),dict(actual="$1,2$")):
            with self.subTest(**params):
                text,r = self.evaluate(**params)
                self.assertEqual(r.injected,0)
                self.assertNotIn("#ref-",text)

    def test_ordinary_decimal_is_not_a_superscript(self):
        text,r = self.evaluate(raised=False,count=1,actual="1",expected="1")
        self.assertIn("1980.1 The story",text)
        self.assertEqual(r.injected,0)

    def test_citation_adjacent_to_chemical_subscript(self):
        params = dict(paired=True, count=1, actual="$_{2}^{1}$", expected="1")
        text, r = self.evaluate(**params)
        self.assertIn("LiCoO$_{2}$<sup>[1](#ref-1)</sup>",text)
        self.assertEqual(r.injected,1)
        for change in (dict(actual="$_{3}^{1}$"), dict(actual="$_{1}^{2}$"), dict(match=False),
                       dict(raised=False), dict(offset=32), dict(count=0)):
            text, r = self.evaluate(**(params|change))
            self.assertNotIn("#ref-", text, change)


if __name__ == "__main__":
    unittest.main()

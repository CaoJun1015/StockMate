"""Isolated F15 file interfaces and H21 Qt checks. Run through experiment/run.py."""
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import random
import re
from unittest.mock import patch
from zipfile import ZipFile

FIELDS = "series cpu ram storage gpu screen note".split()
OLD_IMAGE = "eef0a75a3c120ea67df88a7a13f224ee408d7844"


def word(work, seed, emit):
    from docx import Document
    from src.utils import word_parser as parser

    def read(path, fallback=False):
        before = path.read_bytes()
        log = StringIO()
        with redirect_stdout(log):
            rows, products = parser.preview_parse(path)
            assert products == parser.parse_word_pricelist(path)
        assert path.read_bytes() == before
        assert log.getvalue().count("标准解析失败") == (2 if fallback else 0)
        assert rows == [[p.get(k, "") for k in FIELDS] for p in products]
        return products

    rng = random.Random(seed)
    names = ["ThinkPad", "ThinkBook", "Y7000P", "小新Pro14-", "拯救者", "雷神E1"]
    for count in (1, 3, 17, 32):
        expected = []
        for _ in range(count):
            spec = [rng.choice(names), rng.choice(["I5-13500H","R7-7840H"]),
                    rng.choice(["16G","32G"]), rng.choice(["1T","2T"]),
                    "集成", rng.choice(["14","15.6"]), rng.choice(["黑色","白色"])]
            raw = " ".join(spec)
            expected.append(dict(raw=raw, **dict(zip(FIELDS,spec,strict=True))))
        for layout in ("paragraph", "table", "xml"):
            path = work/f"上游 {layout}-{count}.docx"
            doc = Document()
            if layout == "table":
                table = doc.add_table(rows=count, cols=1)
                for row, product in zip(table.rows, expected, strict=True):
                    row.cells[0].text = product["raw"]
            else:
                for product in expected:
                    p = doc.add_paragraph()
                    p.add_run(product["raw"][:3])
                    p.add_run(product["raw"][3:])
            if layout == "xml":
                with ZipFile(path,"w") as z:
                    z.writestr("word/document.xml", doc.element.xml)
            else:
                doc.save(path)
            actual = read(path, layout=="xml")
            assert actual == expected, (layout,actual,expected)
            emit("document", layout, count, actual)
        if count == 3:
            snapshot(actual, emit)

    for i, text in enumerate(("ThinkPad  I5-13500H   Y7000P R7-7840H", " \t 甲\t\t乙  丙   丁 ",
                              "小新Pro16- ultra5-225/32/1T", "   ", "Y7000P 16G\n黑色",
                              "联想来酷 A9 I5-13500H 16G 1T", "型号A  16G  512G")):
        doc = Document()
        doc.add_paragraph(text)
        path = work/f"split-{i}.docx"
        doc.save(path)
        expected = [x.strip() for x in re.split(r"[ \t]{3,}", text.strip()) if x.strip()]
        assert parser.extract_text_from_docx(doc) == expected
        emit("split", i, expected, read(path))

    # Historically, non-empty paragraphs take precedence over cells in standard DOCX.
    doc = Document()
    doc.add_paragraph("清单")
    model = "ThinkPad I5-13500H 16G 1T"
    doc.add_table(rows=1,cols=1).cell(0,0).text = model
    path = work/"mixed.docx"
    doc.save(path)
    standard = parser.extract_text_from_docx(doc)
    xml = parser.extract_text_from_xml(path)
    assert standard == ["清单"] and xml == ["清单",model] and read(path) == []
    emit("counterexample", "mixed", standard, xml)

    # Non-standard XML table with no paragraph wrapper exercises the last fallback.
    path = work/"table-only.docx"
    with ZipFile(path,"w") as z:
        z.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/'
                   'wordprocessingml/2006/main"><w:tbl><w:tr><w:tc><w:t>Think</w:t><w:t>Pad I5-13500H'
                   ' 16G 1T</w:t></w:tc></w:tr></w:tbl></w:document>')
    assert parser.extract_text_from_xml(path) == [model]
    emit("cell-fallback",0,model,read(path,True))
    for label in ("invalid","absent","unclosed"):
        path = work/f"{label}.docx"
        if label == "invalid":
            path.write_bytes(b"not a zip")
        else:
            with ZipFile(path,"w") as z:
                if label == "unclosed":
                    z.writestr("word/document.xml","<body>")
        assert read(path,True) == []
        emit("rejected", label, [], [])

    # Independent split oracle scans character boundaries, never calls the product splitter.
    prefixes = tuple(parser.KNOWN_PREFIXES)
    pieces = list(prefixes)+["---","_","）","。","i5-13400","白色"," ","\t","X","/32/1T","16GB"]
    for i in range(256):
        text = "".join(rng.choices(pieces, k=rng.randint(0,16)))
        starts = [j for j in range(len(text)) if text.startswith(prefixes,j)
                  and (not j or not (text[j-1].isalnum() or text[j-1]=="）"))]
        expected = [text[l:r].strip() for l,r in zip(starts,starts[1:]+[len(text)])] if starts else [text]
        assert parser._split_by_prefix(text) == expected
        emit("prefix",i,text,expected)

    for i in range(96):
        text = rng.choice(names+["样机","AlphaI5-12500","联想来酷 B3"])+rng.choice([" ","-"])
        text += " ".join(rng.choices(["R7-7800H","U5-225","8G 5060","16G 4070","32gb","512G",
                                      "RTX 4060","1tb","/32/1T","/8/512G","集显","15.6寸","备注"*24], k=5))
        emit("fields",i,text,parser._parse_single_record(text))


def snapshot(products, emit):
    """Compatibility call only. Pricing data must never mutate existing inventory or sales."""
    from test_backup_quote_profit import QuoteAndBackupTests
    from src.models.queries import export_backup_data
    from src.utils.price_diff import save_snapshot, get_latest_snapshot
    test = QuoteAndBackupTests()
    try:
        test.setUp()
        test.shipment()
        before = export_backup_data(test.db)
        assert before["shipment_snapshots"] and before["inventory_movements"]
        key, size = save_snapshot(products, test.day, test.db)
        after = export_backup_data(test.db)
        assert {k for k in before if before[k] != after[k]} == {"price_snapshots","price_snapshot_items"}
        stored = get_latest_snapshot(db_path=test.db)
        assert stored["snapshot_id"] == key and size == stored["item_count"] == len(products)
        for row, source in zip(stored["items"], products, strict=True):
            assert all(row[k] == source[k] for k in FIELDS if k != "screen")
        emit("snapshot",key,size,stored)
    finally:
        test.doCleanups()


def png(work, old, emit):
    from PIL import Image, ImageDraw
    from src.utils import image_gen as images

    def pixels(path, size):
        with Image.open(path) as image:
            assert image.format == "PNG" and image.mode == "RGB" and image.size == size
            return sha256(image.tobytes()).hexdigest()

    products = [dict(series=f"样机{i}",cpu="I5",ram="16G",storage="1T",gpu="集成",screen="14",note="黑色")
                for i in range(41)]
    draw = ImageDraw.ImageDraw.text
    labels = []

    def observe(canvas, xy, text, *args, **kwargs):
        labels.append(text)
        return draw(canvas,xy,text,*args,**kwargs)

    for n, per in ((0,20),(1,1),(20,20),(21,20),(41,20),(7,3)):
        path = str(work/f"清单-{n}.png")
        labels.clear()
        with patch.object(ImageDraw.ImageDraw,"text",observe):
            files = images.generate_quote_image(products[:n],path,per)
        pages = (n+per-1)//per
        assert len(files) == pages
        assert [x for x in labels if x.startswith("样机")] == [p["series"] for p in products[:n]]
        assert labels.count(images.WATERMARK_TEXT) == pages
        hashes = []
        for k, file in enumerate(files,1):
            assert file == (path if pages==1 else path[:-4]+f"_p{k}.png")
            if pages>1:
                assert f"{k}/{pages}" in labels
            hashes.append(pixels(file, (780,174+36*min(per,n-(k-1)*per))))
        emit("pages",n,per,hashes)

    for n in (1,3):
        path = work/f"card{n}.png"
        labels.clear()
        with patch.object(ImageDraw.ImageDraw,"text",observe):
            assert images.generate_single_quote_card(**products[0], customer_name="客户甲",
                quote_price="¥ 12.34",quote_quantity=n,total_price="¥ 37.02",output_path=path) == path
        assert ("报价: ¥ 12.34" if n==1 else "报价: ¥ 12.34 × 3 = ¥ 37.02") in labels
        assert "客户: 客户甲" in labels and images.WATERMARK_TEXT in labels
        emit("card",n,path.name,pixels(path,(500,280)))

    for failure in (2,3):
        root = work/f"failure-{failure}"
        root.mkdir()
        targets = [root/f"test_p{i}.png" for i in (1,2,3)]
        for target in targets:
            target.write_bytes(b"previous")
        saved = Image.Image.save
        calls = []

        def fail(image, filename, *args, **kwargs):
            calls.append(filename)
            if len(calls)==failure:
                raise OSError("synthetic encoder failure")
            return saved(image,filename,*args,**kwargs)

        with patch.object(Image.Image,"save",fail):
            try:
                images.generate_quote_image(products[:3],str(root/"test.png"),1)
            except OSError as exc:
                assert str(exc) == "synthetic encoder failure"
            else:
                raise AssertionError("failure lost")
        changed = [i for i,p in enumerate(targets,1) if p.read_bytes()!=b"previous"]
        assert changed == (list(range(1,failure)) if old else [])
        assert set(root.iterdir()) == set(targets)
        emit("H23.encode",failure,"changed pages",changed)

    if not old:
        root = work/"rename"
        root.mkdir()
        pages = [root/f"x_p{i}.png" for i in (1,2)]
        for path in pages:
            path.write_bytes(b"previous")
        replace = images.os.replace

        def second(source,dest):
            if Path(dest)==pages[1]:
                raise OSError("second replacement blocked")
            replace(source,dest)

        with patch.object(images.os,"replace",second):
            try:
                images.generate_quote_image(products[:2],str(root/"x.png"),1)
            except OSError as exc:
                assert str(exc) == "second replacement blocked"
            else:
                raise AssertionError("failure lost")
        changed = [i for i,p in enumerate(pages,1) if p.read_bytes()!=b"previous"]
        assert changed == [1] and set(root.iterdir()) == set(pages)
        emit("counterexample","rename-2","changed pages",changed)


def dpi(scale, emit):
    from PyQt6.QtCore import QPoint, QRect
    from PyQt6.QtWidgets import QApplication
    from src.ui.dialogs import _parse_tax_rate
    from src.ui.quote_panel import QuotePanel
    from src.ui.style import APP_STYLE
    app = QApplication.instance() or QApplication([])
    app.setStyleSheet(APP_STYLE)
    panel = QuotePanel()
    try:
        panel.show()
        app.processEvents()
        assert panel.devicePixelRatioF() == scale/100
        for width in (640,960,1280):
            panel.resize(width,720)
            for reuse in (False,True):
                panel._saved_quote = (panel._signature(),1) if reuse else None
                panel._update_quote_actions()
                app.processEvents()
                controls = [panel.tax_combo,panel.purchase_tax_check,panel.quote_tax_check,
                            panel.quote_copy_btn,panel.quote_img_btn]
                controls.extend([panel.view_quote_btn,panel.ship_btn,panel.new_like_btn] if reuse else [panel.save_btn])
                rects = []
                for item in controls:
                    rect = QRect(item.mapTo(panel,QPoint()),item.size())
                    assert item.isVisible() and panel.rect().contains(rect)
                    assert not any(rect.intersects(other) for other in rects)
                    rects.append(rect)
                assert panel.width()==width
                emit("geometry",width,reuse,[r.getRect() for r in rects])
        for index in (0,1,2):
            panel.tax_combo.setCurrentIndex(index)
            panel.tax_combo.setEditText("6.5%")
            app.processEvents()
            assert panel.tax_combo.currentText()=="6.5%"
            emit("edited-rate",scale,index,_parse_tax_rate(panel.tax_combo))
    finally:
        panel.close()
    for index in (0,1,2):
        save_edited_rate(app, index, emit)


def save_edited_rate(app, index, emit):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from test_maintenance_185 import Interaction
    test = Interaction()
    try:
        test.setUp()
        panel = test.panel()
        test.addCleanup(panel.close)
        panel.show()
        app.processEvents()
        panel.tax_combo.setCurrentIndex(index)
        panel.quote_tax_check.setChecked(True)
        edit = panel.tax_combo.lineEdit()
        edit.setFocus()
        edit.selectAll()
        QTest.keyClicks(edit, "6.5%")
        app.processEvents()
        assert panel.tax_combo.currentText() == "6.5%"
        before = test.state()
        QTest.mouseClick(panel.save_btn, Qt.MouseButton.LeftButton)
        app.processEvents()
        after = test.state()
        quote, = after["quotes"]
        assert quote["quote_price_cents"] == 30001 and quote["quote_tax_inclusive"]
        for key in ("batches","inventory_movements","ledger_entries","ledger_lines"):
            assert before[key] == after[key]
        emit("saved-rate",index,panel.tax_combo.currentText(),quote["tax_rate"])
    finally:
        test.doCleanups()


def run(work, action, seed, revision):
    assert __debug__
    with (work/"trace.jsonl").open("x",encoding="utf8") as trace:
        def emit(*row):
            print(json.dumps(row,ensure_ascii=False),file=trace)
        if action=="word":
            word(work,seed,emit)
        elif action=="png":
            png(work,revision==OLD_IMAGE,emit)
        else:
            dpi(seed,emit)

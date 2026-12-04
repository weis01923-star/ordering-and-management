"""
把 Markdown 文件轉成 Word 檔（.docx），讓 GitHub 上的 README.md 和 Readme.docx 內容一致。

需要先安裝 python-docx（只有要重新產生 Word 檔時才需要，平常執行系統不需要）：
    pip install python-docx

用法（在專案資料夾）：
    python tools/build_docx.py                     同時產生 Readme.docx 和 docs/專題計畫書.docx
    python tools/build_docx.py 輸入.md 輸出.docx    轉換指定的檔案

只支援本專題文件用到的 Markdown 寫法：標題、段落、粗體、程式碼、清單、表格、圖片、程式碼區塊。
Markdown 裡用 <!-- docx-skip-start --> 和 <!-- docx-skip-end --> 包起來的內容不會放進 Word 檔。
"""

import os
import re
import sys

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.image.image import Image as DocxImage
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_JOBS = [
    ('README.md', 'Readme.docx'),
    (os.path.join('docs', '專題計畫書.md'), os.path.join('docs', '專題計畫書.docx')),
]

CJK_FONT = '標楷體'
LATIN_FONT = 'Times New Roman'
CODE_FONT = 'Consolas'
MAX_IMAGE_WIDTH = Cm(16)
MAX_IMAGE_HEIGHT = Cm(21)   # 太長的截圖縮小到一頁放得下


def set_run_font(run, latin=LATIN_FONT, east_asia=CJK_FONT, size=None, bold=None):
    run.font.name = latin
    rpr = run._element.get_or_add_rPr()
    fonts = rpr.find(qn('w:rFonts'))
    if fonts is None:
        fonts = OxmlElement('w:rFonts')
        rpr.append(fonts)
    fonts.set(qn('w:eastAsia'), east_asia)
    if size is not None:
        run.font.size = size
    if bold is not None:
        run.bold = bold


def shade(element, color='F2F2F2'):
    """替段落（w:p）或表格儲存格（w:tc）加上底色；照 Word 規定的順序插入，檔案才不會壞掉。"""
    shd = OxmlElement('w:shd')
    shd.set(qn('w:val'), 'clear')
    shd.set(qn('w:color'), 'auto')
    shd.set(qn('w:fill'), color)
    if element.tag == qn('w:p'):
        props = element.get_or_add_pPr()
        props.insert_element_before(
            shd, 'w:tabs', 'w:suppressAutoHyphens', 'w:kinsoku', 'w:wordWrap',
            'w:overflowPunct', 'w:topLinePunct', 'w:autoSpaceDE', 'w:autoSpaceDN',
            'w:bidi', 'w:adjustRightInd', 'w:snapToGrid', 'w:spacing', 'w:ind',
            'w:contextualSpacing', 'w:mirrorIndents', 'w:suppressOverlap', 'w:jc',
            'w:textDirection', 'w:textAlignment', 'w:textboxTightWrap',
            'w:outlineLvl', 'w:divId', 'w:cnfStyle', 'w:rPr', 'w:sectPr', 'w:pPrChange')
    else:
        props = element.get_or_add_tcPr()
        props.insert_element_before(
            shd, 'w:noWrap', 'w:tcMar', 'w:textDirection', 'w:tcFitText',
            'w:vAlign', 'w:hideMark', 'w:headers', 'w:cellIns', 'w:cellDel',
            'w:cellMerge', 'w:tcPrChange')


INLINE = re.compile(r'(\*\*.+?\*\*|`[^`]+`|!?\[[^\]]*\]\([^)]+\)|<https?://[^>]+>|<br>)')


def add_inline(paragraph, text, size=None, bold=False):
    """處理一行文字裡的 **粗體**、`程式碼`、[連結](網址)。"""
    for part in INLINE.split(text):
        if not part:
            continue
        if part == '<br>':
            paragraph.add_run().add_break()
            continue
        if part.startswith('**') and part.endswith('**'):
            run = paragraph.add_run(part[2:-2])
            set_run_font(run, size=size, bold=True)
        elif part.startswith('`') and part.endswith('`'):
            run = paragraph.add_run(part[1:-1])
            set_run_font(run, latin=CODE_FONT, size=size, bold=bold)
        elif part.startswith('<http'):
            run = paragraph.add_run(part[1:-1])
            set_run_font(run, size=size, bold=bold)
        elif part.startswith('['):
            label, url = re.match(r'\[([^\]]*)\]\(([^)]+)\)', part).groups()
            shown = label if not url.startswith('http') else '{}（{}）'.format(label, url)
            run = paragraph.add_run(shown)
            set_run_font(run, size=size, bold=bold)
        else:
            run = paragraph.add_run(part)
            set_run_font(run, size=size, bold=bold)


def setup_styles(document):
    for name in ('Normal', 'List Bullet', 'List Number', 'Title', 'Heading 1', 'Heading 2', 'Heading 3'):
        style = document.styles[name]
        style.font.name = LATIN_FONT
        rpr = style.element.get_or_add_rPr()
        fonts = rpr.find(qn('w:rFonts'))
        if fonts is None:
            fonts = OxmlElement('w:rFonts')
            rpr.append(fonts)
        fonts.set(qn('w:eastAsia'), CJK_FONT)
        if name.startswith('Heading') or name == 'Title':
            style.font.color.rgb = RGBColor(0, 0, 0)
    document.styles['Normal'].font.size = Pt(12)
    document.styles['Heading 1'].font.size = Pt(16)
    document.styles['Heading 2'].font.size = Pt(14)
    document.styles['Heading 3'].font.size = Pt(12)


def add_table(document, lines):
    rows = []
    for line in lines:
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if all(re.fullmatch(r':?-{3,}:?', c) for c in cells):
            continue
        rows.append(cells)
    table = document.add_table(rows=len(rows), cols=len(rows[0]))
    table.style = 'Table Grid'
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    for r, cells in enumerate(rows):
        for c, text in enumerate(cells):
            cell = table.cell(r, c)
            paragraph = cell.paragraphs[0]
            add_inline(paragraph, text.replace('\\|', '|'), size=Pt(10.5), bold=(r == 0))
            if r == 0:
                shade(cell._tc, 'D9E2F3')
    document.add_paragraph()


def add_code_block(document, lines):
    for line in lines or ['']:
        paragraph = document.add_paragraph()
        shade(paragraph._p)
        paragraph.paragraph_format.space_after = Pt(0)
        paragraph.paragraph_format.space_before = Pt(0)
        run = paragraph.add_run(line if line else ' ')
        set_run_font(run, latin=CODE_FONT, east_asia='細明體', size=Pt(9.5))
    document.add_paragraph()


def add_image(document, md_dir, alt, path):
    full = os.path.join(md_dir, path)
    if not os.path.exists(full):
        document.add_paragraph('[找不到圖片：{}]'.format(path))
        return
    info = DocxImage.from_file(full)
    if MAX_IMAGE_WIDTH * info.px_height / info.px_width > MAX_IMAGE_HEIGHT:
        document.add_picture(full, height=MAX_IMAGE_HEIGHT)
    else:
        document.add_picture(full, width=MAX_IMAGE_WIDTH)
    document.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
    caption = document.add_paragraph()
    caption.alignment = WD_ALIGN_PARAGRAPH.CENTER
    add_inline(caption, alt, size=Pt(10))


def convert(md_path, docx_path):
    md_dir = os.path.dirname(os.path.abspath(md_path))
    with open(md_path, encoding='utf-8') as f:
        lines = f.read().splitlines()

    document = Document()
    setup_styles(document)
    section = document.sections[0]
    section.left_margin = section.right_margin = Cm(2.2)

    i = 0
    skipping = False
    first_heading = True
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if '<!-- docx-skip-start -->' in stripped:
            skipping = True
        if skipping:
            if '<!-- docx-skip-end -->' in stripped:
                skipping = False
            i += 1
            continue
        if not stripped or stripped == '---' or stripped.startswith('<!--'):
            i += 1
            continue

        if stripped.startswith('```'):
            block = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith('```'):
                block.append(lines[i])
                i += 1
            add_code_block(document, block)
            i += 1
            continue

        if stripped.startswith('|'):
            block = []
            while i < len(lines) and lines[i].strip().startswith('|'):
                block.append(lines[i])
                i += 1
            add_table(document, block)
            continue

        image = re.fullmatch(r'!\[([^\]]*)\]\(([^)]+)\)', stripped)
        if image:
            add_image(document, md_dir, *image.groups())
            i += 1
            continue

        heading = re.match(r'(#{1,4})\s+(.*)', stripped)
        if heading:
            level, text = len(heading.group(1)), heading.group(2)
            if level == 1 and first_heading:
                paragraph = document.add_paragraph()
                paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
                add_inline(paragraph, text, size=Pt(20), bold=True)
            else:
                paragraph = document.add_heading(level=min(level - 1, 3) or 1)
                add_inline(paragraph, text)
            first_heading = False
            i += 1
            continue

        bullet = re.match(r'(\s*)[-*]\s+(.*)', line)
        number = re.match(r'(\s*)(\d+\.)\s+(.*)', line)
        if bullet:
            indent, text = bullet.groups()
            text = re.sub(r'^\[ \]\s*', '☐ ', text)
            text = re.sub(r'^\[x\]\s*', '☑ ', text, flags=re.I)
            paragraph = document.add_paragraph(style='List Bullet')
            paragraph.paragraph_format.left_indent = Cm(0.75 + 0.75 * (len(indent) // 2))
            add_inline(paragraph, text)
            i += 1
            continue
        if number:
            indent, label, text = number.groups()
            paragraph = document.add_paragraph()
            paragraph.paragraph_format.left_indent = Cm(0.75 + 0.75 * (len(indent) // 2))
            paragraph.paragraph_format.first_line_indent = Cm(-0.6)
            add_inline(paragraph, label + ' ' + text)
            i += 1
            continue

        if stripped.startswith('>'):
            paragraph = document.add_paragraph()
            add_inline(paragraph, stripped.lstrip('> '))
            for run in paragraph.runs:
                run.font.color.rgb = RGBColor(0x55, 0x55, 0x55)
            i += 1
            continue

        # 一般段落：把連續的文字行合成一段
        text = stripped
        i += 1
        while (i < len(lines) and lines[i].strip()
               and not re.match(r'\s*([-*#|>!]|\d+\.|```)', lines[i])):
            text += lines[i].strip()
            i += 1
        add_inline(document.add_paragraph(), text)

    document.save(docx_path)
    print('已產生 {}'.format(docx_path))


def main():
    if len(sys.argv) == 3:
        convert(sys.argv[1], sys.argv[2])
    elif len(sys.argv) == 1:
        for src, dst in DEFAULT_JOBS:
            convert(os.path.join(ROOT, src), os.path.join(ROOT, dst))
    else:
        print(__doc__)


if __name__ == '__main__':
    main()

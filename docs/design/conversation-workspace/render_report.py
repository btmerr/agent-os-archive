"""Render the design research into a local reading page and a linked PDF."""
from pathlib import Path
from html import escape
import re

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image, KeepTogether

ROOT = Path(__file__).resolve().parent
source = (ROOT / 'research.md').read_text()

def inline(text, pdf=False):
    value = escape(text, quote=True)
    if pdf:
        value = re.sub(r'`([^`]+)`', r'<font name="Courier" size="8.4">\1</font>', value)
        value = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', r'<a href="\2" color="#355a81">\1</a>', value)
    else:
        value = re.sub(r'`([^`]+)`', r'<code>\1</code>', value)
        value = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', r'<a href="\2">\1</a>', value)
    return value

blocks = []
lines = source.splitlines()
index = 0
while index < len(lines):
    line = lines[index]
    if not line.strip():
        index += 1
        continue
    if line.startswith('#'):
        level = len(line) - len(line.lstrip('#'))
        blocks.append(('heading', level, line[level:].strip()))
        index += 1
    elif line.startswith('|'):
        rows = []
        while index < len(lines) and lines[index].startswith('|'):
            cells = [cell.strip() for cell in lines[index].strip('|').split('|')]
            if not all(re.fullmatch(r'[- :]+', cell) for cell in cells):
                rows.append(cells)
            index += 1
        blocks.append(('table', rows))
    elif re.match(r'^\d+\.\s', line):
        blocks.append(('source', line))
        index += 1
    else:
        paragraph = []
        while index < len(lines) and lines[index].strip() and not lines[index].startswith(('#','|')):
            paragraph.append(lines[index])
            index += 1
        blocks.append(('paragraph',' '.join(paragraph)))

styles = getSampleStyleSheet()
styles.add(ParagraphStyle('ReportBody',fontName='Helvetica',fontSize=10.2,leading=15.2,textColor=colors.HexColor('#292929'),spaceAfter=10))
styles.add(ParagraphStyle('ReportTitle',fontName='Helvetica-Bold',fontSize=28,leading=33,spaceAfter=23))
styles.add(ParagraphStyle('ReportSection',fontName='Helvetica-Bold',fontSize=16,leading=21,spaceBefore=19,spaceAfter=11,keepWithNext=True))
styles.add(ParagraphStyle('ReportSubsection',fontName='Helvetica-Bold',fontSize=11.3,leading=16,spaceBefore=10,spaceAfter=7,keepWithNext=True))
styles.add(ParagraphStyle('ReportCell',fontName='Helvetica',fontSize=8.5,leading=12,textColor=colors.HexColor('#303030')))
styles.add(ParagraphStyle('ReportCaption',fontName='Helvetica',fontSize=8.5,leading=12,textColor=colors.HexColor('#656565'),spaceAfter=12))
styles.add(ParagraphStyle('ReportSource',fontName='Helvetica',fontSize=8.8,leading=12.5,textColor=colors.HexColor('#303030'),spaceAfter=7))
story, html_blocks, toc = [], [], []
for block in blocks:
    if block[0] == 'heading':
        _, level, text = block
        slug = re.sub(r'[^a-z0-9]+','-',text.lower()).strip('-')
        if level == 2: toc.append(f'<a href="#{slug}">{escape(text)}</a>')
        html_blocks.append(f'<h{level} id="{slug}">{inline(text)}</h{level}>')
        style = styles['ReportTitle' if level == 1 else 'ReportSection' if level == 2 else 'ReportSubsection']
        story.append(Paragraph(inline(text,True),style))
    elif block[0] == 'source':
        html_blocks.append('<p style="font-size:12px;line-height:1.7">'+inline(block[1])+'</p>')
        story.append(Paragraph(inline(block[1],True),styles['ReportSource']))
    elif block[0] == 'paragraph':
        html_blocks.append('<p>'+inline(block[1])+'</p>')
        story.append(Paragraph(inline(block[1],True),styles['ReportBody']))
    else:
        rows = block[1]
        html_blocks.append('<div class="table-wrap"><table><thead><tr>'+''.join('<th>'+inline(c)+'</th>' for c in rows[0])+'</tr></thead><tbody>'+''.join('<tr>'+''.join('<td>'+inline(c)+'</td>' for c in row)+'</tr>' for row in rows[1:])+'</tbody></table></div>')
        table = Table([[Paragraph(inline(c,True),styles['ReportCell']) for c in row] for row in rows],colWidths=[119,179,185],repeatRows=1,hAlign='LEFT')
        table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#f0f0f0')),('VALIGN',(0,0),(-1,-1),'TOP'),('LINEBELOW',(0,0),(-1,0),.5,colors.HexColor('#bcbcbc')),('LINEBELOW',(0,1),(-1,-1),.3,colors.HexColor('#dddddd')),('LEFTPADDING',(0,0),(-1,-1),8),('RIGHTPADDING',(0,0),(-1,-1),8),('TOPPADDING',(0,0),(-1,-1),8),('BOTTOMPADDING',(0,0),(-1,-1),8)]))
        story.extend([table,Spacer(1,10)])

figure_html = '<section class="figures"><h2 id="design-preview">Design preview</h2><p>Inspected wide and compact views of the interactive proposal. These screens use example data.</p>'
story.append(Paragraph('Design preview',styles['ReportSection']))
for file,label in [('home-desktop.png','Work home: a familiar place to start and resume.'),('canvas-desktop.png','Conversation and Canvas: intent beside the result.'),('review-desktop.png','Review: the change and its consequence in one place.'),('home-mobile.png','Compact Work: readable content and accessible navigation.')]:
    path = ROOT/'proof'/file
    if not path.exists(): continue
    image = Image(str(path))
    ratio = image.imageHeight/image.imageWidth
    width = 235 if ratio>1 else 483
    image.drawWidth = width
    image.drawHeight = width*ratio
    image.hAlign = 'LEFT'
    story.append(KeepTogether([Spacer(1,10),image,Spacer(1,8),Paragraph(label,styles['ReportCaption'])]))
    figure_html += f'<figure><img src="proof/{file}" alt="{escape(label)}"><figcaption>{escape(label)}</figcaption></figure>'
figure_html += '</section>'
toc.append('<a href="#design-preview">Design preview</a>')

def page_number(canvas,doc):
    canvas.saveState()
    canvas.setFillColor(colors.white)
    canvas.rect(0,0,A4[0],A4[1],fill=1,stroke=0)
    canvas.setFont('Helvetica',8)
    canvas.setFillColor(colors.HexColor('#777777'))
    canvas.drawRightString(A4[0]-56,27,str(doc.page))
    canvas.restoreState()

SimpleDocTemplate(str(ROOT/'Agent-OS-Interface-Research.pdf'),pagesize=A4,rightMargin=56,leftMargin=56,topMargin=48,bottomMargin=48,title='Building excellent interfaces with agents',author='').build(story,onFirstPage=page_number,onLaterPages=page_number)
css = """@font-face{font-family:Inter;src:url('preview/assets/InterVariable.woff2') format('woff2');font-weight:100 900}*{box-sizing:border-box}html{scroll-behavior:smooth;scroll-padding-top:32px}body{font:15px/1.85 Inter,system-ui,sans-serif;color:#252525;margin:0;background:#fff}a{color:#355a81;text-underline-offset:3px}aside{position:fixed;inset:0 auto 0 0;width:244px;padding:30px 25px;background:#f8f8f8;border-right:1px solid #eee;overflow:auto}aside strong{font-size:14px;font-weight:550;color:#222}aside nav{margin-top:28px}aside a{display:block;text-decoration:none;font-size:12px;line-height:1.6;padding:8px 0;color:#666}aside a:hover{color:#111}main{margin-left:244px;max-width:1110px;padding:62px 70px 100px}h1{font-size:39px;line-height:1.2;letter-spacing:-1.2px;margin:0 0 34px;font-weight:600}h2{font-size:23px;line-height:1.35;margin:46px 0 19px;letter-spacing:-.5px;font-weight:600}h3{font-size:17px;line-height:1.5;margin:28px 0 12px;font-weight:550}p{margin:0 0 18px}table{width:100%;border-collapse:collapse;font-size:12px;line-height:1.6;margin:10px 0 27px}th{text-align:left;background:#f5f5f5;color:#222;font-weight:600}th,td{padding:12px;border-bottom:1px solid #ddd;vertical-align:top}th:first-child{width:23%}td code{font-size:10px;overflow-wrap:anywhere}code{font:12px/1.6 ui-monospace,monospace;background:#f5f5f5;padding:2px 3px}figure{margin:25px 0 36px}figure img{display:block;width:100%;height:auto;border:1px solid #e5e5e5}figure img[src*=mobile]{max-width:300px}figcaption{font-size:12px;line-height:1.6;color:#666;margin-top:10px}.artifact-links{display:flex;flex-wrap:wrap;gap:17px;padding-bottom:25px;margin-bottom:30px;border-bottom:1px solid #ddd;font-size:12px}.artifact-links a{color:#333}.table-wrap{overflow:auto}@media(max-width:900px){aside{position:static;width:auto;border-right:0;padding:20px 25px}aside nav{display:none}main{margin:0;padding:35px 24px 60px;max-width:none}h1{font-size:31px}h2{font-size:22px}body{font-size:14px}table{min-width:600px}}@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}}"""
html = '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Agent OS interface research</title><style>'+css+'</style></head><body><aside><strong>Agent OS · Interface research</strong><nav>'+''.join(toc)+'</nav></aside><main><div class="artifact-links"><a href="preview/">Open the working preview</a><a href="https://www.figma.com/design/FIGMA_FILE_KEY_2">Open Figma</a><a href="Agent-OS-Interface-Research.pdf">Download PDF</a></div>'+''.join(html_blocks)+figure_html+'</main></body></html>'
(ROOT/'research.html').write_text(html)
print('Rendered research.html and Agent-OS-Interface-Research.pdf')

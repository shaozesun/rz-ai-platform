"""Training report display rules. Source snapshots and aggregate counts stay intact."""
import json
from html import escape

from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.platypus import CondPageBreak, LongTable, PageBreak, Paragraph, Spacer, TableStyle

INLINE_LIMIT = 50


def hidden_names():
    from config.settings import settings
    names = ','.join((settings.TRAINING_ROSTER_HIDDEN_NAMES, settings.TRAINING_YEARLY_HIDDEN_NAMES))
    return {name.strip() for name in names.replace('，', ',').split(',') if name.strip()}


def visible_rows(rows, hidden):
    return [r for r in rows if (r.get('name') or '').strip() not in hidden]


def review_group(title, unit, note, columns, rows, hidden):
    total = len(rows)
    if hidden and '姓名' in columns:
        index = columns.index('姓名')
        rows = [row for row in rows if (row[index] or '').strip() not in hidden]
    if hidden and '创建人' in columns:
        creator = columns.index('创建人')
        rows = [[('—' if j == creator and str(value).strip() in hidden else value)
                 for j, value in enumerate(row)] for row in rows]
    if total != len(rows):
        note = f'统计共 {total} {unit}，按名单展示范围列出 {len(rows)} {unit}。' + note
    return dict(title=title, unit=unit, note=note, columns=columns, rows=rows, total=total)


def write_review(target, groups):
    if target is None:
        return
    if groups:
        target.write_text(json.dumps(groups, ensure_ascii=False), encoding='utf-8')
    else:
        target.unlink(missing_ok=True)


def first_people(records):
    """Only failed and expired first attempts, never count a retry as a second first."""
    people = {}
    for r in records:
        if r['type'] != '首考':
            continue
        uid = r['user_id']
        person = people.setdefault(uid, dict(name=r['name'], dept=r['dept'], fail=0, absent=0))
        person['fail'] += 1
        person['absent'] += int(r['watch_status'] == '未观看')
    return list(people.values())


class PeriodReview:
    """Use the same filtered rows for the PDF, the cutoff and the dialog."""
    def __init__(self, font, width):
        self.font = font
        self.width = width
        self.hidden = hidden_names()
        self.groups = {}
        self.weights = {}

    def text(self, value, size=9, color='#486477', after=6, *, markup=False):
        style = ParagraphStyle('review', fontName=self.font, fontSize=size, leading=size*1.4,
                               wordWrap='CJK', spaceAfter=after, textColor=colors.HexColor(color))
        return Paragraph(value if markup else escape(str(value)).replace('\n','<br/>'), style)

    def table(self, columns, rows, weights):
        body = [[self.text(c,8.4,'#102D46',0) for c in row] for row in [columns, *rows]]
        t = LongTable(body, colWidths=[self.width*w/sum(weights) for w in weights],
                      repeatRows=1, splitInRow=int(any(len(str(v))>400 or str(v).count('\n')>25 for row in rows for v in row)))
        t.setStyle(TableStyle([
            ('BACKGROUND',(0,0),(-1,0),colors.HexColor('#D9EAF6')),
            ('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.HexColor('#EDF5F7'),colors.white]),
            ('VALIGN',(0,0),(-1,-1),'MIDDLE'),
            ('TOPPADDING',(0,0),(-1,-1),2),('BOTTOMPADDING',(0,0),(-1,-1),2),
            ('LEFTPADDING',(0,0),(-1,-1),4),('RIGHTPADDING',(0,0),(-1,-1),3),
        ]))
        return t

    def detail(self, key, title, unit, columns, rows, weights, *, note='', inline=None):
        group = review_group(title, unit, note, columns, rows, self.hidden)
        shown = len(group['rows'])
        count = f"{group['total']:,} {unit}"
        if shown != group['total']:
            count += f'，列出 {shown} {unit}'
        label = f'{title} · {count}'
        if shown > INLINE_LIMIT:
            self.groups[key] = group
            self.weights[key] = weights
            link = f'{escape(label)}　<font size="10"><a href="#attachment-{key}" color="#1A6194"><u>查看明细</u></a></font>'
            h = self.text(link,11,'#08786D',markup=True)
            h._review_source = key
        else:
            h = self.text(label,11,'#08786D')
        h._training_anchor = 'detail-' + key
        h._training_level = 1
        h._toc_title = title
        if not shown or key in self.groups:
            return [h]
        args = inline if inline is not None else (columns, group['rows'], weights)
        if key in ('repeat', 'unseen') and shown >= 8:
            cells = group['rows']
            pairs = [cells[i] + (cells[i+1] if i+1 < shown else ['']*3) for i in range(0,shown,2)]
            args = (columns * 2, pairs, [2.2,1,1.35]*2)
        return [CondPageBreak(80), h, self.table(*args), Spacer(1,8)]

    def roster(self, title, entries, grouped):
        rows = [[r['dept'], r['name'], r['type'], r['activity'], r['end'],
                 '未观看' if r['watch_status']=='未观看' else
                 ('观看状态待核实' if r['watch_status']=='观看状态待核对' else '未合格')] for r in entries]
        return self.detail('pending', title, '人次',
                           ['园区 / 部门','姓名','类型','培训名称','到期时间','结果'],
                           rows,[90,46,35,177,85,78], inline=grouped,
                           note='仅列已到期的考核，按人员及培训分别列示。')

    def first_lists(self, people):
        story = []
        for key, field, limit, title, label in [
                ('unseen','absent',1,'首考未观看人员','未观看次数'),
                ('repeat','fail',2,'重复首考未通过人员','首考未通过次数')]:
            selected = [p for p in people if p[field] >= limit]
            if not selected:
                continue
            selected.sort(key=lambda p: (-p[field],p['dept'],p['name']))
            story.extend(self.detail(key,title,'人',['园区 / 部门','姓名',label],
                                     [[p['dept'],p['name'],p[field]] for p in selected],[2,1,1],
                                     note='仅计本期已到期的首考，不含补考。'))
        return story

    def finish(self, story, target):
        for number, (key, g) in enumerate(self.groups.items(),1):
            heading = self.text(f"附件 {number}　{g['title']} · {len(g['rows'])} {g['unit']}",16,'#102D46')
            heading._training_anchor = 'attachment-' + key
            heading._attachment = key
            story.extend([PageBreak(),heading,self.text(g['note']),
                          self.table(['序号',*g['columns']],[[i,*r] for i,r in enumerate(g['rows'],1)],
                                     [sum(self.weights[key])*.06,*self.weights[key]])])
        write_review(target,self.groups)

    def footer(self, canvas, doc):
        if not doc.attachment:
            return
        key = doc.attachment
        text = '返回正文 · ' + self.groups[key]['title']
        right = doc.pagesize[0]-77
        left = right-pdfmetrics.stringWidth(text,self.font,9)
        canvas.saveState()
        canvas.setFont(self.font,9)
        canvas.setFillColor(colors.HexColor('#08786D'))
        canvas.drawRightString(right,27,text)
        canvas.line(left,25,right,25)
        canvas.linkRect('', 'source-'+key, (left-2,18,right+2,40), relative=0, thickness=0)
        canvas.restoreState()

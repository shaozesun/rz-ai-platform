"""Shared first page for the training weekly and monthly reports."""
from collections import Counter
from html import escape

from reportlab.graphics.charts.piecharts import Pie
from reportlab.graphics.shapes import Drawing, String, Circle, Rect
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import PageBreak, Paragraph, Spacer, Table, TableStyle
from reportlab.platypus.tableofcontents import TableOfContents


def week_label(value):
    year, _, week = value.partition('-W')
    return f'{year} 年第 {int(week)} 周' if week.isdigit() else value


def plan_focus(details):
    deviations = [d for d in details if d['status'] == '不符合']
    count = len(deviations)
    confirmed = sum(d['status'] == '符合' for d in details)
    unknown = len(details) - count - confirmed
    if not details:
        return '本期无可核对的首考记录。'
    text = f'{len(details):,} 场首考中，{confirmed:,} 场按计划周开始，{count:,} 场有时间偏差'
    text += f'，{unknown} 场待确认。' if unknown else '。'
    projects = Counter(d.get('project') for d in deviations if d.get('project'))
    if projects:
        project, n = projects.most_common(1)[0]
        if n > 1 and n * 2 > count:
            group = [d for d in deviations if d.get('project') == project]
            departments = {d.get('department') for d in group}
            dept = next(iter(departments)) if len(departments) == 1 else ''
            text += f'偏差中有 {n} 场关联{dept or ""}“{project}”。'
            weeks = {(tuple(d.get('planned_weeks', [])), d.get('published_week')) for d in group}
            if len(weeks) == 1:
                planned, start = weeks.pop()
                if len(planned) == 1 and start:
                    text += f'计划在 {week_label(planned[0])}，实际在 {week_label(start)} 开始。'
            else:
                directions = Counter(d.get('direction') for d in group)
                if all(directions):
                    text += '其中' + '，'.join(f'{k} {v} 场' for k,v in directions.items()) + '。'
    return text


def composition(font, width, groups):
    ink, blue, teal, amber, grey = map(colors.HexColor,
        ['#14324B','#235C97','#087C75','#B55727','#506B80'])
    chart=Drawing(width,115)
    for j,(heading,name,parts) in enumerate(groups):
        x=j*width/len(groups)
        chart.add(String(x,100,heading,fontName=font,fontSize=10,fillColor=ink))
        if not sum(v for _,v in parts):
            continue
        palette=[teal,blue,amber,grey,colors.HexColor('#77B9B1'),ink]
        pie=Pie()
        pie.x=x
        pie.y=13
        pie.width=pie.height=66
        pie.data=[v for _,v in parts]
        for i,(label,v) in enumerate(parts):
            color=amber if name=='到期' and label!='已到期' and i<2 else palette[i%len(palette)]
            pie.slices[i].fillColor=color
            pie.slices[i].strokeColor=colors.white
            chart.add(String(x+72,79-i*13,f'{label}  {v:,}',fontName=font,fontSize=8,fillColor=color))
        chart.add(pie)
        chart.add(Circle(x+33,46,19,fillColor=colors.white,strokeColor=None))
        chart.add(String(x+33,43,name,fontName=font,fontSize=8,textAnchor='middle',fillColor=ink))
    return chart


def cover(font, width, title, period, cards, findings):
    navy, blue, teal, muted, pale = map(colors.HexColor,
        ['#14324B', '#235C97', '#087C75', '#506B80', '#EAF2F8'])

    def style(size, color, **kwargs):
        return ParagraphStyle('brief', fontName=font, fontSize=size, leading=size*1.55,
                              textColor=color, wordWrap='CJK', **kwargs)

    def p(value, size, color=navy):
        return Paragraph(escape(str(value)), style(size, color))

    metrics = Table([[[p(label, 9, muted), p(value, 17, blue), p(note, 8, muted)]
                      for label, value, note in cards]], colWidths=[width/len(cards)]*len(cards))
    metrics.setStyle(TableStyle([
        ('BACKGROUND',(0,0),(-1,-1),pale), ('LINEBEFORE',(1,0),(-1,0),3,colors.white),
        ('LEFTPADDING',(0,0),(-1,-1),10), ('TOPPADDING',(0,0),(-1,-1),9),
        ('BOTTOMPADDING',(0,0),(-1,-1),9), ('VALIGN',(0,0),(-1,-1),'TOP')]))
    brief = Table([[p(key,10,teal),p(text,10)] for key,text in findings], colWidths=[72,width-72])
    brief.setStyle(TableStyle([
        ('BACKGROUND',(0,0),(-1,-1),colors.HexColor('#F4F8FB')),
        ('LINEBEFORE',(0,0),(0,-1),2,teal), ('VALIGN',(0,0),(-1,-1),'TOP'),
        ('TOPPADDING',(0,0),(-1,-1),8), ('BOTTOMPADDING',(0,0),(-1,-1),8),
        ('LEFTPADDING',(0,0),(-1,-1),10), ('RIGHTPADDING',(0,0),(-1,-1),10)]))
    toc = TableOfContents()
    toc.levelStyles = [style(10,blue,spaceBefore=2), style(9,muted,leftIndent=18,spaceBefore=1)]
    toc.dotsMinLevel = 0
    summary = p('执行摘要与总体概览',18)
    summary._training_anchor = 'executive-summary'
    return [p(title,22), p(period,9,muted), Spacer(1,18), p('目录',16,teal), Spacer(1,8), toc,
            PageBreak(), summary, Spacer(1,14), p('建议优先核查的事项',12,teal), Spacer(1,8),
            brief, Spacer(1,18), p('总体数据概览',12,teal), Spacer(1,8), metrics]


def people_cards(font, width, items):
    drawing = Drawing(width, 72)
    step = width / len(items)
    for i, (label, value) in enumerate(items):
        x = i*step
        color, fill = (('#A94313','#FFF0E3') if i == len(items)-1 and value else
                       ('#08786D','#E7F5F2') if i == 1 else ('#235C97','#E8F1FA'))
        drawing.add(Rect(x,8,step-4,62,fillColor=colors.HexColor(fill),strokeColor=None))
        drawing.add(String(x+10,49,label,fontName=font,fontSize=9.5,fillColor=colors.HexColor('#14324B')))
        drawing.add(String(x+10,19,f'{value:,} 人',fontName=font,fontSize=19,fillColor=colors.HexColor(color)))
    return drawing

"""Eight-section training review with linked navigation and auditable denominators."""
from collections import Counter, defaultdict
from datetime import date, timedelta
from html import escape
from math import ceil
from statistics import median

from reportlab.graphics.shapes import Drawing, Rect, String, Line, Circle
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Frame, LongTable, PageBreak, PageTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.platypus.tableofcontents import TableOfContents

from .analysis_render import TrainingDocument
from .yearly_review import department, review_groups
from .report_review import INLINE_LIMIT, hidden_names, write_review
from .monthly_render import pct
from .summary import ONBOARDING_NOTE

FONT = 'RzAnnual'
INK, TEAL, NAVY, GREY, PALE, GOLD, RULE = map(colors.HexColor,
    ['#102D46','#08786D','#356484','#486477','#EDF5F7','#C06426','#CDDEE4'])
W,H = A4
WIDTH = W-80


def fmt(n):
    return f'{n:,}'


def learner_outcomes(people):
    """One row per learner. Any unresolved first exam keeps that learner pending."""
    counts = Counter()
    for person in people:
        if not person.get('fail'):
            continue
        counts['failed'] += 1
        pending = person.get('pending', 0)
        if pending:
            counts['pending'] += 1
            counts['attempts'] += pending
            counts['multiple'] += int(pending >= 2)
        else:
            counts['recovered'] += 1
    return counts


def outcome_strip(counts):
    """Show the original cohort minus fully recovered learners, in people only."""
    g = Drawing(WIDTH, 77)
    gap = 25
    width = (WIDTH - 2 * gap) / 3
    pending_color = colors.HexColor('#A94313') if counts['pending'] else TEAL
    items = [('至少一次首考未通过', 'failed', NAVY, '#E8F1FA'),
             ('补考后已全部通过', 'recovered', TEAL, '#E7F5F2'),
             ('仍有培训未通过', 'pending', pending_color, '#FFF0E3' if counts['pending'] else '#E7F5F2')]
    for i, (label, key, color, fill) in enumerate(items):
        x = i * (width + gap)
        g.add(Rect(x, 8, width, 68, fillColor=colors.HexColor(fill), strokeColor=None))
        g.add(String(x+12, 54, label, fontName=FONT, fontSize=10, fillColor=INK))
        g.add(String(x+12, 19, f'{counts[key]:,} 人', fontName=FONT, fontSize=23, fillColor=color))
        if i:
            mid = x - gap/2
            for y in ([42] if i == 1 else [39.5, 44.5]):
                g.add(Line(mid-5, y, mid+5, y, strokeColor=GREY, strokeWidth=1.6))
    return g


def failure_behavior(people):
    """Group learners once, using only their failed, expired first exams."""
    groups = {label: Counter() for label in ('全部未观看', '全部有学习记录', '两种情况均有')}
    repeated = Counter()
    for person in people:
        failed = person.get('fail', 0)
        if not failed:
            continue
        unseen = person.get('absent', 0)
        if person.get('study_unknown'):
            label = '学习记录不完整'
        elif unseen == failed:
            label = '全部未观看'
        elif unseen == 0:
            label = '全部有学习记录'
        else:
            label = '两种情况均有'
        groups.setdefault(label, Counter()).update(people=1, failures=failed, unseen=unseen)
        if unseen >= 2:
            repeated.update(people=1, unseen=unseen)
    return groups, repeated


def per(c, key='fail'):
    return f"{10000*c[key]/c['n']:.1f}" if c['n'] else '—'


def chart(labels, series):
    g = Drawing(WIDTH,160)
    maximum = max([1]+[sum(values[j] for _,values,_ in series) for j in range(len(labels))])
    gap = (WIDTH-32)/max(1,len(labels))
    for i,(name,_,color) in enumerate(series):
        g.add(Rect(14+158*i,143,9,9,fillColor=color,strokeColor=None))
        g.add(String(29+158*i,143,name,fontName=FONT,fontSize=9,fillColor=INK))
    g.add(Line(10,20,WIDTH-10,20,strokeColor=RULE))
    for j,label in enumerate(labels):
        x = 16+gap*(j+.5)
        y,total = 20,0
        for _,values,color in series:
            v = values[j]
            h = 98*v/maximum
            if h:
                g.add(Rect(x-gap*.3,y,gap*.6,h,fillColor=color,strokeColor=None))
            total += v
            y += h
        for at,text in ((y+4,fmt(total)),(5,label)):
            g.add(String(x,at,text,fontName=FONT,fontSize=8.3,fillColor=INK,textAnchor='middle'))
    return g


def delay_review(plans):
    """Keep the original ID-based delay, flag possible links to the wrong occurrence."""
    late = sorted((r for r in plans['details'] if r.get('gap',0) >= 3),
                  key=lambda r: (-r['gap'],r['department'],r['planned_weeks'][0],
                                 r['published_week'],r['training_name'],r['activity_id']))
    schedule = {(s['department'],s['project'],s['week']) for s in plans['slots']}
    batches = defaultdict(Counter)
    review = Counter()
    flagged = set()
    for r in late:
        dept,project,week = r['department'],r['project'],r['published_week']
        planned = r['planned_weeks'][0]
        batches[dept,planned,week][r['creator']] += 1
        if (dept,project,week) in schedule:
            flagged.add(r['activity_id'])
            review[dept,project,planned,week] += 1
    return late,batches,review,flagged


def delay_distribution(late, flagged):
    # Keep exact weeks for sparse series. Bin only when labels would collide.
    counts = Counter(r['gap'] for r in late)
    checks = Counter(r['gap'] for r in late if r['activity_id'] in flagged)
    weeks = sorted(counts)
    if len(weeks) <= 12:
        bins = [(str(w),[w]) for w in weeks]
    else:
        step = ceil((weeks[-1]-2)/10)
        bins = [(f'{lo}–{lo+step-1}',range(lo,lo+step)) for lo in range(3,weeks[-1]+1,step)]
    series = [('其余场次' if flagged else '首考场次',[sum(counts[w]-checks[w] for w in group) for _,group in bins],NAVY)]
    if flagged:
        series.append(('关联周待核对',[sum(checks[w] for w in group) for _,group in bins],GOLD))
    return chart([label+' 周' for label,_ in bins],series)


def recovery_by_status(records):
    """Count same-cycle results independently of the scheduling evidence."""
    groups = {}
    for record in records:
        counts = groups.setdefault(record['status'], Counter())
        counts['total'] += 1
        if record['days'] is not None:
            counts['passed'] += 1
    return groups


def monthly_risk(months, monthly):
    graph = Drawing(WIDTH, 160)
    values = [10000*x['fail']/x['n'] if x['n'] else None for x in monthly]
    high = max([1]+[x for x in values if x is not None])
    scale = ceil(high/4)
    for i in range(5):
        y = 22+28*i
        graph.add(Line(32,y,WIDTH-6,y,strokeColor=RULE,strokeWidth=.6))
        graph.add(String(25,y-3,str(i*scale),fontName=FONT,fontSize=8,fillColor=GREY,textAnchor='end'))
    previous = None
    for i,(month,value) in enumerate(zip(months,values)):
        x = 32+(i+.5)*(WIDTH-38)/len(months)
        graph.add(String(x,5,f'{month}月',fontName=FONT,fontSize=8,fillColor=GREY,textAnchor='middle'))
        if value is None:
            previous = None
            continue
        y = 22+28*value/scale
        if previous:
            graph.add(Line(*previous,x,y,strokeColor=NAVY,strokeWidth=1.6))
        color = GOLD if value == high else TEAL
        graph.add(Circle(x,y,3,fillColor=color,strokeColor=colors.white))
        label_y = y-12 if value < high*.45 and y >= 36 else y+8
        graph.add(String(x,label_y,f'{value:.1f}',fontName=FONT,fontSize=8,fillColor=color,textAnchor='middle'))
        previous = (x,y)
    return graph


def executive_findings(plan, quality, issues, repeated_months):
    """Pair each observed result with a suggested check, without inferring causes."""
    findings = []
    old = Counter(i['status'] for i in issues if i['days'] > 90)
    if old:
        descriptions = {'未查到安排':'未查到后续补考安排','名单未见本人':'有同轮补考但名单中未见本人'}
        breakdown = '，'.join(f'{count} 项{descriptions.get(status,status)}' for status,count in old.most_common())
        findings.append(('长期遗留',f'超过 90 天的遗留中，{breakdown}。',
            '请所属部门先查在岗情况和线下考核记录，再由培训创建人核对补考批次与名单。'))
    elif issues:
        findings.append(('遗留追踪','本期遗留均在 90 天以内。',
                         '按最近一次未通过的日期核对后续补考，观察期未满的项目留待下周复查。'))
    else:
        findings.append(('遗留追踪','截至统计日未发现同轮连续两次未通过且尚未解决的记录。',
                         '继续按周核对已到期补考结果。'))

    if quality['fail']:
        repeat_absent = sum(u.get('absent',0) >= 2 for u in repeated_months)
        people_note = (f'在至少 3 个月出现首考未通过记录的 {len(repeated_months)} 人中，'
                       f'{repeat_absent} 人至少两次未观看。') if repeated_months else ''
        findings.append(('学习参与',
            f"首考未通过记录中，未观看占 {pct(quality['absent'],quality['fail'])}。" + people_note,
            '对重复未观看的学员，先核实通知是否送达、排班是否冲突，再安排补学。'
            if repeat_absent else '区分未观看与已有学习记录的学员，分别核实学习安排和考试结果。'))
        findings.append(('补考跟进',
            f"首考未通过后，{quality['未查到安排']:,} 人次未查到补考安排，"
            f"{quality['名单未见本人']:,} 人次未在同轮补考名单中找到本人。",
            '每周比对首考未通过名单与补考名单，核实其他批次或线下考核记录后，再决定是否补发。'))
    else:
        findings.append(('首考结果','本期已到期首考中未发现明确未通过的记录。' if quality['n']
                         else '本期暂无已到期首考记录。','待培训到期后复核结果，缺少结果的记录单独核对。'))

    if plan['due']:
        findings.append(('计划执行',
            f"计划按期率为 {pct(plan['按期'],plan['due'])}。{plan['未发布']} 项未查到发布记录，"
            f"{plan['课程缺失']} 项缺少课程。",
            '建议计划所属部门核对跨部门培训及线下凭证，对缺少课程的计划逐项检查课程配置和关联记录。'
            if plan['未发布'] or plan['课程缺失'] else '按月核对计划周与实际开始周，分批开展的培训分别保留关联记录。'))
    return findings


def render_year(data, target, font, *, review_target=None):
    if FONT not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(FONT,font))
    year = data['year']
    last = date.fromisoformat(data['end_exclusive'][:10])-timedelta(days=1)
    preview = last != date(year,12,31)
    title = f'{year} 全国培训年度分析报告' + (' · 预览' if preview else '')
    doc = TrainingDocument(str(target),pagesize=A4,title=title)
    story = []
    titles = ['执行摘要与总体概览','年度计划执行','园区培训质量','培训人员分析','课程与专业质量','补考执行与整改','遗留问题追踪','年度总结与建议']

    def chrome(canvas, doc):
        canvas.setFillColor(TEAL)
        canvas.rect(40,H-38,15,5,fill=1,stroke=0)
        canvas.setFont(FONT,9)
        canvas.setFillColor(INK)
        canvas.drawString(63,H-39,'润泽科技    /    '+title)
        canvas.drawRightString(W-40,H-39,f'{year}.01.01   —   {last:%Y.%m.%d}')
        canvas.setStrokeColor(RULE)
        canvas.line(40,H-50,W-40,H-50)
        canvas.line(40,43,W-40,43)
        canvas.setFont(FONT,8)
        canvas.setFillColor(GREY)
        canvas.drawString(40,27,'内部使用     /     培训统计                                    '+('阶段数据，全年尚未结束' if preview else '完整自然年'))
        canvas.drawRightString(W-40,27,f'{doc.page:02}')

    def footer(canvas, doc):
        key = doc.attachment
        if not key:
            return
        canvas.saveState()
        canvas.setFont(FONT, 9)
        canvas.setFillColor(TEAL)
        def back(x, text, destination):
            canvas.drawRightString(x, 27, text)
            width = pdfmetrics.stringWidth(text, FONT, 9)
            canvas.line(x-width, 25, x, 25)
            canvas.linkRect('', destination, (x-width-2, 18, x+2, 40), relative=0, thickness=0)
        back(W-78, '返回正文 · ' + review[key]['title'], 'source-' + key)
        if key == 'schedule' and late:
            back(W-240, '返回延迟分布', 'y2-late')
        canvas.restoreState()

    doc.addPageTemplates(PageTemplate(id='main', frames=[Frame(34,49,W-68,H-109)],
                                      onPage=chrome, onPageEnd=footer))

    def p(text,size=10,color=INK,after=7,*,leading=None):
        return Paragraph(escape(str(text)),ParagraphStyle('annual',fontName=FONT,
                         fontSize=size,leading=leading or size*1.55,wordWrap='CJK',spaceAfter=after,textColor=color))

    def note(text):
        story.append(p(text,9,GREY,10))

    def sub(text, key=None):
        heading = p(text,12,TEAL,6)
        if key in attachments:
            group = review[key]
            count = f"{len(group['rows']):,} {group['unit']}"
            if group['total'] != len(group['rows']):
                count = f"{group['total']} {group['unit']}，列出 {count}"
            link = f'<a href="#attachment-{key}" color="#1A6194"><u>查看明细 · {count}</u></a>'
            heading = Paragraph(escape(text) + '　<font size="10">' + link + '</font>', heading.style)
            heading._review_source = key
        story.extend([Spacer(1,6), heading])

    def section(n, extra='', *, anchor=None):
        story.append(PageBreak())
        h = p(extra or f'{n:02}   {titles[n-1]}',18,INK,11)
        if not extra:
            h._training_anchor = f'y{n}'
        elif anchor:
            h._training_anchor = f'y{n}-{anchor}'
            h._training_level = 1
        story.append(h)

    def table(headers,rows,weights=None,shades=(),pad=4,*,split_rows=True,compact=False):
        if not rows:
            note('本期无对应记录。')
            return
        weights = weights or [1]*len(headers)
        values = [[p(v, 8.6, INK if i else NAVY, 0, leading=10.6 if compact else None)
                   for v in row] for i, row in enumerate([headers]+rows)]
        t = LongTable(values,colWidths=[WIDTH*x/sum(weights) for x in weights],repeatRows=1,splitInRow=int(split_rows))
        t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#D9EAF6')),('ROWBACKGROUNDS',(0,1),(-1,-1),[PALE,colors.white]),
            ('VALIGN',(0,0),(-1,-1),'MIDDLE'),('LEFTPADDING',(0,0),(-1,-1),4),('RIGHTPADDING',(0,0),(-1,-1),3),
            ('TOPPADDING',(0,0),(-1,-1),pad),('BOTTOMPADDING',(0,0),(-1,-1),pad),*shades]))
        story.extend([t,Spacer(1,8)])

    def inline_review(key):
        group = review[key]
        if key in attachments or not group['total']:
            return
        sub(f"{group['title']} · {len(group['rows'])} {group['unit']}")
        review_table(key)

    def review_table(key):
        group = review[key]
        rows = group['rows']
        headers = group['columns']
        note(group['note'])
        if not rows:
            return
        if key in ('unseen', 'repeat', 'pending') and len(rows) > 1:
            # Two adjacent learners per row keep long lists compact on A4.
            cells = [[i, *row] for i, row in enumerate(rows, 1)]
            paired = [cells[i] + (cells[i+1] if i+1 < len(cells) else ['']*4)
                      for i in range(0, len(cells), 2)]
            table(['序号', *headers]*2, paired, [30,118,54,53]*2,
                  [('LINEBEFORE', (4,0), (4,-1), 2, colors.white)], pad=2, split_rows=False)
        elif key in ('unseen', 'repeat', 'pending'):
            table(headers, rows, [2,1,1])
        else:
            weights = {'schedule': [26,65,121,38,54,57,44,107],
                       'followup': [26,78,40,128,41,61,67,64],
                       'overdue': [26,81,42,145,47,62,47,65]}[key]
            shades = [('BACKGROUND',(6,i),(6,i),colors.HexColor('#FFE7C4'))
                      for i,row in enumerate(rows,1) if key == 'schedule' and row[-1] in flagged]
            table(['序号', *headers], [[i,*r] for i,r in enumerate(rows,1)], weights, shades,
                  pad=1.3 if key == 'overdue' else 2, split_rows=False, compact=True)

    def matrix(labels,columns,values,weight=1.5):
        rows,shades = [],[]
        high = max([1]+[v for row in values for v in row if v is not None])
        for i,(label,seq) in enumerate(zip(labels,values),1):
            row = [label]
            for j,v in enumerate(seq,1):
                row.append('—' if v is None else f'{v:.1f}')
                if v is not None:
                    col = '#D6F0E8' if not v else ('#FFEEC9' if v<high*.5 else '#FFC8AE')
                    shades.append(('BACKGROUND',(j,i),(j,i),colors.HexColor(col)))
            rows.append(row)
        table(['项目']+columns,rows,[weight]+[1]*len(columns),shades,6)
        note('绿色表示零，橙色表示达到本表最高值的一半及以上，浅黄为其余正值。横线表示无可比样本。')

    def cards(pairs):
        g = Drawing(WIDTH,72)
        step = WIDTH/len(pairs)
        for j,(label,value) in enumerate(pairs):
            x = step*j
            g.add(Rect(x,8,step-4,62,fillColor=PALE,strokeColor=None))
            g.add(String(x+9,48,label,fontName=FONT,fontSize=9,fillColor=GREY))
            g.add(String(x+9,19,str(value),fontName=FONT,fontSize=17,fillColor=TEAL))
        story.append(g)

    parks = data['parks']
    areas = parks+['全国']
    plans = data['plans']
    months = data['months']
    labels = [f'{m}月' for m in months]
    monthly = [Counter(data['monthly'].get(str(m),data['monthly'].get(m,{}))) for m in months]
    def counters(key):
        return {a:Counter(data[key].get(a,{})) for a in areas+['海外','地区待核实']}
    coverage,quality = counters('coverage'),counters('quality')
    total,q = coverage['全国'],quality['全国']
    people = data['personnel']
    active = [x for x in people if x.get('fail')]
    n = total['first']+total['retry']
    final = q['pass']+q['recovered']
    issues = data['issues']
    plan = Counter(plans['counts'].get('全国',{}))
    long_open = sum(i['days'] > 90 for i in issues)
    repeated_months = [u for u in active if u['months'] >= 3]
    issue_status = Counter(i['status'] for i in issues)
    scope = f"{year}.01.01 至 {last:%Y.%m.%d}　 /　 {len(parks)} 个园区　 /　 {data['departments']} 个部门"
    toc = TableOfContents()
    toc.levelStyles = [
        ParagraphStyle('year-toc',fontName=FONT,fontSize=11,leading=15,textColor=NAVY,spaceBefore=2),
        ParagraphStyle('year-sub',fontName=FONT,fontSize=10,leading=12,textColor=GREY,leftIndent=22,spaceBefore=0)]
    toc.dotsMinLevel = 0
    story.extend([Spacer(1,8),p(title,23),p(scope,10,GREY,14),p('目录',16,TEAL,8),toc])

    late,batches,late_review,flagged = delay_review(plans)
    hidden = hidden_names()
    review = review_groups(data, flagged, hidden_names=hidden)
    attachments = {k: g for k, g in review.items() if len(g['rows']) > INLINE_LIMIT}
    section(1)
    sub('建议优先核查的事项')
    findings = executive_findings(plan,q,issues,repeated_months)
    if flagged:
        findings.append(('关联周核对',
            f'按系统记录，{len(late)} 场首考延迟至少三周。其中 {len(flagged)} 场在实际开始周另有同名计划。',
            '请先核对年度计划中同一项目的不同批次，再判定是否延期。逐场培训 ID 见培训开始周偏差明细。'))
    brief = Table([[p(label,10,TEAL,0),[p(result,10.5,INK,4),p(action,9.5,GREY,0)]]
                   for label,result,action in findings],colWidths=[74,WIDTH-74])
    brief.setStyle(TableStyle([
        ('BACKGROUND',(0,0),(-1,-1),colors.HexColor('#F4F8FB')),
        ('LINEBEFORE',(0,0),(0,-1),2,TEAL),('INNERGRID',(0,0),(-1,-1),1.5,colors.white),
        ('VALIGN',(0,0),(-1,-1),'TOP'),('LEFTPADDING',(0,0),(-1,-1),10),
        ('RIGHTPADDING',(0,0),(-1,-1),10),('TOPPADDING',(0,0),(-1,-1),10),
        ('BOTTOMPADDING',(0,0),(-1,-1),12)]))
    story.extend([brief,Spacer(1,15)])
    sub('总体数据概览')
    metrics = [
        ('培训场次',fmt(n),f"其中补考 {total['retry']:,} 场"),
        ('应参训人数',fmt(total['people']),f"合计 {total['all']:,} 人次"),
        ('到期首考合格率',pct(q['pass'],q['n']),f"补考后 {pct(final,q['n'])}"),
        ('期末遗留（项）',fmt(len(issues)),f'超过 90 天 {long_open} 项'),
        ('到期首考人次',fmt(q['n']),f"首考合格 {q['pass']:,} 人次"),
        ('首考未通过人次',fmt(q['fail']),f"未观看 {q['absent']:,} 人次"),
        ('已转合格人次',fmt(q['recovered']),f"尚未转合格 {q['fail']-q['recovered']:,} 人次"),
        ('30 天转合格率',pct(q['within'],q['eligible']),f"30 天内通过 {q['within']:,} 人次")]
    grid = Table([[[p(label,9,GREY,2),p(value,17,color,2),p(detail,8,GREY,0)]
                   for label,value,detail in row]
                  for row,color in [(metrics[:4],NAVY),(metrics[4:],TEAL)]],colWidths=[WIDTH/4]*4)
    grid.setStyle(TableStyle([
        ('BACKGROUND',(0,0),(-1,0),colors.HexColor('#E8F1FA')),
        ('BACKGROUND',(0,1),(-1,1),PALE),('INNERGRID',(0,0),(-1,-1),3,colors.white),
        ('VALIGN',(0,0),(-1,-1),'TOP'),('LEFTPADDING',(0,0),(-1,-1),9),
        ('TOPPADDING',(0,0),(-1,-1),10),('BOTTOMPADDING',(0,0),(-1,-1),10)]))
    story.extend([grid,Spacer(1,10)])
    note('“尚未转合格”按首考未通过且未查到同轮补考通过的人次统计。“期末遗留”按同一学员同轮连续两次未通过且尚未解决的事项统计，包含跨年结转和中途加入的学员。')
    note((f"有 {q['unknown']:,} 人次首考结果未知。" if q['unknown'] else '') +
         (f"30 天转合格率只统计观察满 30 天的 {q['eligible']:,} 人次。已转合格人次统计至报告截止日，不受 30 天限制。"
          if q['eligible'] else '暂无观察满 30 天的首考未通过记录，暂不计算 30 天转合格率。'))

    section(1,'统计口径与月度趋势',anchor='trend')
    sub('报告导读')
    table(['指标','如何理解'],[
        ['统计范围', f'按培训开始日期归年。{total["open"]:,} 场尚未到期或结束时间异常，仅计入规模。'],
        ['人数与人次','按学员 ID 去重统计人数。同一人参加不同场次，每场各计一次。'],
        ['计划按期率','按部门、主题和计划周合并计算。一项计划可分批开展，任一批首考按期开始即计为按期。'],
        ['补考后合格率','在已到期首考人次中，首考合格与同轮补考转合格人次之和所占的比例。'],
        ['期末遗留','同一学员在同轮培训连续两次到期未通过且尚未转合格，计一项。中途加入者同样计入。']
    ],[1,4])
    note(ONBOARDING_NOTE)
    sub('各月每万到期首考人次中的未通过人次')
    story.append(monthly_risk(months,monthly))
    comparable = [(m,x) for m,x in zip(months,monthly) if x['n'] and date(year,m,1) < (last+timedelta(days=1)).replace(day=1)]
    if comparable and any(x['fail'] for _,x in comparable):
        peak,x = max(comparable,key=lambda pair: pair[1]['fail']/pair[1]['n'])
        largest,counts = max(comparable,key=lambda pair:pair[1]['fail'])
        note(f"完整月份中，{largest} 月首考未通过人次最多，共 {counts['fail']} 人次。按参训规模折算，{peak} 月每万首考人次未通过数最高，为 {per(x)}。当月 {x['n']:,} 人次中有 {x['fail']} 人次未通过，其中 {x['absent']} 人次未观看。")
    note(f"数据来自培训系统，按 {data['captured'][:10]} 采集的人员状态及计划反馈回看。"
         + (f"{last.month} 月仅统计至 {last.day} 日。" if (last+timedelta(days=1)).day!=1 else '')
         + '缺少上年同期完整数据，仅比较年内变化。')

    section(1,'规模与分布',anchor='scale')
    sub('各园区发布的培训')
    table(['发布园区','场次','首考','补考','参训人数','应参训人次','未结算场次'],
          [[a,fmt(c['first']+c['retry']),fmt(c['first']),fmt(c['retry']),fmt(c['people']),fmt(c['all']),c['open']]
           for a in areas for c in [coverage[a]]],[1,1,1,1,1.1,1.3,1.3])
    note('跨地区统一发布的培训计入发布园区。同一人员可在多个园区出现，全国人数单独去重。')
    sub('月度培训规模 · 场次')
    story.append(chart(labels,[('首考',[x['first'] for x in monthly],TEAL),('补考',[x['retry'] for x in monthly],NAVY)]))
    sub('季度构成')
    quarters = [sum(monthly[j:j+3],Counter()) for j in range(0,len(months),3)]
    table(['季度','首考场次','补考场次','补考占比','应参训人次','到期首考合格率'],
          [[f'第{i}季度',x['first'],x['retry'],pct(x['retry'],x['first']+x['retry']),fmt(x['all']),pct(x['pass'],x['n'])] for i,x in enumerate(quarters,1)])
    if total['people']:
        note(f"人均安排 {total['all']/total['people']:.1f} 场培训，补考占培训场次的 {pct(total['retry'],n)}。")

    section(2)
    sub('计划项目按期落实情况')
    def deviation(c):
        return c['提前']+c['延迟']+c['提前及延迟']
    def plan_row(a):
        c = Counter(plans['counts'].get(a,{}))
        return [a,c['n'],c['按期'],deviation(c),c['未发布'],c['课程缺失'],c['n']-c['按期']-deviation(c)-c['未发布']-c['课程缺失'],pct(c['按期'],c['due'])]
    table(['园区','计划项','按期','时间偏差','未发布','课程缺失','其余','按期率'],[plan_row(a) for a in areas])
    note('同一部门同一主题同周计一项，任一批首考按周开始即为按期。其余包括待核实、仅补考及未结束的计划周。未结束且尚无首考的计划周暂不计入按期率。')
    sub('本年开始的首考与计划周对比', 'schedule')
    directions = Counter(i['direction'] for i in plans['details'])
    table(['首考场次','按期','提前','延迟','待核实','符合率'],[[plans['total'],directions['按期'],directions['提前'],directions['延迟'],directions[''],pct(directions['按期'],plans['total'])]])
    note('通过系统计划 ID、计划时间 ID 与培训 ID 核对。一项计划可能分多场首考，首考符合率与计划按期率分母不同。')
    from .plan_links import match_note
    if message := match_note(plans['details']):
        note(message)
    gaps = Counter({int(k):v for k,v in plans['deviations'].items()})
    sub('首考时间偏差 · 场次')
    table(['提前至少 2 周','提前 1 周','延迟 1 周','延迟 2 周','延迟至少 3 周'],[[gaps[k] for k in [-2,-1,1,2,3]]])
    inline_review('schedule')
    sub('计划时间偏差率 · %')
    def deviation_rate(a,m):
        values = plans['matrix'].get(a,{})
        c = Counter(values.get(str(m),values.get(m,{})))
        return 100*deviation(c)/c['due'] if c['due'] else None
    matrix(parks,labels,[[deviation_rate(a,m) for m in months] for a in parks])
    note('按计划周的周一归月，跨年首周归入 1 月。未发布按可查询的系统记录判断。廊坊信息安全和客户服务培训由客户服务部核对。')

    section(2,'重点异常',anchor='exceptions')
    missing = [s for s in plans['slots'] if s['status'] in ('未发布','课程缺失')]
    sub(f'未发布或课程缺失 · {len(missing)} 项')
    table(['部门','计划项目','计划周','核对结果'],[[s['department'],s['project'],s['week'],s['status']] for s in missing],[2,4,1.3,1.4],pad=2)
    note('全年按计划周列出未查到发布及课程缺失的记录。未查到发布不排除跨部门开展、线下安排或漏填反馈。')
    if late:
        section(2,'延迟至少三周的首考',anchor='late')
        sub(f'按关联计划周计算的延迟分布 · 共 {len(late):,} 场')
        story.append(delay_distribution(late,flagged))
        if flagged:
            note(f'其中 {len(flagged)} 场（{pct(len(flagged),len(late))}）在实际开始周也有同部门、同名计划。'
                 '橙色标出这些场次，需先核对关联周，不能直接认定为实际延期。')
        sub(f'按部门、关联计划周和实际开始周汇总 · {len(batches)} 组')
        table(['部门','关联计划周','实际开始周','延迟周数','场次','创建人（场次）'],
              [[dept,planned,week,(date.fromisoformat(week+'-1')-date.fromisoformat(planned+'-1')).days//7,
                sum(creators.values()),'、'.join(f'{k}（{v}）' for k,v in creators.most_common())]
               for (dept,planned,week),creators in batches.items()],
              [105,59,59,46,32,214],pad=2)
        if 'schedule' in attachments:
            story.append(Paragraph('<a href="#attachment-schedule" color="#235C97">查看附件中的逐场明细及培训 ID →</a>',
                                   ParagraphStyle('appendix-link',fontName=FONT,fontSize=10,leading=16)))
    section(2,'关联周核对与重复偏差',anchor='review')
    if late_review:
        sub(f'实际开始周另有同名计划 · {len(flagged)} 场')
        linked = Counter((r['department'],r['project'],r['published_week'])
                         for r in plans['details'] if r['published_week'] in r['planned_weeks'])
        table(['部门','年度计划项目','关联周','实际周','待核场次','关联周按期首考','实际周按期首考'],
              [[dept,project,planned,week,n,linked[dept,project,planned],linked[dept,project,week]]
               for (dept,project,planned,week),n in late_review.items()],
              [79,108,61,61,51,77,78])
        note('末两列仅统计直接关联到对应周、且在该周开始的首考。若早期计划已按期开展，后续同主题培训又关联到早期计划，请核对是否选错了计划周。')
        # A split within one start time is stronger evidence than a similar title alone.
        same_start = defaultdict(Counter)
        for r in plans['details']:
            key = (r['department'], r['project'], r['published_at'], r['published_week'])
            if r['activity_id'] in flagged:
                same_start[key]['review'] += 1
            elif r['published_week'] in r['planned_weeks']:
                same_start[key]['linked'] += 1
        examples = [(k,v) for k,v in same_start.items() if v['review'] and v['linked']]
        if examples:
            (dept,project,started,week),counts = max(examples,key=lambda x:x[1]['review'])
            sub('同一批次关联到不同计划周')
            note(f"{dept}的“{project}”在 {started} 同时开始的首考中，"
                 f"{counts['linked']} 场关联实际开始周 {week}，另有 {counts['review']} 场关联到较早的计划周。"
                 "建议先比对这两组培训的课程和参训范围。")
        note('请按时间偏差明细中的培训 ID 核对计划反馈和分批名单。核实前保留系统关联周及原统计结果。')
    repeated = Counter((r['department'],r['project']) for r in plans['details'] if r['status']=='不符合')
    sub('多次偏离计划周的项目')
    table(['部门','培训项目','偏差场次'],[[a,b,v] for (a,b),v in repeated.most_common(5) if v>=2],[2,4,1],pad=2)
    sub('偏差集中情况')
    if repeated:
        (dept, subject), amount = repeated.most_common(1)[0]
        note(f'{dept}的“{subject}”涉及 {amount} 场偏差，占首考偏差场次的 {pct(amount,plans["mismatched"])}。同一计划可对应多个园区或批次，需按实际安排核实。')
    note('上表按偏差场次列出前 5 个重复偏差项目，包含提前和延迟。')

    section(3)
    sites = parks + [a for a in ('海外', '地区待核实') if a not in parks and quality[a]['n']]
    sub('按学员园区比较 · 已到期首考')
    table(['地区','首考人次','未通过','每万未通过','每万未观看','首考合格率','补考后合格率'],
          [[a,fmt(x['n']),x['fail'],per(x),per(x,'absent'),pct(x['pass'],x['n']),pct(x['pass']+x['recovered'],x['n'])]
           for a in sites+['全国'] for x in [quality[a]]],[1.2,1,1,1.2,1.2,1.3,1.5])
    note('学员园区以本次参训记录为准。记录不明确时，按学员 ID 和姓名实时核对管理平台，查不到或归属冲突的单列为待核实。'
         + ('海外学员仅统计其参加国内园区培训的记录。' if '海外' in sites else ''))
    sub('每万首考人次中的未通过人次')
    def site_month(a,m):
        values = data['by_site'].get(a,{})
        return Counter(values.get(str(m),values.get(m,{})))
    def rate(c):
        return c['fail']*10000/c['n'] if c['n'] else None
    matrix(parks,labels,[[rate(site_month(a,m)) for m in months] for a in parks])
    sub('上半年与下半年对比 · 每万首考人次')
    halves = []
    for a in parks:
        x,y = [sum((site_month(a,m) for m in months if (m>6)==half),Counter()) for half in (False,True)]
        diff = rate(y)-rate(x) if x['n'] and y['n'] else None
        halves.append([a,fmt(x['n']),per(x),fmt(y['n']),per(y),'—' if diff is None else f'{diff:+.1f}'])
    table(['地区','上半年人次','每万未通过','下半年人次','每万未通过','变化'],halves)
    note('变化为下半年减上半年，负值表示每万首考人次中的未通过人次减少。样本量较小时不宜单独据此评价管理水平。')

    section(4)
    sub(f'仍有培训未通过 · 截至 {last:%Y 年 %m 月 %d 日}', 'pending')
    outcomes = learner_outcomes(people)
    story.append(outcome_strip(outcomes))
    detail = '仅统计本年已到期的首考，按学员 ID 去重。'
    if outcomes['pending']:
        detail += f"仍有 {outcomes['attempts']:,} 人次未查到同轮补考通过记录。"
        if outcomes['multiple']:
            detail += f"其中 {outcomes['multiple']:,} 人有两场及以上培训未通过。"
    elif active:
        detail += '首考未通过的学员均已通过同轮补考。'
    else:
        detail += '未发现明确未通过的记录。'
    note(detail)
    inline_review('pending')
    sub('首考未通过次数分布 · 至少 2 次的人员', 'repeat')
    buckets = [('0 次',0,0),('1 次',1,1),('2 次',2,2),('3 至 5 次',3,5),('6 至 10 次',6,10),('超过 10 次',11,float('inf'))]
    freq = [sum(lo<=u.get('fail',0)<=hi for u in people) for _,lo,hi in buckets]
    table(['未通过次数']+[k[0] for k in buckets],[['人数']+freq,['人数占比']+[pct(x,len(people)) for x in freq]],[1.4]+[1]*6)
    inline_review('repeat')
    sub('未通过集中度')
    top = ceil(len(active)/10)
    if active:
        top_failures = sum(x['fail'] for x in active[:top])
        note(f"在有首考未通过记录的 {len(active):,} 人中，未通过次数最多的前 10%（{top:,} 人）共未通过 {top_failures:,} 人次，"
             f"占比 {pct(top_failures, q['fail'])}。")
    groups = sorted(Counter(u['fail'] for u in active).items(),reverse=True)
    groups.sort(key=lambda pair: -pair[0]*pair[1])
    graph = Drawing(WIDTH,144)
    step = (WIDTH-54)/max(len(groups),1)
    high = max([1]+[n*v for n,v in groups])
    last_point = None
    for j,(n,v) in enumerate(groups):
        x = 18+(j+.5)*step
        h = 95*n*v/high
        graph.add(Rect(x-step*.3,18,step*.6,h,fillColor=NAVY,strokeColor=None))
        graph.add(String(x,4,str(n),fontName=FONT,fontSize=8,fillColor=INK,textAnchor='middle'))
        graph.add(String(x,21+h,str(n*v),fontName=FONT,fontSize=8,fillColor=INK,textAnchor='middle'))
        y = 18+95*sum(a*b for a,b in groups[:j+1])/q['fail']
        if last_point:
            graph.add(Line(*last_point,x,y,strokeColor=GOLD,strokeWidth=1.8))
        graph.add(Circle(x,y,2,fillColor=GOLD,strokeColor=GOLD))
        last_point = (x,y)
    for j in range(5):
        graph.add(String(WIDTH-32,15+95*j/4,f'{25*j}%',fontName=FONT,fontSize=8,fillColor=GOLD))
    graph.add(String(12,131,'横轴为个人首考未通过次数    /    蓝柱按各组未通过人次降序排列    /    橙线为累计占比',fontName=FONT,fontSize=8.5,fillColor=GREY))
    if groups:
        story.append(graph)
    sub('各月首考未通过构成 · 人次')
    story.append(chart(labels,[('未观看',[x['absent'] for x in monthly],GOLD),('其余未通过',[x['other'] for x in monthly],NAVY)]))
    note('未观看指首次学习时间为空、学习次数及时长均为零。其余未通过包含已开始学习但尚未应考的情况。')

    section(4,'未通过人员行为特征',anchor='behavior')
    behavior, repeated_absence = failure_behavior(people)
    sub('首考未通过时的学习情况 · 未观看人员', 'unseen')
    if active:
        note(f'本期有 {len(active):,} 人至少一次首考未通过。仅根据这些学员已到期且未通过的首考记录分组，每人只计入一组。')
        table(['学习情况','人数','人数占比','未通过人次','其中未观看人次'],
              [[label,fmt(c['people']),pct(c['people'],len(active)),fmt(c['failures']),fmt(c['unseen'])]
               for label,c in behavior.items()] +
              [['合计',fmt(len(active)),'100.00%',fmt(q['fail']),fmt(q['absent'])]],
              [1.9,.75,1,1.1,1.35],shades=[('BACKGROUND',(0,-1),(-1,-1),colors.HexColor('#D9EAF6'))],pad=5)
        note('“两种情况均有”指同一学员在部分未通过的首考中没有观看课程，在另一些未通过的首考中有学习记录。'
             '有学习记录只能说明开始过学习，无法据此确认是否参加了考试。')
        if '学习记录不完整' in behavior:
            note('学习记录不完整的学员至少有一场未通过的首考无法判断观看状态，单独列示。')
    else:
        note('本期没有已到期且明确未通过的首考记录。')

    inline_review('unseen')
    sub('重复未观看情况')
    if q['absent']:
        cards([('至少两次未观看的人数',fmt(repeated_absence['people'])),
               ('上述学员未观看人次',fmt(repeated_absence['unseen'])),
               ('占全部未观看人次比例',pct(repeated_absence['unseen'],q['absent']))])
        note(f"本期首考未通过记录中共有 {q['absent']:,} 人次未观看。按学员汇总，跨培训、跨月份累计，补考不计入。")
        if repeated_absence['people']:
            note('建议优先核对重复未观看学员的培训通知和排班。对已有学习记录的学员，先核实课程完成情况和实际应考记录，再决定是否安排补学或补考。')
    else:
        note('本期未发现首考未通过且未观看的记录。')

    sub('跨月重复未通过')
    bands = [('仅 1 个月',1,1),('2 个月',2,2),('3 至 5 个月',3,5),('6 个月及以上',6,12)]
    table(['出现未通过的月份数','人数','首考未通过人次','其中未观看','尚未转合格人次'],
          [[label,len(group),sum(u['fail'] for u in group),sum(u.get('absent',0) for u in group),
            sum(u.get('pending',0) for u in group)] for label,lo,hi in bands
           for group in [[u for u in active if lo<=u['months']<=hi]]],[1.6,.7,1.4,1,1.4],pad=2)
    note('按出现未通过记录的不同月份分组，月份可以不连续，课程可以不同。连续两次同轮未通过另见第七章。')

    section(5)
    def course_row(name,c):
        return [name,c['events'],fmt(c['n']),c['fail'],c['absent'],c['other'],per(c)]
    for key,label in [('disciplines','专业'),('categories','课程大类')]:
        sub(label+' · 按到期首考统计')
        seq = sorted(data[key].items(),key=lambda pair:-pair[1]['n'])
        table([label,'场次','首考人次','未通过','未观看','其余未通过','每万未通过'],
              [course_row(name,Counter(x)) for name,x in seq],[2.1,.9,1.2,1,1,1.3,1.3],pad=3)
    note('按年度计划的专业和课程大类归组。缺少计划关联或多项分类冲突时保留为待归类，不按名称强行分配。')

    section(5,'重点课程',anchor='courses')
    eligible = [(k,Counter(v)) for k,v in data['courses'].items() if v['n']>=100]
    def ranking(key):
        return sorted([(k,c) for k,c in eligible if c[key]],key=lambda pair:(-pair[1][key]/pair[1]['n'],-pair[1]['n']))[:10]
    for key,label in [('absent','未观看'),('other','其余未通过')]:
        sub(label+'占比最高的课程 · 前 10 项')
        table(['课程或计划项目','场次','首考人次','未观看','其余未通过','占比'],
              [[data['titles'][k],c['events'],fmt(c['n']),c['absent'],c['other'],pct(c[key],c['n'])] for k,c in ranking(key)],
              [3.7,.8,1.1,1,1.3,1],pad=3)
    note('仅列到期首考不少于 100 人次的项目，分母均为该项目到期首考人次。优先按唯一课程 ID 汇总，其次使用唯一计划 ID，无法确认的场次单列。')

    section(5,'同课程跨园区对比',anchor='cross')
    sub('每万首考人次未通过数')
    different = []
    for k,c in eligible:
        vals = [Counter(data['cross'][k].get(a,{})) for a in parks]
        rates = [rate(v) if v['n']>=30 else None for v in vals]
        measured = [r for r in rates if r is not None]
        if len(measured)>=2 and k.startswith('课程'):
            different.append((max(measured)-min(measured),k,rates))
    different.sort(reverse=True)
    matrix([data['titles'][k] for _,k,_ in different[:12]],parks,[v for _,_,v in different[:12]],3.3)
    note('仅比较课程 ID 一致、全国至少 100 人次且至少两个园区各有 30 人次的课程。按园区之间的最大差值降序排列，样本不足处留空。')
    if different:
        gap,k,seq = different[0]
        sub('优先复核')
        high = max(v for v in seq if v is not None)
        note(f'{data["titles"][k]}的最大差值为每万人次 {gap:.1f}。建议先核对{parks[seq.index(high)]}的学习记录、人员构成及考核安排，再判断是否需要调整课程。')

    section(6)
    if q['fail']:
        note(f"截至统计日，首考未通过人次中有 {pct(q['recovered'],q['fail'])} 经同轮补考转为合格。下表按补考轮次展示结果。")
    sub('同轮追踪 · 本年首考未通过者')
    table(['补考阶段','待跟进','本阶段通过','仍未通过','无到期补考','结果未知'],
          [[label,c['start'],c['pass'],c['fail'],c['no_result'],c['unknown']]
           for label,c in zip(['第一次','第二次','第三次','第四次起'],map(Counter,data['funnel']))],pad=2)
    note('仅将上一阶段仍未通过者转入下一阶段。无到期补考包含尚未到期或未查到后续补考的记录。')
    sub('各轮补考实际结果')
    attempts = {k:Counter(v) for k,v in data['attempts'].items()}
    table(['补考轮次','应参训人次','合格','未通过','未知','合格率'],
          [[name,v['n'],v['pass'],v['fail'],v['unknown'],pct(v['pass'],v['n'])]
           for key,name in [('1','首次补考'),('2','第二次'),('3','第三次'),('4','第四次及以上'),('未匹配首考未通过记录','其他补考'),('全部','全部')]
           for v in [attempts.get(key,Counter())]],[1.6,1.2,1,1,1,1.1],pad=2)
    note('补考轮次按同一学员在同轮培训中实际收到并到期的补考顺序计算。仅出现于补考名单的人员仍计入补考结果，不计入首考转合格率。')
    sub('首考未通过至补考通过 · 整改时长')
    windows = [('0–7 天',0,7),('8–14 天',8,14),('15–30 天',15,30),('31–60 天',31,60),('60 天以上',61,float('inf'))]
    durations = data['resolved']
    story.append(chart([w[0] for w in windows],[('已转合格人次',[sum(lo<=v<=hi for v in durations) for _,lo,hi in windows],TEAL)]))
    if durations:
        p90 = sorted(durations)[ceil(.9*len(durations))-1]
        note(f'已转合格记录中，整改时长中位数为 {median(durations):g} 天，至少 90% 在 {p90} 天内转合格。按两次培训结束日期之差估算，未解决记录不参与计算。')
    note(f"具有完整 30 天观察期的首考未通过记录共 {q['eligible']} 人次，其中 {q['within']} 人次在 30 天内转合格。")

    section(6,'补考安排及时性',anchor='timing')
    statuses = ['按期安排','间隔两周','间隔三周以上','未查到安排','名单未见本人','观察期未满']
    sub('首次补考安排 · 未查到安排或名单未见本人', 'followup')
    results = recovery_by_status(data['tracked'])
    table(['安排情况','首考未过人次','占未通过比例','已转合格','尚未转合格','转合格率'],
          [[k,q[k],pct(q[k],q['fail']),v['passed'],q[k]-v['passed'],pct(v['passed'],q[k])]
           for k in statuses for v in [results.get(k,Counter())]],[1.5,1.2,1.2,1,1,1],pad=2)
    note('补考安排按开始时间和名单核对，转合格按同轮结果核对。两者可能因时间重叠而不同，各组跟进时长也不同。')
    note('首考截至当日或下一自然周开始补考计为按期。下一周尚未结束且无记录，列为观察期未满。未见本人表示找到同轮补考，但未找到该学员。')
    inline_review('followup')
    sub('各园区整改表现')
    table(['地区','首考未过','按期安排率','转合格率','30天转合格率','未查到安排','名单未见本人'],
          [[a,c['fail'],pct(c['按期安排'],c['fail']-c['观察期未满']),pct(c['recovered'],c['fail']),
            pct(c['within'],c['eligible']),c['未查到安排'],c['名单未见本人']] for a in sites+['全国'] for c in [quality[a]]],
          [1.3,1,1.2,1.2,1.4,1.2,1.4],pad=2)
    note('按期安排率排除观察期未满的记录。30 天转合格率仅统计观察满 30 天的首考未通过人次，其余转合格率统计截至报告日的结果。')
    sub('补考名单与首考结果核对')
    ev = Counter(data['evidence'])
    table(['首考未通过','首考显示已合格','无明确首考结果'],[[ev['首考未通过'],ev['首考已合格'],ev['无明确首考结果']]])
    note(f"上表统计全部到期补考人次。其他补考中 {ev['首考已合格']:,} 人次对应的首考快照已显示合格，{ev['无明确首考结果']:,} 人次缺少可确认的首考结果。两类均不计入首考转合格率。")
    note(f"有 {ev['linked_titles']} 场补考通过相同的计划时间 ID、发布部门和课程组合，匹配到唯一较早的首考。个人结果再按学员 ID 核对。")
    note('补考以发布部门、同轮培训主题、课程 ID 与学员 ID 交叉核对。课程更名、人员调动、线下考核及历史名单变更均可能影响匹配。未查到记录不直接认定漏发。')

    section(7)
    flows = [Counter(data['flows'].get(str(m),data['flows'].get(m,{}))) for m in months]
    carry = flows[0]['carry']
    raised = sum(c['new'] for c in flows)
    cleared = sum(c['resolved'] for c in flows)
    note(f'上年结转 {carry} 项，本年新增 {raised} 项、解决 {cleared} 项。期末遗留较年初变化 {raised-cleared:+d} 项。')
    sub('各月末未解决的问题 · 项')
    story.append(chart(labels,[('月末存量',[x['pending'] for x in flows],GOLD)]))
    table(['月份']+labels,[[key]+[c[k] for c in flows] for key,k in [('新增','new'),('解决','resolved'),('遗留','pending')]])
    note('同一人同一轮培训连续两次到期未通过计一项，中途加入者同样适用。第二次未通过形成遗留，同轮后续通过则结项。上年仅回溯可能连续未通过或跨年补考的关联记录。')
    sub(f'期末遗留时长 · 超过 90 天共 {long_open} 项', 'overdue')
    age = [('0–7 天',0,7),('8–30 天',8,30),('31–60 天',31,60),('61–90 天',61,90),('91–180 天',91,180),('超过 180 天',181,float('inf'))]
    table([v[0] for v in age],[[sum(lo<=x['days']<=hi for x in issues) for _,lo,hi in age]])
    note('天数从第二次连续未通过的到期日算至报告截止日。补考安排核对至最近一次未通过后的下一自然周。')
    sub('遗留时长与后续安排')
    table(['后续补考','30 天内','31 至 90 天','超过 90 天','合计'],
          [[k,sum(i['days']<=30 for i in group),sum(30<i['days']<=90 for i in group),
            sum(i['days']>90 for i in group),len(group)] for k in issue_status
           for group in [[i for i in issues if i['status']==k]]],[1.5,1,1,1,1],pad=2)
    section(7,'期末遗留人员与培训',anchor='roster')

    inline_review('overdue')
    recent = [i for i in issues if i['days'] <= 90 and i['name'].strip() not in hidden]
    if recent:
        if 'overdue' not in attachments and len(review['overdue']['rows']) >= 20:
            story.append(PageBreak())
        sub(f'90 天以内的遗留 · {len(recent)} 项')
        if len(recent) != len(issues) - long_open:
            note(f'统计共 {len(issues)-long_open} 项，按名单展示范围列出 {len(recent)} 项。')
        table(['地区 / 部门','姓名','培训名称','次数','首次','最近','天数','后续补考'],
              [[department(i['site'], i['department']),i['name'],i['course'],i['count'],i['first'][2:],
                i['last'][2:],i['days'],i['status']] for i in recent],
              [97,38,157,28,52,52,31,60],pad=3,split_rows=False)
    if not recent and (not long_open or 'overdue' in attachments):
        note('本期没有可列出的 90 天以内遗留事项。')
    note('按遗留天数降序排列。人员是否离职、调岗或具备其他豁免条件需由所属部门确认。')

    section(8)
    sub('01    计划执行')
    note(f"本期核对 {plan['n']:,} 项计划，{plan['按期']:,} 项按期落实。按系统关联周计算，{len(late)} 场首考延迟至少三周。"
         + (f"其中 {len(flagged)} 场在实际开始周也有同名计划，请优先核对归属周次。" if flagged else '')
         + f"另有 {plan['未发布']} 项未查到发布、{plan['课程缺失']} 项课程缺失。")
    sub('02    培训质量')
    half = [sum(monthly[:6],Counter()),sum(monthly[6:],Counter())]
    if all(x['n'] for x in half):
        note(f"上半年每万首考人次未通过 {per(half[0])} 人次，下半年截至统计日为 {per(half[1])} 人次。未观看占本期首考未通过的 {pct(q['absent'],q['fail'])}。")
    else:
        note('尚无两个半年度的完整可比样本。')
    sub('03    重点人群与课程')
    if active:
        note(f'有 {len(active):,} 人出现首考未通过记录，其中 {behavior["全部未观看"]["people"]:,} 人在所有未通过的首考中均未观看课程。'
             f'共有 {repeated_absence["people"]:,} 人至少两次未观看，建议优先核对通知和排班。')
    else:
        note('本期没有已到期且明确未通过的首考记录。')
    if ranking('other'):
        k,x = ranking('other')[0]
        note(f"满足样本量的课程中，{data['titles'][k]}有 {x['other']} 人次未通过且未被归为“未观看”，占 {pct(x['other'],x['n'])}。优先核实是否实际参加考试，再评估题目或教学内容。")
    sub('04    整改与跟踪')
    note(f"首考未通过后，{q['未查到安排']} 人次未查到后续安排，{q['名单未见本人']} 人次在同轮补考中未见本人。期末仍有 {sum(i['days']>90 for i in issues)} 项遗留超过 90 天。建议先核对人员状态和线下记录，再确定补考名单。")
    sub('05    建议跟进清单')
    table(['建议节奏','核对对象','建议跟进方','完成依据'],[
        ['优先核实',f'超过 90 天的 {long_open} 项遗留','学员所属部门','逐项核对在岗情况、后续考核或豁免依据'],
        ['每周',f"未查到安排或名单未见本人的 {issue_status['未查到安排']+issue_status['名单未见本人']} 项遗留",'培训创建人','核实培训批次、学员名单与补考结果'],
        ['每月',f"未查到发布及课程缺失的 {plan['未发布']+plan['课程缺失']} 项计划",'计划所属部门','补齐课程、培训关联记录或线下凭证'],
        ['每季度',f'跨至少 3 个月首考未通过的 {len(repeated_months)} 人','学员所属部门','区分未观看与已学习，复核后续通过情况']
    ],[1,2.2,1.35,2.5],pad=3)
    note('各行核对对象可能重叠，不能相加。')
    note('将计划核对、学员通知、首次补考安排和最终通过记录放在同一轮培训中追踪。每月复核延迟三周以上的项目，季度对比每万首考未通过人次及 30 天转合格率，保留未解决事项直至确认结项。')
    if preview:
        note(f'本版截至 {last:%Y 年 %m 月 %d 日}。未结束的考核及后续补考可能改变正式年报结果。')
    for number, key in enumerate(attachments, 1):
        group = review[key]
        rows = group['rows']
        story.append(PageBreak())
        heading = p(f"附件 {number}　{group['title']} · {len(rows):,} {group['unit']}", 16, INK, 8)
        heading._training_anchor = 'attachment-' + key
        heading._attachment = key
        story.append(heading)
        review_table(key)
    doc.multiBuild(story)
    write_review(review_target, attachments)
    return doc.navigation

"""Printable monthly training brief."""
from collections import Counter
from datetime import date
from html import escape
from math import ceil

from reportlab.graphics.shapes import Drawing, Line, String, Circle, Rect
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Frame, LongTable, PageBreak, PageTemplate, Paragraph, Spacer, TableStyle

from .analysis_render import TrainingDocument, personnel_department, personnel_table
from .summary import release_label
from .personnel import location_hint
from .report_brief import cover, plan_focus, composition, people_cards
from .report_review import PeriodReview, first_people, visible_rows

FONT = 'RzMonthly'
ink, blue, teal, amber, pale, grey = map(colors.HexColor,
    ['#14324B','#235C97','#087C75','#B55727','#EAF2F8','#506B80'])
W, H = A4
width = W-76


def pct(a, b):
    return f'{a/b:.2%}' if b else '—'


def delta(a, b, key='fp', base='fn'):
    if not a[base] or not b[base]:
        return '—'
    return f"{100*(a[key]/a[base]-b[key]/b[base]):+.2f}"


def issue_department(issue):
    dept = issue['department'].strip()
    park = issue.get('personnel_park') or location_hint(dept) or '地区待核实'
    dept = dept.removeprefix(park).lstrip(' /-').replace(f'（{park}）', '').replace(f'({park})', '')
    return personnel_department(f'{park}/{dept}') if dept else park


def monthly_entries(roster):
    entries = []
    for item in roster:
        entries.append(dict(item, dept=issue_department(item), activity=item['training'], watch_status=item['result'],
                            type=item.get('type') or release_label(item['training']),
                            start=item.get('start') or '—', end=item.get('end') or item['deadline']))
    return entries


def monthly_personnel_table(roster):
    return personnel_table(monthly_entries(roster))


def first_exam_metrics(x):
    due = x['fn']
    failed = due - x['fp'] - x['fu']
    recovered = x['final'] - x['fp']
    def per_10k(n):
        return 10000 * n / due if due else None
    return dict(failed=failed, recovered=recovered, remaining=failed-recovered,
                rate=recovered / failed if failed else None,
                absent=per_10k(x['fa']), other=per_10k(failed-x['fa']), total=per_10k(failed))


def exam_chart(months, metrics, recovery=False):
    graph = Drawing(width, 112)
    def text(x, y, value, color=grey, anchor='middle'):
        graph.add(String(x, y, value, fontName=FONT, fontSize=8, fillColor=color, textAnchor=anchor))

    def bar(x, y, h, color):
        if h > 0:
            graph.add(Rect(x-17, y, 34, h, fillColor=color, strokeColor=None))

    keys = ('recovered', 'remaining') if recovery else ('absent', 'other')
    labels = ('月内补考转合格', '月末仍未合格') if recovery else ('未观看', '其余未通过')
    for j, label in enumerate(labels):
        graph.add(Rect(26+j*145, 100, 8, 8, fillColor=(teal,blue)[j], strokeColor=None))
        text(40+j*145, 101, label, ink, 'start')
    if recovery:
        graph.add(Line(327,104,345,104,strokeColor=amber,strokeWidth=2))
        text(351,101,'月内转合格率（右轴）',amber,'start')
    maximum = max(m['failed' if recovery else 'total'] or 0 for m in metrics)
    step = max(1, ceil(maximum/4))
    for tick in range(5):
        y = 16 + 17*tick
        graph.add(Line(26,y,width-32,y,strokeColor=pale))
        text(21,y-3,str(step*tick),anchor='end')
        if recovery:
            text(width-27,y-3,f'{tick*25}%',amber,'start')
    last = None
    for j, m in enumerate(metrics):
        x = 63+j*(width-132)/5
        text(x,2,months[j][5:]+'月')
        y = 16
        for k, color in zip(keys, (teal,blue)):
            h = (m[k] or 0)*17/step
            bar(x,y,h,color)
            y += h
        if not recovery:
            text(x,y+3,'—' if m['total'] is None else f"{m['total']:.1f}",ink)
        elif m['rate'] is not None:
            point = (x,16+68*m['rate'])
            if last:
                graph.add(Line(*last,*point,strokeColor=amber,strokeWidth=1.7))
            graph.add(Circle(*point,2.8,fillColor=amber,strokeColor=colors.white))
            last = point
        else:
            last = None
    return graph


def render_month(data, target, font, *, review_target=None):
    if FONT not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(FONT, font))
    month = data['month']
    stats = {m: {k: Counter(v) for k,v in areas.items()} for m, areas in data['stats'].items()}
    data = dict(data, subjects={k:Counter(v) for k,v in data['subjects'].items()},
                matrix={k:{a:Counter(v) for a,v in areas.items()} for k,areas in data['matrix'].items()},
                lowest=[Counter(v) for v in data['lowest']])
    parks = data['parks']
    areas = parks + ['全国']
    cur, old = stats[month], stats[data['previous']]
    c, b = cur['全国'], old['全国']
    titles = ['培训总体概览','年度培训计划执行','培训人员分析','培训课程质量分析','遗留问题及整改追踪','近六个月趋势与环比']
    doc = TrainingDocument(str(target), pagesize=A4, title=f'全国培训月报 {month}')
    story = []
    review = PeriodReview(FONT,width)

    def chrome(canvas, doc):
        canvas.setFillColor(ink)
        canvas.setFont(FONT, 9)
        canvas.drawString(38,H-33,'润泽科技    /    全国培训月报')
        canvas.drawRightString(W-38,H-33,month.replace('-', '  /  '))
        canvas.setStrokeColor(teal)
        canvas.line(38,H-43,W-38,H-43)
        canvas.setFillColor(grey)
        canvas.setFont(FONT,8)
        canvas.drawString(38,27,'内部使用    /    数据采集于 '+data['captured'][:10])
        canvas.drawRightString(W-38,27,f'{doc.page:02d}')

    doc.addPageTemplates(PageTemplate(id='main',frames=[Frame(32,42,W-64,H-95)],onPage=chrome, onPageEnd=review.footer))

    def para(text,size=9,color=ink,after=6):
        return Paragraph(escape(str(text)).replace("\n", "<br/>"),ParagraphStyle('p',fontName=FONT,
                         fontSize=size,leading=size*1.47,wordWrap='CJK',textColor=color,spaceAfter=after))

    compact = False

    def note(text):
        story.append(para(text,9,grey,3 if compact else 9))

    def sub(text):
        story.extend([Spacer(1,2 if compact else 5),para(text,12,teal,3 if compact else 6)])

    def section(n,title=None):
        if story:
            story.append(PageBreak())
        h=para(f'{n:02d}   {title or titles[n-1]}',18,ink,10)
        h._training_anchor=f's{n}'
        story.append(h)

    def table(headers,rows,weights=None,shades=None,padding=3,side=4):
        weights=weights or [1]*len(headers)
        if not rows:
            note('本期无对应记录。')
            return
        cells=[[para(v,8.3,blue if not i else ink,0) for v in row]
               for i,row in enumerate([headers]+rows)]
        t=LongTable(cells,colWidths=[width*w/sum(weights) for w in weights],repeatRows=1,splitInRow=1)
        t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#D9EAF6')),
            ('ROWBACKGROUNDS',(0,1),(-1,-1),[pale,colors.white]),
            ('VALIGN',(0,0),(-1,-1),'MIDDLE'),('LEFTPADDING',(0,0),(-1,-1),side+1),
            ('RIGHTPADDING',(0,0),(-1,-1),side),('TOPPADDING',(0,0),(-1,-1),padding),
            ('BOTTOMPADDING',(0,0),(-1,-1),padding)]+(shades or [])))
        story.extend([t,Spacer(1,3 if compact else 8)])

    def total(x):
        return x['first'] + x['retry']

    def due(x):
        return total(x) - x['open']

    result = first_exam_metrics(c)
    follow = Counter(i.get('follow_up') or '待核实' for i in data['issues'] if not i['closed'])
    actions = '，'.join(f'{label} {n} 项' for label,n in follow.most_common())
    cards = [('开始培训（场）',f'{total(c):,}',f'较上月 {total(c)-total(b):+,}'),
             ('应参训人数',f"{c['people']:,}",f"较上月 {c['people']-b['people']:+,}"),
             ('到期首考合格率',pct(c['fp'],c['fn']),f"上月 {pct(b['fp'],b['fn'])}"),
             ('月末遗留（项）',c['pending'],f"上月 {b['pending']} 项")]
    findings = [
        ('计划执行',plan_focus(data['plans'])),
        ('人员合格',f"本月开始且已到期的首考中有 {result['failed']} 人次未通过，其中 {result['recovered']} 人次在月内补考通过，"
                    f"截至月末仍有 {result['remaining']} 人次未合格。"),
        ('遗留追踪',f"上月结转 {c['carry']} 项，本月新增 {c['new']} 项、解决 {c['resolved']} 项，月末遗留 {c['pending']} 项。"
                   + (f"后续补考中，{actions}。" if actions else ''))]
    roster = data['outstanding']
    people = len({i['user_id'] for i in roster})
    if people:
        findings.append(('人员跟进', f'月末仍有 {people} 人涉及 {len(roster)} 人次未通过。请按同轮培训核对补考结果和下一次安排。'))
    if any(i['status']=='不符合' for i in data['plans']):
        findings.append(('计划复核','请创建人核对系统关联周及实际开始周，重点检查分批发布或同名课程的计划归属。'))
    story.extend(cover(FONT,width,'全国培训数据分析月报',f"统计月 {month}　 /　 对比月 {data['previous']}　 /　 按培训开始时间归月",cards,findings))
    note('首考和补考按开始时间归月。月末是否合格按同一人、同一轮培训的到期记录判断。')
    section(1)
    # Earlier snapshots combine unknown end dates with future deadlines.
    deadlines = [('已到期', due(c))]
    if 'missing_end' in c:
        deadlines.append(('未到期', c['open'] - c['missing_end']))
        if c['missing_end']:
            deadlines.append(('结束时间缺失', c['missing_end']))
    else:
        deadlines.append(('未到期或时间缺失', c['open']))
    note('培训按开始时间归月。截至月末，' +
         '，'.join(f'{v:,} 场{k}' for k,v in deadlines) + '。合格率仅统计已到期的培训。')
    rows=[]
    for title,metric in [('培训总数（场）',total),('首考（场）',lambda x:x['first']),
                         ('补考（场）',lambda x:x['retry']),('应参训人数（去重）',lambda x:x['people'])]:
        a,z = metric(c),metric(b)
        rows.append([title,f'{a:,}',f'{z:,}',f'{a-z:+,}'])
    for title,key,base in [('首考合格率','fp','fn'),('补考合格率','rp','rn')]:
        change=delta(c,b,key,base)
        rows.append([title,pct(c[key],c[base]),pct(b[key],b[base]),
                     change+' 个百分点' if change!='—' else '—'])
    rows.append(['月末遗留问题（项）',c['pending'],b['pending'],f"{c['pending']-b['pending']:+,}"])
    table(['指标','本月','上月','增减'],rows,[2,1,1,1.6])
    sub('各园区培训概览')
    table(['园区','培训总数（场）','首考（场）','补考（场）','应参训人数（人）','应参训人次','到期培训合格率'],
          [[a,f'{total(x):,}',x['first'],x['retry'],f"{x['people']:,}",f"{x['all']:,}",pct(x['pass'],x['n'])]
           for a in areas for x in [cur[a]]],[1,1.45,1.15,1.15,1.65,1.35,1.65])
    note('按培训组织部门归属园区。应参训人数按人员去重，同一人被安排参加多场培训，每场计 1 人次。全国人数单独去重。')
    sub('培训构成（场）')
    story.append(composition(FONT,width,[
        ('首考与补考','类型',[('首考',c['first']),('补考',c['retry'])]),
        ('园区分布','园区',[(a,total(cur[a])) for a in parks]),
        ('月末到期情况','到期',deadlines)]))


    section(2)
    from .plan_links import plan_tables, slot_reason, match_note
    heads, values, columns, rows = plan_tables(data['plans'],data['slots'],parks)
    sub('培训计划符合情况')
    table(heads,[values])
    note('优先按培训 ID 关联计划，以本月开始的首考为分母，比较实际开始周与计划周。补考不参与核对。')
    if message := match_note(data['plans']):
        note(message)
    sub('年度计划落实情况')
    table(columns,rows)
    note('计划按周一归月，同部门、同主题、同周合计一项。多批首考中只要有一场按期开始，该项即为按期。'
         '按期率以本月计划项数为分母。按取数时的关联记录回看，跨月同周仍算按期，次月开始的培训不计入本月场次。')
    from .summary import ONBOARDING_NOTE
    note(ONBOARDING_NOTE)
    exceptions = []
    differences = []
    for slot in data['slots']:
        if slot['status']=='按期':
            continue
        day = date.fromisoformat(slot['date'])
        planned = f'第{day.isocalendar().week}周'
        if slot['starts']:
            if any(v.startswith(month) for v in slot['starts']):
                continue
            actual = min(slot['starts'])[:10]
            week = date.fromisoformat(actual).isocalendar().week
            reason = f'跨月{slot["status"]}，实际在第{week}周开始，未计入本月首考。'
        else:
            actual = '—'
            reason = slot_reason(slot, '月')
        exceptions.append([slot['department'],slot['project'],'—',planned,actual,reason])
    for item in data['plans']:
        if item['status']=='符合':
            continue
        planned = '、'.join(f'第{int(w[-2:])}周' for w in item['planned_weeks']) or '—'
        reason = item['reason']
        if item['status']=='不符合':
            reason = f"计划{planned}，实际第{int(item['published_week'][-2:])}周，{item['direction']}开展。"
        target_rows = differences if item['status']=='不符合' else exceptions
        target_rows.append([item['department'],item['training_name'],item['creator'],planned,item['published_at'][:10],reason])
    for key, label, items in [('schedule','培训开始周偏差',differences), ('unconfirmed','计划异常及待核实',exceptions)]:
        if items:
            story.extend(review.detail(key,label,'场' if key=='schedule' else '条',
                ['来源部门','培训名称或计划项目','创建人','计划周','实际开始','核对原因'],items,
                [1.6,3.6,1,1,1.4,2.8],note='按实际开始周核对，分批培训需确认关联计划周。'))
    note('计划已关联本月首考时仅列培训记录，未发布按本部门系统内可查记录判断。')

    section(3)
    failures = data.get('first_failures')
    if failures is not None:
        learners = first_people([dict(i, dept=issue_department(i), type='首考',
            watch_status='未观看' if i['absent'] else '其他') for i in failures])
        pending_ids = {i['user_id'] for i in roster if i['first_this_month']}
        failed_ids = {i['user_id'] for i in failures}
        story.append(people_cards(FONT,width,[('至少一次首考未通过',len(failed_ids)),
            ('补考后已全部通过',len(failed_ids - pending_ids)),('首考后仍有未通过',len(failed_ids & pending_ids))]))
        note('按学员 ID 去重，限本月开始且已到期的首考。同一人仍有一场未通过就计入右侧人数。仅参加补考的人员另计。')
    sub('到期首考表现（单位为人次）')
    headers=['园区','应参训','合格','未观看','考试未合格','合格率','上月','变化¹']
    rows=[]
    if c['fu']:
        headers.insert(5,'结果待核实')
    for a in areas:
        x=cur[a]
        row=[a,x['fn'],x['fp'],x['fa'],x['fn']-x['fp']-x['fa']-x['fu'],pct(x['fp'],x['fn']),
             pct(old[a]['fp'],old[a]['fn']),delta(x,old[a])]
        if c['fu']:
            row.insert(5,x['fu'])
        rows.append(row)
    table(headers,rows)
    note('¹ 变化单位为百分点。未观看指没有首次学习时间且学习次数和时长均为零。考试未合格指其余未取得合格记录的人次，可能包含尚未参加考试的人员。')
    sub('首考未通过后，月内有多少人次补考通过？')
    table(['园区','首考不合格','补考转合格','月末不合格','首考合格率','月末合格率'],
          [[a,x['fn']-x['fp']-x['fu'],x['final']-x['fp'],x['fn']-x['final']-x['fu'],pct(x['fp'],x['fn']),pct(x['final'],x['fn'])]
           for a in areas for x in [cur[a]]])
    note('按本月开始并已到期的首考人次追踪，扣除月底前补考通过的人次。跨月补考和仅参加补考的人员另计。')
    sub('到期考核不合格情况（含补考，单位为人次）')
    headers=['未观看','考试未合格','合计','其中补考不合格']
    values=[c['absent'],c['other'],c['absent']+c['other'],c['rn']-c['rp']-c['unknown']+c['fu']]
    if c['unknown']:
        headers.append('结果待核实')
        values.append(c['unknown'])
    table(headers,[values])
    note('本表逐场累计，包含后来补考通过的首考记录。' + ('结果待核实表示接口缺少完成标记，未计入不合格名单。' if c['unknown'] else ''))

    if failures is not None:
        followup = [i for i in failures if i['follow_up'] in ('未查到安排','名单未见本人')]
        if followup:
            story.extend(review.detail('followup','补考安排与名单待核实','人次',
                ['园区 / 部门','姓名','首考培训名称','首考到期','安排情况'],
                [[issue_department(i),i['name'],i['training'],i['deadline'],i['follow_up']] for i in followup],
                [100,55,190,80,85],note='核对至首考到期后的下一周周日，观察期未满不判为缺少安排。'))
            note('仅核对观察期已满、首考到期至次周周日未查到本人补考安排的记录，需再确认人员状态或线下安排。')

    initial=sum(i['first_this_month'] for i in roster)
    extra = len(roster) - initial
    note(f"截至月末，仍有 {people} 人、{len(roster)} 人次不合格。"
         + (f"其中 {initial} 人次来自本月首考，另有 {extra} 人次仅在本月补考中出现。" if extra else '')
         + '同一人同一轮培训只列最近一次到期结果。')
    entries = monthly_entries(roster)
    story.extend(review.roster('月末不合格人员清单',entries,personnel_table(visible_rows(entries,review.hidden))))
    if failures is not None:
        story.extend(review.first_lists(learners))
    section(4)
    sub('已到期首考 · 按年度计划专业')
    table(['专业','场次','应参训人次','合格人次','合格率','未观看率'],
          [[k,v['activities'],v['n'],v['pass'],pct(v['pass'],v['n']),pct(v['absent'],v['n'])]
           for k,v in sorted(data['subjects'].items())],[1.6,1,1,1,1,1])
    sub('首考合格率较低的培训 · 最多十项')
    table(['培训名称','来源部门','创建人','应参训人数','未过人数','合格率'],
          [[i['name'],i['dept'],i['creator'],i['n'],i['n']-i['pass'],pct(i['pass'],i['n'])]
           for i in data['lowest']],[4,1.65,1,1.2,1.1,1.1])
    note('仅列应参训不少于 10 人且未全员合格的已到期首考，按合格率从低到高排序。')
    sub('同类课程跨园区首考合格率')
    matrix=[]
    shades=[]
    subjects=[(k,v) for k,v in data['matrix'].items() if len(v)>1]
    for key,group in sorted(subjects,key=lambda t:-sum(v['n'] for v in t[1].values()))[:6]:
        line=[key]
        for j,a in enumerate(parks,1):
            v=group.get(a)
            line.append(pct(v['pass'],v['n']) if v else '—')
            if v:
                color='#D4EFE8' if v['pass']==v['n'] else '#FCE3D5' if v['pass']<.95*v['n'] else '#F9EFCB'
                shades.append(('BACKGROUND',(j,len(matrix)+1),(j,len(matrix)+1),colors.HexColor(color)))
        matrix.append(line)
    table(['计划主题']+parks,matrix,[2.5]+[1]*len(parks),shades)
    note('按统一后的计划主题归组，展示覆盖至少两个园区且参训人次最多的六类。绿为全员通过，黄为 95% 至不足 100%，橙为低于 95%，横线表示无数据。')

    compact = True
    section(5)
    table(['园区','上月结转','本月新增','本月解决','月末遗留','解决率'],
          [[a,x['carry'],x['new'],x['resolved'],x['pending'],pct(x['resolved'],x['carry']+x['new'])]
           for a in areas for x in [cur[a]]],padding=2)
    note('回溯近六个月，同一人同一培训连续两次未通过计一项。自第二次到期起算，补考通过后结项。')
    pending=sorted([v for v in data['issues'] if not v['closed']],key=lambda i:-i['days'])
    if data['repeated']:
        story.extend(review.detail('courses','至少三项不同课程首考未通过','人',
            ['部门','姓名','首考场次','未过课程','未观看人次','首考合格率'],
            [[issue_department(i),i['name'],i['n'],i['failed'],i['absent'],pct(i['passed'],i['n'])]
             for i in data['repeated']],[2,1,1,1,1.1,1.2]))
        note('未过课程按课程 ID 去重，无法取得唯一课程 ID 时按培训名称归组。')
    sub('月末遗留时长与补考安排')
    buckets = [('0 至 7 天',0,7), ('8 至 14 天',8,14), ('15 至 30 天',15,30), ('超过 30 天',31,float('inf'))]
    durations = '，'.join(f"{label} {sum(lo <= i['days'] <= hi for i in pending)} 项" for label,lo,hi in buckets)
    note(f'月末共遗留 {len(pending)} 项。按遗留时长分，{durations}。')
    note('人员归属以参训记录及本次核对结果为准，园区汇总按培训发布地统计。')
    note('补考核对至最近一次未通过的下一周周日。月末未到该日且未见安排时，标为观察期未满。')
    if len(pending)>12 and len(pending)<=50:
        story.append(PageBreak())
    for key,label,items in [('overdue','超过 90 天的遗留',[i for i in pending if i['days']>90]),
                            ('recent','90 天以内的遗留',[i for i in pending if i['days']<=90])]:
        if items:
            story.extend(review.detail(key,label,'项',['地区 / 部门','姓名','培训名称','次数','首次','最近','天数','后续补考'],
                [[issue_department(i),i['name'],i['course'],i['count'],i['first'][:10],
                  i['last'][:10],i['days'],i.get('follow_up','待核实')] for i in items],
                [81,42,153,27,58,58,30,67],note='从同轮连续第二次未通过的到期日起计算，仅列月末尚未解决的事项。'))

    section(6)
    series=[stats[m]['全国'] for m in data['months']]
    def trend(title,sets):
        sub(title)
        graph=Drawing(width,81)
        values=[v for _,seq in sets for v in seq if v is not None] or [0]
        high=max(values) or 1
        for j,(label,seq) in enumerate(sets):
            color=[blue,teal,amber][j]
            graph.add(String(12+j*168,69,label,fontName=FONT,fontSize=9,fillColor=color))
            last=None
            for k,v in enumerate(seq):
                x=31+k*89
                if not j:
                    graph.add(String(x,4,data['months'][k][5:]+'月',fontName=FONT,fontSize=8,fillColor=grey,textAnchor='middle'))
                    graph.add(Line(x,18,x,60,strokeColor=pale))
                if v is None:
                    last=None
                    continue
                y=22+35*v/high
                if last:
                    graph.add(Line(*last,x,y,strokeColor=color,strokeWidth=1.5))
                graph.add(Circle(x,y,2.5,fillColor=color,strokeColor=color))
                last=(x,y)
        story.append(graph)
        table(['指标']+[m[5:]+'月' for m in data['months']],
              [[label]+list(seq) for label,seq in sets],[1.45]+[1]*6,padding=2)
    metrics = [first_exam_metrics(x) for x in series]
    headers = ['指标'] + [m[5:]+'月' for m in data['months']]
    sub('首考未通过原因 · 每万参训人次')
    story.append(exam_chart(data['months'], metrics))
    table(headers, [[label]+[f'{m[key]:.1f}' if m[key] is not None else '—' for m in metrics]
                    for label,key in [('未观看','absent'), ('其余未通过','other')]], [1.6]+[1]*6, padding=2)
    note('以当月开始且到期的首考人次为基数。其余未通过含未应考情况，排除结果未知者。')
    sub('首考未通过后的补考结果 · 人次')
    story.append(exam_chart(data['months'], metrics, recovery=True))
    table(headers, [[label]+[m[key] for m in metrics] for label,key in
                    [('首考未通过','failed'), ('补考转合格','recovered'), ('月末仍未合格','remaining')]]
          + [['转合格率']+[pct(m['recovered'],m['failed']) for m in metrics]], [1.6]+[1]*6,padding=2)
    note('转合格率为首考未通过人次中当月补考通过的比例。月末首考可供补考的时间较短。')
    trend('遗留问题 · 项',[(label,[x[key] for x in series]) for key,label in [('new','新增'),('resolved','解决'),('pending','月末遗留')]])

    before, now = metrics[-2:]
    comparison = []
    if before['total'] is not None and now['total'] is not None:
        comparison.append(f"每万首考人次中，未通过由 {before['total']:.1f} 变为 {now['total']:.1f} 人次。")
    if before['rate'] is not None and now['rate'] is not None:
        comparison.append(f"月内转合格率由 {before['rate']:.2%} 变为 {now['rate']:.2%}。")
    comparison.append(f"月末遗留由 {b['pending']} 项变为 {c['pending']} 项。")
    story.append(para('本月环比  ' + ''.join(comparison),9,ink,3))
    note('历史月份按本次采集的人员状态和可见计划回溯，未保存历史版本的变更无法还原。')

    review.finish(story, review_target)
    doc.multiBuild(story)
    return doc.navigation

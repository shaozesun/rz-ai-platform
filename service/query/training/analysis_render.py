"""Training report with a wide history table and clickable PDF navigation."""
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
import re

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import BaseDocTemplate, Frame, LongTable, PageBreak, PageTemplate, Paragraph, Spacer, TableStyle
from .report_brief import cover, plan_focus, composition, people_cards
from .report_review import PeriodReview, first_people, visible_rows

from .analysis import analyze
from .summary import reporting_week, ONBOARDING_NOTE

BLUE = colors.HexColor('#134b70')
TINT = colors.HexColor('#e9f3fa')
LINE = colors.HexColor('#d9e7f0')
MUTED = colors.HexColor('#71859a')


def personnel_department(value):
    """Display the parent department, without shifts or shift leaders."""
    park, separator, dept = value.replace(' / ', '/').partition('/')
    if not separator:
        dept, park = park, ''
    if park and dept.startswith(park):
        dept = dept[len(park):]
    if '分部' in dept:
        dept = dept.split('分部', 1)[0] + '分部'
    else:
        dept = re.sub(r'[A-DＡ-Ｄ](?:班)?组.*$', '', dept)
        dept = re.sub(r'(?:常白|供配电|制冷|智能化)组[（(].*$', '', dept)
    return f'{park}/{dept}' if park else dept


def personnel_names(items):
    groups = {}
    for item in items:
        department = personnel_department(item['dept'])
        names = groups.setdefault(department, {})
        name = item['name']
        if item['watch_status'] == '观看状态待核对':
            name += '（观看状态待核对）'
        names[item['user_id']] = name
    return '\n\n'.join(f"（{dept}）\n{'、'.join(names.values())}"
                         for dept, names in groups.items()) or '—'


def personnel_table(items):
    """Group the latest supplied results by exam and department."""
    exceptions = {}
    for item in items:
        group = exceptions.setdefault(item['activity_id'], {**item, 'unwatched': [], 'unqualified': []})
        group['unwatched' if item['watch_status'] == '未观看' else 'unqualified'].append(item)
    rows = sorted(exceptions.values(), key=lambda x:(x['type']!='首考', x['activity'], x['activity_id']))
    return (['类型','培训名称','开始时间','结束时间','未观看名单','不合格人员'],
                       [[x['type'],x['activity'],x['start'],x['end'],
                         personnel_names(x['unwatched']),personnel_names(x['unqualified'])] for x in rows], [30,110,60,60,125,125])


class TrainingDocument(BaseDocTemplate):
    def beforeDocument(self):
        self.navigation = []
        self.attachment = None
        self.canv.showOutline()

    def afterFlowable(self, flowable):
        if key := getattr(flowable, '_review_source', None):
            self.canv.bookmarkPage('source-' + key)
        if key := getattr(flowable, '_attachment', None):
            self.attachment = key
        key = getattr(flowable, '_training_anchor', None)
        if key:
            title = getattr(flowable, '_toc_title', None) or flowable.getPlainText()
            level = getattr(flowable, '_training_level', 0)
            self.canv.bookmarkPage(key)
            self.canv.addOutlineEntry(title, key, level=level, closed=False)
            self.notify('TOCEntry', (level, title, self.page, key))
            self.navigation.append({'title': title, 'page': self.page, 'anchor': key, 'level': level})


def render_pdf(snapshot, target: Path, font: str, scope: str, *, review_target=None):
    snapshot = reporting_week(snapshot)
    a = analyze(snapshot)
    o = a['overview']
    first, retake = a['by_type']
    if 'RzTraining' not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont('RzTraining', font))
    body = ParagraphStyle('Body', fontName='RzTraining', fontSize=9, leading=15,
                          wordWrap='CJK', spaceAfter=8, textColor=colors.HexColor('#22303f'))
    small = ParagraphStyle('Small', parent=body, fontSize=8, leading=12, spaceAfter=0)
    heading = ParagraphStyle('Heading', parent=body, fontSize=18, leading=25,
                             textColor=BLUE, spaceAfter=12, spaceBefore=8)
    subheading = ParagraphStyle('Subheading', parent=heading, textColor=colors.HexColor('#08786D'), fontSize=11, leading=18, spaceBefore=14)
    meta = ParagraphStyle('Meta', parent=body, fontSize=8, leading=14, textColor=MUTED)

    def p(text, style=body):
        return Paragraph(escape(str(text if text is not None else '未提供')).replace('\n', '<br/>'), style)

    def pct(value):
        return f'{value:.2%}' if value is not None else '—'

    def section(text, anchor, *, level=0):
        flow = p(text, heading if level == 0 else subheading)
        flow._training_anchor = anchor
        flow._training_level = level
        return flow

    def table(headers, rows, widths):
        if not rows:
            return p('本期无对应记录。')
        t = LongTable([[p(h, small) for h in headers]] + [[p(c, small) for c in row] for row in rows],
                      colWidths=widths, repeatRows=1, hAlign='LEFT', splitInRow=1)
        t.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), TINT), ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), 5), ('RIGHTPADDING', (0, 0), (-1, -1), 5),
            ('TOPPADDING', (0, 0), (-1, -1), 7), ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
            ('LINEBELOW', (0, 0), (-1, 0), .6, colors.HexColor('#7ba7cf')),
            ('LINEBELOW', (0, 1), (-1, -1), .25, LINE),
        ]))
        return t

    end_date = datetime.fromisoformat(snapshot['end_exclusive']).date() - timedelta(days=1)
    period = f"{snapshot['start'][:10]} ~ {end_date}"
    captured = snapshot['snapshot_at'][:16].replace('T', ' ')
    from .plan_timing import report_timing
    timing = report_timing(snapshot, snapshot['publication_timing']) if 'publication_timing' in snapshot else None
    previous = snapshot.get('previous_week', {})
    prior = analyze(previous['snapshot']) if previous.get('available') else None
    due, ongoing = [next(x for x in a['by_phase'] if x['phase'] == name) for name in ('已到期','进行中')]
    old_due = next(x for x in prior['by_phase'] if x['phase'] == '已到期') if prior else None
    baseline = '前一周数据暂缺'
    if prior:
        before = prior['overview']
        prev = previous['snapshot']
        period_before = prev['start'][:10]+' 至 '+(datetime.fromisoformat(prev['end_exclusive'])-timedelta(days=1)).strftime('%Y-%m-%d')
        baseline = '对比周 ' + period_before

    def change(key):
        return f"较前一周 {o[key]-before[key]:+,}" if prior else '暂无对比'

    cards = [('开始培训（场）',o['activities'],change('activities')),
             ('应参训人数',f"{o['people']:,}",change('people')),
             ('已到期（场）',due['activities'],f"进行中 {ongoing['activities']} 场"),
             ('到期合格率',pct(due['pass_rate']),f"前一周 {pct(old_due['pass_rate'])}" if prior else '暂无对比')]
    review = PeriodReview('RzTraining',510)
    expired_pending = [dict(x, dept=personnel_department(x['dept'])) for x in a['pending'] if x['phase']=='已到期']
    failed = first_people(expired_pending)
    expired_people = len({x['user_id'] for x in expired_pending})
    expired_unwatched = sum(x['watch_status']=='未观看' for x in expired_pending)
    history = a.get('retake_history')
    from .retake_history import compact_unresolved
    compact = compact_unresolved(history or {})
    unknown = f"{due['unknown']} 人次状态待核对。" if due['unknown'] else ''
    findings = [
        ('培训规模',f"本周开始的培训包括首考 {first['activities']} 场、补考 {retake['activities']} 场，共计 {o['total']:,} 人次。"),
        ('计划执行',plan_focus(timing['details']) if timing is not None else '年度计划核对数据尚未取得。'),
        ('到期结果',f"已到期培训应参训 {due['total']:,} 人次，其中 {due['passed']:,} 人次合格，"
                    f"{due['pending']} 人次未合格。{unknown}"
                    f"进行中的 {ongoing['total']:,} 人次暂不计入到期合格率。")]
    if expired_pending:
        findings.append(('人员跟进', f'未合格记录涉及 {expired_people} 人，其中有 {expired_unwatched} 人次未观看。'
                         '请先核对未观看人员的培训通知和排班，再核实其他人员的考试记录。'))
    if compact:
        findings.append(('遗留追踪',f'本期有 {len(compact)} 项同轮连续未通过记录，请核实后续补考名单和时间。'))
    if timing and timing['mismatched']:
        findings.append(('计划复核','请创建人逐场核对实际开始周和系统关联周，分批培训需先确认计划批次。'))
    region = '全国' if scope.startswith('全国') else scope
    story = cover('RzTraining',510,f'{region}培训数据分析周报',f'{period}　 /　 {baseline}',cards,findings)
    story.append(p('统计按培训开始时间归周。首考按计划周核对，补考单独追踪。已到期考核按取数时的人员状态统计。',meta))
    story += [PageBreak(), section('01   培训概览', 'training-1'),
              p('本章按取数时的培训进度汇总，包含进行中的培训。已到期考核结果见第三章。')]
    if snapshot.get('published_count') is not None:
        story.append(p(f"补充发布信息：本报告周按系统创建时间统计发布培训 {snapshot['published_count']} 项；正文按培训开始时间统计。", meta))
    parks = snapshot.get('park_overview', [])
    if parks:
        story.append(section('园区培训概览', 'training-parks', level=1))
        story += [table(['园区', '培训活动数', '参训人数', '参训人次', '尚未合格人次', '当前合格率'],
                   [[r['park'],r['activities'],r['people'],r['person_records'],r['learning_incomplete'],
                     pct(r['learning_complete']/r['person_records']) if r['person_records'] else '—'] for r in parks], [85]*6)]
        highest = max(parks, key=lambda r:r['activities'])
        story.append(p(f"{highest['park']}园区本期开始的培训活动最多，共 {highest['activities']} 项；各园区合格率按合格人次除以应参训人次计算。"))
    story.append(section('培训首补考构成', 'training-types', level=1))
    if o['activities']:
        story.append(composition('RzTraining',510,[
            ('培训场次','场次',[(x['type'],x['activities']) for x in a['by_type']]),
            ('应参训人次','人次',[(x['type'],x['total']) for x in a['by_type']]),
            ('取数时到期情况（场）','到期',[(x['phase'],x['activities']) for x in a['by_phase'] if x['activities']])]))
        story.append(p(f"补考占培训场次的 {retake['activities']/o['activities']:.1%}，占应参训人次的 {pct(retake['total']/o['total'] if o['total'] else None)}。"))
    story += [table(['培训类型','培训活动数','参训人数','参训人次','尚未合格人次','当前合格率'],
                    [[x['type'],x['activities'],x['people'],x['total'],x['pending'],pct(x['pass_rate'])] for x in a['by_type']],[85]*6),
              p(f"首考培训 {first['activities']} 项，合格率 {pct(first['pass_rate'])}；补考培训 {retake['activities']} 项，合格率 {pct(retake['pass_rate'])}。人数按人员ID去重，人次按每项培训分别累计。"),
              PageBreak(), section('02   年度计划执行','training-2')]
    if timing is not None:
        from .plan_links import plan_tables, slot_reason, match_note
        heads, values, columns, rows = plan_tables(timing['details'],timing['slots'])
        message = match_note(timing['details'])
        story += [section('培训计划符合情况','training-compliance',level=1),
                  table(heads,[values],[510/len(heads)]*len(heads)),
                  p('优先按培训 ID 关联年度计划，比较实际开始周与计划周。符合率以本周开始的首考场次为分母，补考不参与核对。' + message),
                  section('年度计划落实情况','training-execution',level=1),
                  table(columns,rows,[510/len(columns)]*len(columns)),
                  p('同部门、同主题、同周合计一项。关联的多批首考中有一场按期开始即计为按期。按期率以本周计划项数为分母。')]
        if any(r['activity'].get('onboarding') for r in snapshot['activities']):
            story.append(p(ONBOARDING_NOTE))
        exceptions = [i for i in timing['slots'] if not i['starts']]
        mismatches=[r for r in timing['details'] if r['status']=='不符合']
        if mismatches:
            story.extend(review.detail('schedule','培训开始周偏差','场',
                ['部门','培训名称','创建人','开始时间','计划周','核对原因'],
                [[r.get('department','未提供'),r['training_name'],r.get('creator','未提供'),r['published_at'],
                  '、'.join(r['planned_weeks']),r['reason']] for r in mismatches],[63,130,46,70,62,139],
                note='按首考开始周与关联计划周比较，补考不参与核对。'))
        if exceptions:
            story.extend(review.detail('missing','未找到对应首考的计划','项',
                ['部门','计划项目','计划周起始日','核对结果'],
                [[i['department'],i['project'],i['date'],slot_reason(i,'周')] for i in exceptions],
                [90,140,85,195],note='仅依据本部门系统记录核对。'))
            story.append(p('未发布按本部门系统内可查记录判断。'))
        if timing['unconfirmed']:
            story.extend(review.detail('unconfirmed','计划周待核实','场',['部门','培训名称','待确认原因'],
                [[r.get('department','未提供'),r['training_name'],r['reason']] for r in timing['details']
                 if r['status']=='待确认'],[80,230,200]))
    else:
        story.append(p('年度计划核对数据尚未取得。'))
    story += [PageBreak(), section('03   培训人员分析','training-3'),
              people_cards('RzTraining',510,[('首考未观看',sum(r['absent']>0 for r in failed)),
                  ('至少两次首考未通过',sum(r['fail']>=2 for r in failed)),('到期未合格（含补考）',expired_people)]),
              p('按学员 ID 去重，各组可重叠。仅统计本周开始且取数时已到期的考核，后续补考通过不改写原场次结果。'),
              table(['时间状态','培训活动数','参训人次','合格人次','尚未合格人次','当前合格率'],
                    [[x['phase'],x['activities'],x['total'],x['passed'],x['pending'],pct(x['pass_rate'])]
                     for x in a['by_phase'] if x['phase'] in ('已到期','进行中')],[80,80,90,85,90,85])]
    story.append(section('到期考核结果','training-pending-people',level=1))
    story.append(p(f"已到期培训中未合格 {len(expired_pending)} 人次，涉及 {expired_people} 人，其中未观看 {expired_unwatched} 人次。"))
    story.extend(review.roster('未合格人员清单', expired_pending,
                                personnel_table(visible_rows(expired_pending, review.hidden))))
    story.extend(review.first_lists(failed))

    story += [PageBreak(), section('04   遗留问题追踪','training-4')]
    if history is None:
        story.append(p('补考历史尚未采集。'))
    elif not compact:
        story.append(p('本期可核验的已到期培训中，未发现连续两次未通过的人员。'))
    else:
        story.extend(review.detail('history','同轮连续未通过','项',['人员所在部门','姓名','未通过次数','对应考试名称'],
                    [[personnel_department(r['dept']),r['name'],r['failures'],
                      '\n'.join(f"{i+1}. {name}" for i,name in enumerate(r['exams']))] for r in compact],
                    [100,60,70,280],note='同一人同轮培训连续两次未通过，后续未查到通过记录。'))

    story += [PageBreak() if compact else Spacer(1,24), section('05   周度对比','training-5')]
    if prior:
        story.append(p(f'本期（{period}）与前一统计周（{period_before}）均按开始时间筛选。'))
        rows = [[name,before[key],o[key],f"{o[key]-before[key]:+d}"] for name,key in
                [('培训场次','activities'),('应参训人数','people'),('应参训人次','total')]]
        rows += [[name,old_due[key],due[key],f"{due[key]-old_due[key]:+d}"] for name,key in
                 [('到期场次','activities'),('到期应参训人次','total'),('到期合格人次','passed'),('到期未合格人次','pending')]]
        diff = '无可比基数'
        if None not in (due['pass_rate'],old_due['pass_rate']):
            diff = f"{(due['pass_rate']-old_due['pass_rate'])*100:+.2f} 个百分点"
        rows.append(['到期合格率',pct(old_due['pass_rate']),pct(due['pass_rate']),diff])
        story.append(table(['指标','前一周','本期','变化'],rows,[150,110,110,140]))
        if before['activities'] and o['activities']:
            story.append(p(f"取数时，前一周培训已有 {old_due['activities']/before['activities']:.1%} 到期，"
                           f"本期已有 {due['activities']/o['activities']:.1%} 到期。两周到期范围可能不同，合格率变化仅反映已到期部分。"))
    else:
        story.append(p('前一统计周数据尚未取得，暂不作周度比较，避免将缺失数据当作零。'))
    story += [Spacer(1,14), p(f'统计说明：人员状态为取数时快照（{captured}），无法还原历史截止状态。主统计仅按培训开始时间在报告周内筛选；历史记录不重复计入本期总量。', meta)]

    review.finish(story, review_target)

    def decorate(canvas, doc):
        canvas.setFont('RzTraining', 7)
        canvas.setFillColor(MUTED)
        width, height = doc.pageTemplate.pagesize
        canvas.drawString(42, height-24, '润泽科技    /    培训统计')
        canvas.setStrokeColor(LINE)
        canvas.line(42,height-33,width-42,height-33)
        canvas.line(42,37,width-42,37)
        canvas.drawRightString(width-42, height-24, '培训数据分析周报')
        canvas.drawString(42, 22, period)
        canvas.drawRightString(width-42, 22, str(doc.page))
    doc = TrainingDocument(str(target), pagesize=A4, leftMargin=42, rightMargin=42,
                           topMargin=42, bottomMargin=42, title='培训数据分析周报', author='智能运维平台')
    def page_template(name, size):
        width, height = size
        frame = Frame(42, 42, width-84, height-84, id=name, leftPadding=0, rightPadding=0,
                      topPadding=0, bottomPadding=0)
        return PageTemplate(id=name, frames=[frame], onPage=decorate, onPageEnd=review.footer, pagesize=size)
    doc.addPageTemplates([page_template('portrait', A4)])
    doc.multiBuild(story)
    return doc.navigation

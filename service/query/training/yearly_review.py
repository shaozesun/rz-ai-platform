"""One set of annual review rows for the PDF attachments and the platform dialog."""
from .analysis_render import personnel_department
from .report_review import review_group


def department(site, dept):
    return personnel_department(site + '/' + dept.removeprefix(site).lstrip(' /-'))


def review_groups(data, flagged, *, hidden_names=frozenset()):
    groups = {}
    def add(key, title, unit, note, columns, rows):
        groups[key] = review_group(title, unit, note, columns, rows, hidden_names)

    for key, field, minimum, title, label, description in [
        ('unseen', 'absent', 1, '首考未观看人员', '未观看次数', '至少一次未观看且首考未通过。'),
        ('repeat', 'fail', 2, '重复首考未通过人员', '未通过次数', '累计至少两次首考未通过，课程可以不同。'),
        ('pending', 'pending', 1, '仍有培训未通过人员', '未通过场数', '截至统计日仍未查到同轮补考通过记录。'),
    ]:
        selected = [u for u in data['personnel'] if u.get(field, 0) >= minimum]
        selected.sort(key=lambda u: (-u[field], u['site'], u['dept'], u['name']))
        add(key, title, '人', description + '仅统计本年已到期首考，每人列一次，补考不增加次数。',
            ['园区 / 部门', '姓名', label],
            [[department(u['site'], u['dept']), u['name'], u[field]] for u in selected])

    plans = data['plans']['details']
    deviations = sorted((p for p in plans if p['direction'] in ('提前', '延迟')),
                        key=lambda p: (-p['gap'], p['department'], p['published_at'], p['activity_id']))
    add('schedule', '培训开始周偏差', '场',
        '按实际开始周与系统关联计划周比较。标注“核对”的场次在实际开始周另有同名计划，请先核实关联周。',
        ['发布部门', '培训名称', '创建人', '计划周', '实际开始', '偏差', '培训 ID'],
        [[p['department'], p['training_name'], p['creator'], p['planned_weeks'][0], p['published_at'][:10],
          f"{p['direction']}{abs(p['gap'])}周" + (' 核对' if p['activity_id'] in flagged else ''),
          p['activity_id']] for p in deviations])

    exams = {p['activity_id']: p for p in plans}
    followup = [t for t in data['tracked'] if t['status'] in ('未查到安排', '名单未见本人')]
    rows = []
    for t in sorted(followup, key=lambda t: (t['status'], t['start'], t.get('activity_id', ''))):
        exam = exams.get(t.get('activity_id'), {})
        rows.append([department(t['site'], t.get('dept') or '部门待核实'), t.get('name', '未留存'),
                     exam.get('training_name', '未留存'), exam.get('creator', '—'), t['start'],
                     t['status'], '已通过' if t['days'] is not None else '未查到通过'])
    note = '按首考到期日及后续补考名单核对。未查到安排或名单未见本人，需结合线下记录核实。'
    if any('activity_id' not in t for t in followup):
        note += '历史快照缺少部分明细，无法还原的字段标为未留存。'
    add('followup', '补考安排与名单待核实', '人次', note,
        ['园区 / 部门', '姓名', '首考培训名称', '创建人', '首考到期', '安排情况', '同轮结果'], rows)
    add('overdue', '超过 90 天的遗留', '项', '自同一轮培训连续第二次未通过的到期日计算，仅列尚未解决的事项。',
        ['园区 / 部门', '姓名', '培训名称', '未通过次数', '最近到期', '遗留天数', '后续补考'],
        [[department(i['site'], i['department']), i['name'], i['course'], i['count'], i['last'], i['days'], i['status']]
         for i in data['issues'] if i['days'] > 90])
    return groups

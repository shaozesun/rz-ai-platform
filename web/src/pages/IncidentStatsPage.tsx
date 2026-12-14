import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  ArrowUpRight, BarChart3, ChevronRight, Clock, Download, FileSpreadsheet, Loader2, Moon,
  RefreshCw, Sun, XCircle,
} from 'lucide-react';
import type { DateRange } from 'react-day-picker';
import { PlatformShell } from '@/components/platform-shell';
import { BoardHeader, type Crumb } from '@/components/board-header';
import { RecordsTable } from '@/components/RecordsTable';
import { FullScreenOverlay } from '@/components/full-screen-overlay';
import { FilterSelect, type Opt } from '@/components/filter-select';
import { DateRangeFilter } from '@/components/date-range-filter';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';
import {
  fetchIncidentArtifactBlob, getIncidentPeriodSheets, incidentPeriodSheetUrl,
  listIncidentPeriods,
  type IncidentParkRun, type IncidentPeriod, type IncidentPeriodSheets,
} from '@/api/scheduledTasks';

const CADENCE_OPTS: Opt[] = [
  { value: '', label: '全部班次' }, { value: 'night', label: '夜班' },
  { value: 'day', label: '白班' },
];

/** 本地日期 → `YYYY-MM-DD`。**不能用 `toISOString()`**：那是 UTC，东八区会平移到前一天。 */
function dayStr(d: Date): string {
  const p = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function fmtShort(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  const p = (n: number) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

/** 期号 `2026-10-27-n` / `-d` → 班次类型、日期、窗口（从 period_label 的括号里取）。 */
type ShiftLike = { period_key: string; period_label: string; triggered_at?: string };

function shiftMeta(run: ShiftLike) {
  const suffix = run.period_key.slice(-1);
  const kind = suffix === 'n' ? 'night' : suffix === 'd' ? 'day' : '';
  const m = run.period_label.match(/（(.+?)\s*~\s*(.+?)）/);
  return {
    kind,
    label: kind === 'night' ? '夜班' : kind === 'day' ? '白班' : '',
    day: run.period_key.slice(0, 10)
      || (run.triggered_at ? fmtShort(run.triggered_at).slice(0, 5) : ''),
    window: m ? `${m[1]} → ${m[2]}` : '',
  };
}

/** 事件统计表 xlsx：端点要 Bearer 头，先 fetch 成 Blob 再触发下载。 */
async function saveIncidentFiles(items: IncidentParkRun[]): Promise<void> {
  for (const item of items) {
    // 现在一期一份合并表（park === 'all'），历史期才是「一园区一份」才带园区名
    const suffix = item.park === 'all' ? '' : `_${item.park_label}`;
    for (const name of item.files) {
      const blob = await fetchIncidentArtifactBlob(item.run_id, name);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `数据中心事件统计表${suffix}${name.slice(name.lastIndexOf('.'))}`;
      a.click();
      URL.revokeObjectURL(url);
      // 浏览器对连续下载有节流：多园区「下载全部」时留出间隔，否则后面的会被吞掉
      await new Promise((resolve) => setTimeout(resolve, 300));
    }
  }
}

/** 班次图标与色调（顶卡与期卡共用，保证同一班次两处长得一样）。 */
function shiftVisual(kind: string) {
  if (kind === 'night') {
    return { Icon: Moon, chip: 'bg-primary/10 text-primary' };
  }
  if (kind === 'day') {
    return { Icon: Sun, chip: 'bg-warning/15 text-warning' };
  }
  return { Icon: BarChart3, chip: 'bg-chart-3/15 text-chart-3' };
}

/** 期次状态：失败优先，其次看有没有可打开的成功产物。 */
function periodStatus(p: IncidentPeriod) {
  const openable = p.parks.some((x) => x.status === 'success');
  if (p.failed > 0) return { openable, text: `${p.failed} 个任务失败`, variant: 'destructive' as const };
  if (openable) return { openable, text: '可查看', variant: 'outline' as const };
  return { openable, text: '无产物', variant: 'outline' as const };
}

/**
 * 顶部大卡：数据中心事件统计表（飞书园区群通报）最近一期。
 * 没有产出时也保留这张卡，用说明文案代替数字（否则页面顶部会空一块）。
 */
function IncidentHero({
  period, onOpen,
}: {
  period: IncidentPeriod | null;
  onOpen: (period: IncidentPeriod) => void;
}) {
  if (!period) {
    return (
      <div className="rounded-2xl border border-dashed border-border bg-card/60 p-4 sm:p-5">
        <div className="flex items-center gap-2">
          <span className="flex size-8 items-center justify-center rounded-lg bg-chart-3/15 text-chart-3">
            <BarChart3 className="size-4" />
          </span>
          <span className="text-base font-semibold">数据中心事件统计表</span>
          <Badge variant="outline">尚无产出</Badge>
        </div>
        <p className="mt-2 text-xs leading-relaxed text-muted-foreground">
          每班结束（09:00 夜班 / 18:00 白班）自动汇总上一班次的事件，也可以在日程里手动触发一次生成。
        </p>
      </div>
    );
  }

  const meta = shiftMeta(period);
  const { Icon, chip } = shiftVisual(meta.kind);
  const title = `数据中心事件统计表${meta.label ? ` · ${meta.label}` : ''}`;
  const windowText = meta.window || period.window;
  const { openable: canOpen } = periodStatus(period);
  const firedAt = period.parks.find((p) => p.triggered_at)?.triggered_at;
  const firedTime = firedAt ? fmtShort(firedAt).slice(-5) : '';

  const open = () => onOpen(period);

  return (
    <div
      role={canOpen ? 'button' : undefined}
      tabIndex={canOpen ? 0 : undefined}
      onClick={canOpen ? open : undefined}
      onKeyDown={canOpen ? (e) => {
        if (e.target !== e.currentTarget) return;
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); }
      } : undefined}
      className={cn(
        'rounded-2xl border border-border bg-card p-4 shadow-sm sm:p-5',
        canOpen && 'group cursor-pointer transition-all hover:border-primary/40 hover:shadow-md',
      )}
    >
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className={cn('flex size-8 items-center justify-center rounded-lg', chip)}>
              <Icon className="size-4" />
            </span>
            <span className="text-base font-semibold">{title}</span>
            <span className="text-sm tabular-nums text-muted-foreground">{meta.day}</span>
          </div>
          {windowText && (
            <p className="mt-2 text-xs tabular-nums text-muted-foreground">{windowText}</p>
          )}
          <div className="mt-3 flex items-baseline gap-2">
            <span className="text-4xl font-semibold tracking-tight tabular-nums">
              {period.total_count}
            </span>
            <span className="text-sm text-muted-foreground">条已通报事件</span>
          </div>
        </div>

        <div className="flex flex-col items-start gap-2 sm:items-end">
          {period.failed > 0 ? (
            <Badge variant="destructive"><XCircle className="size-3" />{period.failed} 个任务失败</Badge>
          ) : canOpen ? (
            <Badge variant="outline">可查看</Badge>
          ) : (
            <Badge variant="outline">无产物</Badge>
          )}
          {firedTime && (
            <span className="text-xs tabular-nums text-muted-foreground">生成于 {firedTime}</span>
          )}
          {canOpen && (
            <span className="flex items-center gap-0.5 text-xs font-medium text-muted-foreground transition-colors group-hover:text-primary">
              查看明细 <ArrowUpRight className="size-3.5" />
            </span>
          )}
        </div>
      </div>
    </div>
  );
}

/** 近期期次：一期一张卡，点开看当期的合并明细（与顶部大卡同一个看板）。 */
function PeriodCards({
  periods, onOpen,
}: {
  periods: IncidentPeriod[];
  onOpen: (period: IncidentPeriod) => void;
}) {
  return (
    <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
      {periods.map((p) => {
        const meta = shiftMeta(p);
        const { Icon, chip } = shiftVisual(meta.kind);
        const { openable, text, variant } = periodStatus(p);
        const windowText = meta.window || p.window;

        return (
          <div
            key={p.period_key}
            role={openable ? 'button' : undefined}
            tabIndex={openable ? 0 : undefined}
            onClick={openable ? () => onOpen(p) : undefined}
            onKeyDown={openable ? (e) => {
              if (e.target !== e.currentTarget) return;
              if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onOpen(p); }
            } : undefined}
            className={cn(
              'group rounded-xl border border-border bg-card p-4 transition-all',
              openable ? 'cursor-pointer hover:border-primary/40 hover:shadow-md' : 'opacity-60',
            )}
          >
            <div className="flex items-start justify-between gap-2">
              <div className="flex min-w-0 items-center gap-2">
                <span className={cn('flex size-8 shrink-0 items-center justify-center rounded-lg', chip)}>
                  <Icon className="size-4" />
                </span>
                <span className="truncate text-sm font-medium">{meta.label || '期次'}</span>
              </div>
              <Badge variant={variant}>{text}</Badge>
            </div>

            <p className="mt-3 text-lg font-semibold tabular-nums">{meta.day || '—'}</p>
            <p className="mt-0.5 truncate text-xs tabular-nums text-muted-foreground">
              {windowText || '—'}
            </p>

            <div className="mt-3 flex items-end justify-between gap-2">
              <div className="flex items-baseline gap-1">
                <span className="text-2xl font-semibold tabular-nums">{p.total_count}</span>
                <span className="text-xs text-muted-foreground">条</span>
              </div>
              {openable && (
                <span className="flex shrink-0 items-center gap-0.5 text-xs text-muted-foreground transition-colors group-hover:text-primary">
                  查看明细 <ChevronRight className="size-3.5" />
                </span>
              )}
            </div>
          </div>
        );
      })}
    </div>
  );
}

/** 加载骨架：顶卡 + 期次卡，替代整页转圈。 */
function PageSkeleton() {
  return (
    <div className="space-y-4">
      <div className="rounded-2xl border border-border bg-card p-4 shadow-sm sm:p-5">
        <div className="flex items-center gap-2">
          <span className="size-8 animate-pulse rounded-lg bg-muted" />
          <span className="h-5 w-48 animate-pulse rounded bg-muted" />
        </div>
        <div className="mt-4 h-3 w-56 animate-pulse rounded bg-muted" />
        <div className="mt-3 h-9 w-24 animate-pulse rounded bg-muted" />
      </div>
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
        {[0, 1, 2].map((i) => (
          <div key={i} className="rounded-xl border border-border bg-card p-4">
            <div className="flex items-center gap-2">
              <span className="size-8 animate-pulse rounded-lg bg-muted" />
              <span className="h-4 w-12 animate-pulse rounded bg-muted" />
            </div>
            <div className="mt-3 h-6 w-28 animate-pulse rounded bg-muted" />
            <div className="mt-1 h-3 w-40 animate-pulse rounded bg-muted" />
            <div className="mt-3 h-7 w-20 animate-pulse rounded bg-muted" />
          </div>
        ))}
      </div>
    </div>
  );
}

/** `过程有无违规` 列：无 → 绿；缺xx / 超时 → 警告色；空值（发生时间未知）不着色。 */
function violationTone(_column: string, value: string): string | undefined {
  if (!value) return undefined;
  if (value === '无') return 'bg-success/15 text-success';
  if (value.includes('缺') || value.includes('超时')) return 'bg-warning/15 text-warning';
  return undefined;
}

/**
 * 事件统计表整期看板：当期所有园区的行合并成一张表（**不按园区切换** —— 这张表就是
 * 这一班/这一周全园区的事件清单），列与生成的 xlsx 完全一致。
 */
function IncidentBoard({ period, onClose }: { period: IncidentPeriod; onClose: () => void }) {
  const [data, setData] = useState<IncidentPeriodSheets | null>(null);
  const [active, setActive] = useState('');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    setError('');
    getIncidentPeriodSheets(period.period_key)
      .then((d) => {
        if (!alive) return;
        setData(d);
        setActive((cur) => cur || d.sheets[0]?.name || '');
      })
      .catch((e) => { if (alive) setError((e as Error).message); })
      .finally(() => { if (alive) setLoading(false); });
    return () => { alive = false; };
  }, [period.period_key]);

  const downloadable = period.parks.filter((p) => p.status === 'success' && p.files.length > 0);
  const meta = shiftMeta(period);
  const windowText = meta.window || period.window;

  const downloadAll = async () => {
    if (!downloadable.length || busy) return;
    setBusy(true);
    try {
      await saveIncidentFiles(downloadable);
    } finally {
      setBusy(false);
    }
  };

  const crumbs: Crumb[] = [
    { label: '事件统计', onClick: onClose },
    { label: '数据中心事件统计表' },
    { label: period.period_label || period.period_key },
  ];

  // 一期通常只有一张明细表（sheet 名带 ISO 周号，如 `48周`），改成更贴切的「事件明细」；
  // 若真有多张明细则保留原始名，避免出现多个同名胶囊。
  const detailCount = data?.sheets.filter((s) => s.name !== '事件汇总').length ?? 0;
  const sheetLabel = (name: string) => {
    if (name === '事件汇总') return '事件汇总';
    return detailCount > 1 ? name : '事件明细';
  };

  return (
    <FullScreenOverlay>
      <BoardHeader
        onBack={onClose}
        crumbs={crumbs}
        meta={windowText ? <span>{windowText}</span> : undefined}
        actions={(
          <>
            {period.failed > 0 && (
              <Badge variant="destructive" className="hidden sm:inline-flex">
                {period.failed} 个任务失败
              </Badge>
            )}
            <Button size="sm" variant="outline" className="shrink-0" title="下载 Excel"
              disabled={!downloadable.length || busy || data?.available === false}
              onClick={() => void downloadAll()}>
              {busy ? <Loader2 className="size-4 animate-spin" /> : <Download className="size-4" />}
              <span className="hidden sm:inline">下载 Excel</span>
            </Button>
          </>
        )}
      />

      {loading ? (
        <div className="flex flex-1 items-center justify-center">
          <Loader2 className="size-6 animate-spin text-muted-foreground" />
        </div>
      ) : error ? (
        <div className="flex flex-1 flex-col items-center justify-center gap-2">
          <XCircle className="size-8 text-destructive/70" />
          <p className="text-sm text-destructive">{error}</p>
        </div>
      ) : !data ? null : data.sheets.length === 0 ? (
        <div className="flex flex-1 flex-col items-center justify-center gap-2 px-6 text-center">
          <FileSpreadsheet className="size-8 text-muted-foreground/50" />
          <p className="max-w-md text-sm text-muted-foreground">
            {data.reason || '该期暂无可预览的明细'}
          </p>
        </div>
      ) : (
        <div className="min-h-0 flex-1">
          {active && (
            <RecordsTable
              key={`${period.period_key}:${active}`}
              url={incidentPeriodSheetUrl(period.period_key, active)}
              name={active}
              adaptive
              cellClass={violationTone}
              headerLeft={(
                <div role="group" aria-label="切换工作表" className="flex flex-wrap items-center gap-1">
                  {data.sheets.map((s) => (
                    <button
                      key={s.key}
                      type="button"
                      aria-pressed={s.name === active}
                      onClick={() => setActive(s.name)}
                      className={cn(
                        'flex shrink-0 items-center gap-1.5 rounded-full border px-3 py-1.5 text-sm transition-colors',
                        s.name === active
                          ? 'border-primary/40 bg-primary/5 text-foreground'
                          : 'border-border text-muted-foreground hover:bg-muted hover:text-foreground',
                      )}
                    >
                      {sheetLabel(s.name)}
                      <span className="tabular-nums opacity-70">{s.rows}</span>
                    </button>
                  ))}
                </div>
              )}
            />
          )}
        </div>
      )}
    </FullScreenOverlay>
  );
}

export default function IncidentStatsPage() {
  const navigate = useNavigate();
  const [periods, setPeriods] = useState<IncidentPeriod[]>([]);
  const [openPeriod, setOpenPeriod] = useState<IncidentPeriod | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [range, setRange] = useState<DateRange>();
  const [cadence, setCadence] = useState('');

  const filtered = Boolean(range?.from || cadence);

  const load = async () => {
    setLoading(true);
    setError('');
    try {
      setPeriods(await listIncidentPeriods({
        periods: filtered ? undefined : 12,
        start: range?.from ? dayStr(range.from) : undefined,
        end: range?.to ? dayStr(range.to) : undefined,
        cadence: cadence || undefined,
      }));
    } catch {
      setPeriods([]);
      setError('加载失败，请刷新重试');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { void load(); }, [range, cadence]);

  const latest = periods[0] ?? null;

  return (
    <PlatformShell
      title="事件统计"
      description="以飞书园区群通报（速报 + 首报）为入口，关联告警与处置工单，按班次汇总全部园区的事件清单"
      actions={(
        <Button size="sm" variant="ghost" disabled={loading} onClick={() => void load()}>
          <RefreshCw className="size-4" /> 刷新
        </Button>
      )}
    >
      {!openPeriod && (
        <BoardHeader
          onBack={() => navigate('/ops')}
          crumbs={[
            { label: '日常运维', onClick: () => navigate('/ops') },
            { label: '事件统计' },
          ]}
        />
      )}
      <div className="space-y-4">
        <div className="flex flex-wrap items-center gap-2 rounded-xl border border-border bg-card p-2 shadow-sm">
          <DateRangeFilter value={range} onChange={setRange} />
          <FilterSelect
            icon={Clock} ariaLabel="按班次筛选"
            value={cadence} options={CADENCE_OPTS}
            onChange={(v) => setCadence(String(v))}
          />
          <span className="ml-auto px-1 text-xs tabular-nums text-muted-foreground">
            共 {periods.length} 期
          </span>
        </div>

        {error ? (
          <p className="text-sm text-destructive">{error}</p>
        ) : loading && !periods.length ? (
          <PageSkeleton />
        ) : filtered && !periods.length ? (
          <div className="flex flex-col items-center justify-center gap-2 rounded-2xl border border-dashed border-border bg-card/60 px-6 py-12 text-center">
            <FileSpreadsheet className="size-8 text-muted-foreground/50" />
            <p className="text-sm text-muted-foreground">该筛选条件下没有产出</p>
          </div>
        ) : (
          <>
            <IncidentHero period={latest} onOpen={setOpenPeriod} />
            {periods.length > 1 && (
              <div className="space-y-2">
                <p className="px-1 text-xs font-medium text-muted-foreground">近期期次</p>
                <PeriodCards periods={periods} onOpen={setOpenPeriod} />
              </div>
            )}
          </>
        )}
      </div>

      {openPeriod && (
        <IncidentBoard period={openPeriod} onClose={() => setOpenPeriod(null)} />
      )}
    </PlatformShell>
  );
}

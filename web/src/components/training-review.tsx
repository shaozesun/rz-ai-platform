import { useRef, useState } from 'react';
import { ListFilter, Search, X } from 'lucide-react';
import { fetchPresetArtifactBlob } from '@/api/scheduledTasks';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';

type Group = {
  title: string;
  unit: string;
  note: string;
  columns: string[];
  rows: (string | number)[][];
};

const PAGE_SIZE = 25;

export function TrainingReview({ runId }: { runId: string }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [groups, setGroups] = useState<Group[]>([]);
  const [index, setIndex] = useState(0);
  const [error, setError] = useState(false);
  const [loading, setLoading] = useState(false);
  const [query, setQuery] = useState('');
  const [page, setPage] = useState(0);

  async function open() {
    if (!dialog.current?.open) dialog.current?.showModal();
    if (loading || groups.length) return;
    setLoading(true);
    setError(false);
    try {
      const file = await fetchPresetArtifactBlob(runId, 'training-review.json');
      const data: Group[] = Object.values(JSON.parse(await file.text()));
      if (!data.length || data.some(g => !Array.isArray(g.rows) || !Array.isArray(g.columns))) {
        throw new Error('明细文件格式不正确');
      }
      setGroups(data);
    } catch {
      setError(true);
    } finally {
      setLoading(false);
    }
  }

  const group = groups[index];
  const term = query.trim().toLowerCase();
  const rows = group?.rows.filter(row => !term || row.some(cell => String(cell).toLowerCase().includes(term))) ?? [];
  const pages = Math.ceil(rows.length / PAGE_SIZE);
  const start = page * PAGE_SIZE;

  return (
    <>
      <Button size="sm" variant="outline" aria-haspopup="dialog" onClick={() => void open()}>
        <ListFilter /> 查看明细
      </Button>
      <dialog ref={dialog} aria-labelledby="training-review-title"
        className="m-auto h-[85dvh] w-[min(96vw,1260px)] overflow-hidden rounded-xl border border-border bg-background p-0 text-foreground shadow-xl backdrop:bg-black/50">
        <div className="flex h-full flex-col">
          <header className="flex items-center justify-between border-b px-5 py-3">
            <h2 id="training-review-title" className="font-semibold">培训统计 · 核查明细</h2>
            <Button size="sm" variant="ghost" onClick={() => dialog.current?.close()}>
              <X /> 关闭并返回
            </Button>
          </header>
          {loading && <p role="status" className="m-auto">正在读取明细…</p>}
          {error && <div role="alert" className="m-auto space-x-3">
            <span>明细加载失败，请重试或查看 PDF 附件。</span>
            <Button size="sm" variant="outline" onClick={() => void open()}>重试</Button>
          </div>}
          {group && <div className="flex min-h-0 flex-1 flex-col md:flex-row">
            <nav aria-label="核查项目" className="flex shrink-0 gap-1 overflow-x-auto border-b bg-muted/30 p-2 md:w-56 md:flex-col md:border-r md:border-b-0">
              {groups.map((g, i) => (
                <button key={g.title} aria-pressed={index === i}
                  onClick={() => { setIndex(i); setQuery(''); setPage(0); }}
                  className={cn('shrink-0 cursor-pointer rounded-lg px-3 py-2.5 text-left text-sm hover:bg-muted',
                    index === i && 'bg-accent font-semibold text-accent-foreground ring-1 ring-inset ring-border')}>
                  {g.title}
                  <span className="mt-1 block text-xs tabular-nums text-muted-foreground">{g.rows.length} {g.unit}</span>
                </button>
              ))}
            </nav>
            <section className="flex min-h-0 min-w-0 flex-1 flex-col p-3 md:p-5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="text-lg font-semibold">{group.title}</h3>
                <label className="flex items-center gap-2 rounded-md border px-2 py-1.5 text-sm focus-within:ring-1">
                  <Search className="size-4 text-muted-foreground" />
                  <input type="search" aria-label="搜索当前明细" placeholder="搜索当前明细" value={query}
                    className="w-44 bg-transparent outline-none"
                    onChange={e => { setQuery(e.target.value); setPage(0); }} />
                </label>
              </div>
              <p className="my-3 text-sm text-muted-foreground">{group.note}</p>
              <div key={JSON.stringify([index, page, query])} className="min-h-0 flex-1 overflow-auto rounded-lg border">
                <table aria-label={group.title} className="w-full text-left text-sm tabular-nums">
                  <thead className="sticky top-0 bg-muted">
                    <tr>{['序号', ...group.columns].map(col =>
                      <th key={col} className="px-3 py-2.5 font-medium whitespace-nowrap">{col}</th>)}</tr>
                  </thead>
                  <tbody>
                    {rows.slice(start, start + PAGE_SIZE).map((row, i) => (
                      <tr key={start+i} className="border-t even:bg-muted/30">
                        <td className="px-3 py-2.5 text-muted-foreground">{start+i+1}</td>
                        {row.map((cell, j) => <td key={j} className={cn('px-3 py-2.5',
                          group.columns[j].includes('培训名称') ? 'min-w-44 break-words' : 'whitespace-nowrap',
                          group.columns[j] === '培训 ID' && 'font-mono text-xs')}>{cell}</td>)}
                      </tr>
                    ))}
                  </tbody>
                </table>
                {!rows.length && <p className="p-8 text-center text-muted-foreground">{term ? '没有匹配的记录' : '本期没有此类记录'}</p>}
              </div>
              <footer className="mt-3 flex items-center justify-between text-sm">
                <span aria-live="polite">{term ? '匹配' : '共'} {rows.length} {group.unit}</span>
                {pages > 1 && <div className="flex items-center gap-2">
                  <Button variant="outline" size="sm" disabled={!page} onClick={() => setPage(page-1)}>上一页</Button>
                  <span>{page+1} / {pages}</span>
                  <Button variant="outline" size="sm" disabled={page+1 >= pages} onClick={() => setPage(page+1)}>下一页</Button>
                </div>}
              </footer>
            </section>
          </div>}
        </div>
      </dialog>
    </>
  );
}

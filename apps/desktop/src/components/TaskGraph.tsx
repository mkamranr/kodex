import { useLayoutEffect, useMemo, useRef, useState } from "react";
import type { TaskLane } from "../state/timeline";
import { ROLE_NAME, TASK_STATUS_LABEL, duration, taskTone } from "./util";

interface Props {
  lanes: TaskLane[]; // one delegation
  selected: string | null;
  waiting: Set<string>; // task ids with a question for the user
  onSelect: (taskId: string) => void;
}

/** One delegation drawn as layers: each task sits one row below the tasks it waits for. */
export function TaskGraph({ lanes, selected, waiting, onSelect }: Props) {
  const wrap = useRef<HTMLDivElement>(null);
  const nodes = useRef(new Map<string, HTMLButtonElement>());
  const [edges, setEdges] = useState<{ d: string; hot: boolean; key: string }[]>([]);

  const layers = useMemo(() => {
    const byKey = new Map(lanes.map((l) => [l.task.key, l]));
    const depth = new Map<string, number>();
    const visit = (k: string, seen: Set<string>): number => {
      if (depth.has(k)) return depth.get(k)!;
      if (seen.has(k)) return 0;
      seen.add(k);
      const deps = (byKey.get(k)?.task.spec.depends_on ?? []).filter((d) => byKey.has(d));
      const v = deps.length ? 1 + Math.max(...deps.map((d) => visit(d, seen))) : 0;
      depth.set(k, v);
      return v;
    };
    lanes.forEach((l) => visit(l.task.key, new Set()));
    const rows: TaskLane[][] = [];
    lanes.forEach((l) => { const d = depth.get(l.task.key) ?? 0; (rows[d] ??= []).push(l); });
    return rows.filter(Boolean);
  }, [lanes]);

  useLayoutEffect(() => {
    const el = wrap.current;
    if (!el) return;
    const byKey = new Map(lanes.map((l) => [l.task.key, l.task.id]));
    const compute = () => {
      const box = el.getBoundingClientRect();
      const out: { d: string; hot: boolean; key: string }[] = [];
      for (const l of lanes) {
        for (const dep of l.task.spec.depends_on ?? []) {
          const fromId = byKey.get(dep);
          const a = fromId && nodes.current.get(fromId);
          const b = nodes.current.get(l.task.id);
          if (!a || !b) continue;
          const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
          const x1 = ra.left + ra.width / 2 - box.left, y1 = ra.bottom - box.top;
          const x2 = rb.left + rb.width / 2 - box.left, y2 = rb.top - box.top;
          const my = (y1 + y2) / 2;
          out.push({ key: `${fromId}-${l.task.id}`, d: `M${x1},${y1} C${x1},${my} ${x2},${my} ${x2},${y2}`,
                     hot: selected === l.task.id || selected === fromId });
        }
      }
      setEdges(out);
    };
    compute();
    const ro = new ResizeObserver(compute);
    ro.observe(el);
    return () => ro.disconnect();
  }, [lanes, selected, layers]);

  return (
    <div className="graph" ref={wrap}>
      <svg className="graph-edges" aria-hidden="true">
        {edges.map((e) => <path key={e.key} d={e.d} className={e.hot ? "hot" : ""} />)}
      </svg>
      {layers.map((row, i) => (
        <div className="graph-row" key={i}>
          {row.map(({ task: t }) => {
            const wait = waiting.has(t.id);
            const files = t.result?.changed?.length ?? 0;
            const time = duration(t.started_at, t.finished_at);
            return (
              <button key={t.id} ref={(n) => { if (n) nodes.current.set(t.id, n); else nodes.current.delete(t.id); }}
                className={`node tone-${taskTone(t.status, wait)}`} aria-pressed={selected === t.id}
                onClick={() => onSelect(t.id)} title={t.spec.objective}>
                <span className="node-role">{ROLE_NAME[t.role] ?? t.role}</span>
                <span className="node-title">{t.title}</span>
                <span className="node-state">
                  {wait ? "Waiting for you" : TASK_STATUS_LABEL[t.status] ?? t.status}
                  {files ? `, ${files} file${files > 1 ? "s" : ""}` : ""}
                  {time && t.finished_at ? `, ${time}` : ""}
                </span>
              </button>
            );
          })}
        </div>
      ))}
    </div>
  );
}

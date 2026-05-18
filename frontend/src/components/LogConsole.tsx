import { AnsiUp } from "ansi_up";
import { useEffect, useMemo, useRef, useState } from "react";

const ansi = new AnsiUp();
ansi.use_classes = false;

type LogLine = { id: number; html: string; level: string };

/**
 * 订阅 Import Server 的 SSE（PG 增量日志），并用 ansi_up 渲染 message。
 */
export default function LogConsole({ taskId, afterId }: { taskId: string; afterId: number }) {
  const [lines, setLines] = useState<LogLine[]>([]);
  const endRef = useRef<HTMLDivElement>(null);
  const afterIdStable = useMemo(() => Math.max(0, afterId), [afterId]);

  useEffect(() => {
    setLines([]);
    const url = `/import/tasks/${encodeURIComponent(taskId)}/logs/stream?after_id=${afterIdStable}`;
    const es = new EventSource(url);
    es.onmessage = (ev) => {
      try {
        const data = JSON.parse(ev.data) as Record<string, unknown>;
        if (data.event === "terminal") {
          es.close();
          return;
        }
        const id = Number(data.id);
        if (!Number.isFinite(id)) return;
        const msg = String(data.message ?? "");
        const html = ansi.ansi_to_html(msg);
        const level = String(data.level ?? "INFO");
        setLines((prev) => {
          if (prev.some((p) => p.id === id)) return prev;
          return [...prev, { id, html, level }];
        });
      } catch {
        /* ignore malformed chunks */
      }
    };
    es.onerror = () => {
      es.close();
    };
    return () => es.close();
  }, [taskId, afterIdStable]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [lines]);

  return (
    <div>
      <div
        style={{
          background: "#1e1e1e",
          color: "#d4d4d4",
          padding: 12,
          height: 320,
          overflowY: "auto",
          fontFamily: "ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace",
          fontSize: 12,
          borderRadius: 8,
          border: "1px solid #333",
        }}
      >
        {lines.map((l) => (
          <div
            key={l.id}
            style={{ marginBottom: 4, whiteSpace: "pre-wrap", wordBreak: "break-word" }}
            dangerouslySetInnerHTML={{ __html: l.html }}
          />
        ))}
        <div ref={endRef} />
      </div>
    </div>
  );
}

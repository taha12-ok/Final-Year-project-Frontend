"use client";
/**
 * Admin → "AI models": runs the assistant comparison on the backend
 * (assistant_benchmark.py: 40 hand-labelled patient messages) and shows a table.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { Play, RefreshCw } from "lucide-react";

type Summary = {
  n: number; urgency_accuracy: number; emergency_recall: number;
  screening_accuracy?: number; invalid_or_error: number; avg_latency_s: number | null;
};
type Result = { target: string; summary: Summary; rows: any[] };
type State = {
  status: "idle" | "running" | "done" | "error"; progress: number; total: number;
  results: Result[]; error: string | null; targets: string[]; cases: number; skipped?: string[];
};

const pct = (x?: number) => (x == null ? "—" : `${(x * 100).toFixed(1)}%`);

export default function AiCompare({ fetcher }: { fetcher: (path: string, opts?: RequestInit) => Promise<Response> }) {
  const [st, setSt] = useState<State | null>(null);
  const [err, setErr] = useState("");
  const timer = useRef<ReturnType<typeof setInterval> | null>(null);

  const load = useCallback(async () => {
    try {
      const r = await fetcher("/admin/llm-benchmark");
      const d = await r.json();
      if (!r.ok) throw new Error(d?.detail || `Error ${r.status}`);
      setSt(d); setErr("");
      return d as State;
    } catch (e: any) { setErr(e.message || "Could not load"); return null; }
  }, [fetcher]);

  useEffect(() => { load(); return () => { if (timer.current) clearInterval(timer.current); }; }, [load]);

  const poll = () => {
    if (timer.current) clearInterval(timer.current);
    timer.current = setInterval(async () => {
      const d = await load();
      if (d && d.status !== "running" && timer.current) { clearInterval(timer.current); timer.current = null; }
    }, 4000);
  };

  const start = async () => {
    setErr("");
    const r = await fetcher("/admin/llm-benchmark", { method: "POST" });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { setErr(d?.detail || `Error ${r.status}`); return; }
    await load(); poll();
  };

  useEffect(() => { if (st?.status === "running" && !timer.current) poll(); }); // resume polling after reload

  const running = st?.status === "running";
  return (
    <div className="panel" style={{ padding: 18, borderRadius: 18 }}>
      <p style={{ fontSize: 13, color: "var(--body)", lineHeight: 1.65, marginBottom: 12 }}>
        Every configured AI model gets the same <b>{st?.cases ?? 40} hand-labelled patient messages</b> (English + Roman Urdu)
        and must say how urgent each one is (emergency / see a doctor / self-care) and which scan fits.
        <b> Emergency recall</b> is the safety number: how many real emergencies the model caught.
        The website badge uses the more urgent of the keyword rules and the AI.
      </p>
      <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap", marginBottom: 14 }}>
        <button onClick={start} disabled={running} className="btn btn-primary"
          style={{ padding: "10px 16px", fontSize: 13.5, display: "inline-flex", alignItems: "center", gap: 7 }}>
          {running ? <RefreshCw size={14} className="spin" /> : <Play size={14} />}
          {running ? `Running… ${st?.progress ?? 0}/${st?.total ?? 0}` : "Run comparison"}
        </button>
        <span style={{ fontSize: 12, color: "var(--muted)" }}>
          Models with a key: {st?.targets?.length ? st.targets.join(", ") : "none yet"} · takes ~2 min per model (free-tier limits)
        </span>
      </div>
      {err && <p style={{ color: "var(--alert)", fontSize: 13, marginBottom: 10 }}>{err}</p>}
      {!!st?.skipped?.length && (
        <p style={{ color: "var(--muted)", fontSize: 12.5, marginBottom: 10 }}>Skipped: {st.skipped.join(", ")}</p>
      )}
      {st?.error && <p style={{ color: "var(--alert)", fontSize: 13, marginBottom: 10 }}>{st.error}</p>}
      {!!st?.results?.length && (
        <div style={{ overflowX: "auto" }}>
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 13 }}>
            <thead>
              <tr style={{ textAlign: "left", color: "var(--muted)", fontSize: 11.5 }}>
                {["Model", "Urgency accuracy", "Emergency recall", "Scan suggestion", "Errors", "Avg time"].map((h) => (
                  <th key={h} style={{ padding: "8px 10px", borderBottom: "1px solid var(--border)" }}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {st.results.map((r) => (
                <tr key={r.target}>
                  <td style={{ padding: "8px 10px", borderBottom: "1px solid var(--border)", fontWeight: 700 }}>{r.target}</td>
                  <td style={{ padding: "8px 10px", borderBottom: "1px solid var(--border)" }}>{pct(r.summary.urgency_accuracy)}</td>
                  <td style={{ padding: "8px 10px", borderBottom: "1px solid var(--border)" }}>{pct(r.summary.emergency_recall)}</td>
                  <td style={{ padding: "8px 10px", borderBottom: "1px solid var(--border)" }}>{pct(r.summary.screening_accuracy)}</td>
                  <td style={{ padding: "8px 10px", borderBottom: "1px solid var(--border)" }}>{r.summary.invalid_or_error}</td>
                  <td style={{ padding: "8px 10px", borderBottom: "1px solid var(--border)" }}>{r.summary.avg_latency_s != null ? `${r.summary.avg_latency_s}s` : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

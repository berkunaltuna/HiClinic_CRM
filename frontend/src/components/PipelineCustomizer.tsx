"use client";

import { useEffect, useRef, useState } from "react";
import { apiFetch } from "@/lib/api";
import { publishPipelineStages, type PipelineStage, type PipelineStagesOut } from "@/lib/pipelineStages";

type Row = PipelineStage & { isNew?: boolean; tmpId: string };

const SWATCHES = ["#3b82f6", "#0ea5e9", "#14b8a6", "#6366f1", "#8b5cf6", "#ec4899", "#f59e0b", "#10b981", "#ef4444", "#94a3b8"];

let tmpSeq = 0;
const nextTmp = () => `tmp_${++tmpSeq}`;

export function PipelineCustomizer({
  initial,
  counts,
  onClose,
  onSaved,
}: {
  initial: PipelineStagesOut;
  /** Lead count per stage key, so removing a stage can say how many leads move. */
  counts: Record<string, number>;
  onClose: () => void;
  onSaved: (v: PipelineStagesOut) => void;
}) {
  const [rows, setRows] = useState<Row[]>(() => initial.stages.map((s) => ({ ...s, tmpId: s.key })));
  const [removed, setRemoved] = useState<PipelineStage[]>([]);
  const [reassign, setReassign] = useState<Record<string, string>>({});
  const [newLabel, setNewLabel] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [focusId, setFocusId] = useState<string | null>(null);
  const [dirty, setDirty] = useState(false);
  const listRef = useRef<HTMLDivElement>(null);

  // After adding a tab, bring its name box into view and select it so it can be typed over.
  useEffect(() => {
    if (!focusId) return;
    const input = listRef.current?.querySelector<HTMLInputElement>(`input[data-tmp="${focusId}"]`);
    if (input) {
      input.scrollIntoView({ block: "center", behavior: "smooth" });
      input.focus();
      input.select();
    }
    setFocusId(null);
  }, [focusId]);
  const isProtected = (key: string) => initial.protected.includes(key);

  function update(tmpId: string, patch: Partial<Row>) {
    setDirty(true);
    setRows((prev) => prev.map((r) => (r.tmpId === tmpId ? { ...r, ...patch } : r)));
  }

  function move(index: number, dir: -1 | 1) {
    setDirty(true);
    setRows((prev) => {
      const j = index + dir;
      if (j < 0 || j >= prev.length) return prev;
      const next = [...prev];
      [next[index], next[j]] = [next[j], next[index]];
      return next;
    });
  }

  function remove(row: Row) {
    setDirty(true);
    setRows((prev) => prev.filter((r) => r.tmpId !== row.tmpId));
    if (!row.isNew) {
      setRemoved((prev) => [...prev, row]);
      setReassign((prev) => ({ ...prev, [row.key]: "new" }));
    }
  }

  function restore(stage: PipelineStage) {
    setRemoved((prev) => prev.filter((s) => s.key !== stage.key));
    setReassign((prev) => {
      const next = { ...prev };
      delete next[stage.key];
      return next;
    });
    setRows((prev) => [...prev, { ...stage, tmpId: stage.key }]);
  }

  function add() {
    const label = newLabel.trim() || "New tab";
    const row: Row = { key: "", label, color: "#14b8a6", isNew: true, tmpId: nextTmp() };
    setRows((prev) => {
      // Keep "Lost" as the last column: new tabs go just before it.
      const lostAt = prev.findIndex((r) => r.key === "lost");
      if (lostAt === prev.length - 1) return [...prev.slice(0, lostAt), row, prev[lostAt]];
      return [...prev, row];
    });
    setNewLabel("");
    setDirty(true);
    setFocusId(row.tmpId);
  }

  async function save() {
    if (rows.some((r) => !r.label.trim())) {
      setError("Every tab needs a name.");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const out = await apiFetch<PipelineStagesOut>("/pipeline/stages", {
        method: "PUT",
        body: JSON.stringify({
          stages: rows.map((r) => ({ key: r.isNew ? null : r.key, label: r.label.trim(), color: r.color })),
          reassign,
        }),
      });
      publishPipelineStages(out);
      onSaved(out);
    } catch (err: any) {
      setError(err?.message || "Couldn't save the pipeline tabs");
    } finally {
      setSaving(false);
    }
  }

  const existingTargets = rows.filter((r) => !r.isNew);

  return (
    <div className="modalOverlay" onClick={onClose}>
      <div className="modal" style={{ width: "min(620px, 96vw)" }} onClick={(e) => e.stopPropagation()}>
        <div className="modalHeader" style={{ display: "flex", alignItems: "center", gap: 10 }}>
          <div style={{ fontWeight: 900, flex: 1 }}>Customize pipeline tabs</div>
          <button type="button" className="btn" onClick={onClose} aria-label="Close">✕</button>
        </div>
        <div className="modalBody" ref={listRef} style={{ display: "grid", gap: 12, maxHeight: "min(60vh, 560px)", overflowY: "auto" }}>
          <div className="muted" style={{ fontSize: 12 }}>
            Rename, recolour, reorder, add or remove tabs. Changes apply to everyone. Renaming keeps every lead in place.
          </div>

          <div className="pipeCustList">
            {rows.map((r, i) => (
              <div key={r.tmpId} className="pipeCustRow">
                <div className="pipeCustOrder">
                  <button type="button" disabled={i === 0} onClick={() => move(i, -1)} aria-label={`Move ${r.label} up`}>▲</button>
                  <button type="button" disabled={i === rows.length - 1} onClick={() => move(i, 1)} aria-label={`Move ${r.label} down`}>▼</button>
                </div>
                <details className="pipeCustColor">
                  <summary style={{ background: r.color }} aria-label={`Colour for ${r.label}`} />
                  <div className="pipeCustSwatches">
                    {SWATCHES.map((c) => (
                      <button key={c} type="button" style={{ background: c }} className={c === r.color ? "active" : ""} onClick={(e) => { update(r.tmpId, { color: c }); (e.currentTarget.closest("details") as HTMLDetailsElement).open = false; }} aria-label={c} />
                    ))}
                  </div>
                </details>
                <input
                  data-tmp={r.tmpId}
                  value={r.label}
                  maxLength={40}
                  onChange={(e) => update(r.tmpId, { label: e.target.value })}
                  aria-label="Tab name"
                  style={{ flex: 1, minWidth: 0 }}
                />
                <span className="muted" style={{ fontSize: 11, width: 52, textAlign: "right" }}>
                  {r.isNew ? "new" : `${counts[r.key] || 0} lead${counts[r.key] === 1 ? "" : "s"}`}
                </span>
                {isProtected(r.key) ? (
                  <span className="pipeCustLock" title="Used by the system (new leads, bookings, lost reasons), so it can be renamed but not deleted">🔒</span>
                ) : (
                  <button type="button" className="pipeCustDelete" onClick={() => remove(r)} aria-label={`Delete ${r.label}`} title="Delete tab">🗑</button>
                )}
              </div>
            ))}
          </div>

          {removed.length > 0 && (
            <div className="pipeCustRemoved">
              <div style={{ fontWeight: 800, fontSize: 12, marginBottom: 6 }}>Deleting</div>
              {removed.map((s) => (
                <div key={s.key} style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap", fontSize: 13 }}>
                  <span style={{ textDecoration: "line-through", flex: 1, minWidth: 120 }}>{s.label}</span>
                  <span className="muted">move its leads{counts[s.key] ? ` (${counts[s.key]})` : ""} to</span>
                  <select value={reassign[s.key] || "new"} onChange={(e) => setReassign((p) => ({ ...p, [s.key]: e.target.value }))}>
                    {existingTargets.map((t) => <option key={t.key} value={t.key}>{t.label}</option>)}
                  </select>
                  <button type="button" className="btn" onClick={() => restore(s)}>Undo</button>
                </div>
              ))}
            </div>
          )}

        </div>
        <div className="pipeCustFooter">
          <div style={{ display: "flex", gap: 8 }}>
            <input
              placeholder="New tab name, e.g. VIP Patients"
              value={newLabel}
              maxLength={40}
              onChange={(e) => setNewLabel(e.target.value)}
              onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); add(); } }}
              style={{ flex: 1, minWidth: 0 }}
            />
            <button type="button" className="btn" onClick={add}>+ Add tab</button>
          </div>
          {error && <div style={{ color: "#b91c1c", fontSize: 13 }}>{error}</div>}
          <div style={{ display: "flex", justifyContent: "flex-end", alignItems: "center", gap: 8 }}>
            {dirty && <span className="muted" style={{ fontSize: 12, marginRight: "auto" }}>Unsaved changes. Click Save to apply them.</span>}
            <button type="button" className="btn" onClick={onClose}>Cancel</button>
            <button type="button" className="btn btnPrimary" disabled={saving} onClick={save}>{saving ? "Saving…" : "Save changes"}</button>
          </div>
        </div>
      </div>
    </div>
  );
}

"use client";

import { useEffect, useState } from "react";
import { apiFetch } from "@/lib/api";
import { PIPELINE_STAGES, stageAccent, stageLabel } from "@/lib/constants";

export type PipelineStage = { key: string; label: string; color: string };
export type PipelineStagesOut = { stages: PipelineStage[]; protected: string[] };

/** Used until the server answers (and if it can't be reached). */
export const FALLBACK_STAGES: PipelineStagesOut = {
  stages: PIPELINE_STAGES.map((key) => ({ key, label: stageLabel(key), color: stageAccent(key) })),
  protected: ["new", "appointment_booked", "lost"],
};

let cached: Promise<PipelineStagesOut> | null = null;
const listeners = new Set<(v: PipelineStagesOut) => void>();

export function fetchPipelineStages(force = false): Promise<PipelineStagesOut> {
  if (!cached || force) {
    cached = apiFetch<PipelineStagesOut>("/pipeline/stages");
    cached.catch(() => {
      cached = null;
    });
  }
  return cached;
}

/** Share a freshly saved configuration with every mounted component. */
export function publishPipelineStages(v: PipelineStagesOut) {
  cached = Promise.resolve(v);
  listeners.forEach((fn) => fn(v));
}

export function usePipelineStages(): PipelineStagesOut & { labelFor: (key: string) => string } {
  const [value, setValue] = useState<PipelineStagesOut>(FALLBACK_STAGES);
  useEffect(() => {
    let alive = true;
    fetchPipelineStages().then((v) => alive && setValue(v)).catch(() => {});
    listeners.add(setValue);
    return () => {
      alive = false;
      listeners.delete(setValue);
    };
  }, []);
  const labelFor = (key: string) => value.stages.find((s) => s.key === key)?.label || stageLabel(key);
  return { ...value, labelFor };
}

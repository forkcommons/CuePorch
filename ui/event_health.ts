export interface RelayHealth {
  speakers?: {connected: number; on_air: number};
  program_delay_ms?: number | null;
  encoder?: {
    source: "browser" | "srt" | "rtmp" | "dash" | "program";
    metrics: {fps?: number; bitrate?: number; drop_frames?: number} | null;
    inputs?: {primary: boolean; backup: boolean; selected: "primary" | "backup" | null};
  } | null;
}

export function relaySummary({encoder, speakers, program_delay_ms}: RelayHealth, unavailable: string) {
  const diagnostics: string[] = [];
  if (speakers) diagnostics.push(`${speakers.connected} speakers connected, ${speakers.on_air} on air`);
  if (typeof program_delay_ms === "number") diagnostics.push(`Last viewer-reported program delay: ${(program_delay_ms / 1000).toFixed(1)} s`);
  if (!encoder) return [unavailable, ...diagnostics].filter(Boolean).join(" · ");
  const label = {browser: "Browser relay", srt: "SRT relay", rtmp: "Low-latency RTMP relay",
    dash: "MPEG-DASH relay", program: "Prerecorded relay"}[encoder.source];
  const measurements = [label];
  if (encoder.inputs) {
    const {primary, backup, selected} = encoder.inputs;
    measurements.push(`Primary ${primary ? "receiving" : "waiting"}`, `Backup ${backup ? "receiving" : "waiting"}`);
    if (selected) measurements.push(`On air ${selected === "primary" ? "Primary" : "Backup"}`);
  }
  const values = encoder.metrics;
  if (!values) measurements.push("Waiting for measurements");
  if (values?.fps !== undefined) measurements.push(`${values.fps.toFixed(1)} fps`);
  if (values?.bitrate !== undefined) measurements.push(`${Math.round(values.bitrate)} kbps`);
  if (values?.drop_frames !== undefined) measurements.push(`${values.drop_frames} dropped frames`);
  return [...measurements, ...diagnostics].join(" · ");
}

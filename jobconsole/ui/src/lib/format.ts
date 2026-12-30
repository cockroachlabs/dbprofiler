export const pct = (f: number) => `${Math.round(f * 100)}%`;

export const ms = (seconds: number) =>
  seconds < 1 ? `${Math.round(seconds * 1000)} ms` : `${seconds.toFixed(2)} s`;

export function bytes(n: number): string {
  const units = ["B", "kB", "MB", "GB", "TB", "PB"];
  let i = 0;
  while (n >= 1000 && i < units.length - 1) {
    n /= 1000;
    i += 1;
  }
  return i === 0 ? `${n} B` : `${n.toFixed(1)} ${units[i]}`;
}

export function duration(seconds: number): string {
  const s = Math.round(seconds);
  if (s < 60) return `${s} s`;
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (h === 0) return `${m} min`;
  return m ? `${h} h ${m} min` : `${h} h`;
}

export const clock = (t: number | string) =>
  new Date(t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });

/** An axis label: the clock time, with the date when the axis spans more than a day or
 * the time is not on today's date, so a label never reads as today when it is not. */
export function axisLabel(t: number, spanMs: number, now: number = Date.now()): string {
  const sameDay = new Date(t).toDateString() === new Date(now).toDateString();
  if (spanMs <= 24 * 3600_000 && sameDay) return clock(t);
  const day = new Date(t).toLocaleDateString([], { month: "short", day: "numeric" });
  const time = new Date(t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return `${day} ${time}`;
}

/** A moment ahead: the clock time today, with the date on any other day. */
export function when(t: number, now: number = Date.now()): string {
  const time = new Date(t).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  if (new Date(t).toDateString() === new Date(now).toDateString()) return time;
  return `${new Date(t).toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" })} ${time}`;
}

export const words = (kind: string) => kind.replace(/_/g, " ");

/** 每日自由活动时段（'HH:MM-HH:MM' 字符串列表）与界面行之间的纯函数。
 *
 * 零依赖、无 React，node 可直接跑：见 app/web/daily-windows.test.mjs。
 */

export type DailyWindow = { start: string; end: string };

const HHMM = /^([01]\d|2[0-3]):([0-5]\d)$/;
/** 一位小时的合法时刻：后端正则允许 '9:00'，浏览器 input[type=time] 只认 '09:00'。 */
const ONE_DIGIT_HOUR = /^\d:[0-5]\d$/;

/** 只补合法的一位小时；'25:00'、'1:0' 等非法值原样留着，由 windowsProblem 报原因。 */
const padHour = (text: string): string => (ONE_DIGIT_HOUR.test(text) ? `0${text}` : text);

/** 服务端值 → 行。坏项保留空串，交给 windowsProblem 报原因（不静默丢段）。 */
export function parseWindows(value: unknown): DailyWindow[] {
  const list = Array.isArray(value) ? value : [];
  return list.map((item) => {
    const [start, end] = String(item ?? '').split('-');
    return { start: padHour(start ?? ''), end: padHour(end ?? '') };
  });
}

/** 行 → 服务端值。两位 HH:MM 由 input[type=time] 保证。 */
export function serializeWindows(rows: DailyWindow[]): string[] {
  return rows.map((row) => `${row.start}-${row.end}`);
}

/** 服务端值 → 稳定的 JSON 字符串：同一份配置永远同一个字符串，草稿比较不会伪冲突。 */
export function windowsJson(value: unknown): string {
  return JSON.stringify(serializeWindows(parseWindows(value)));
}

/** 草稿 JSON 字符串 → 行。 */
export function windowsFromJson(text: string): DailyWindow[] {
  try {
    return parseWindows(JSON.parse(text));
  } catch {
    return [];
  }
}

/** 本地校验：'' = 可保存，否则是人话原因。结束早于开始（跨夜）合法。 */
export function windowsProblem(rows: DailyWindow[]): string {
  for (let i = 0; i < rows.length; i++) {
    const { start, end } = rows[i];
    if (!HHMM.test(start)) return `第 ${i + 1} 段开始时间必须是 HH:MM`;
    if (!HHMM.test(end)) return `第 ${i + 1} 段结束时间必须是 HH:MM`;
    if (start === end) return `第 ${i + 1} 段开始和结束相同（零时长），请改时刻或删掉这段`;
  }
  return '';
}

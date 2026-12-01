/** Hangul syllable batchim → use 으로; otherwise 로. Non-Hangul last char → 로. */
export function withRo(label: string): string {
  const ch = [...label].at(-1);
  if (!ch) return `${label}로`;
  const code = ch.codePointAt(0) ?? 0;
  if (code < 0xac00 || code > 0xd7a3) return `${label}로`;
  return `${label}${(code - 0xac00) % 28 ? "으로" : "로"}`;
}

export function statusChangeLabel(label: string): string {
  return `${withRo(label)} 변경`;
}

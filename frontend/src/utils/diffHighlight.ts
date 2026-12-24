/**
 * Offline ES2020 (Chromium 90+ safe) CJK/Latin inline character/word diff
 * and synchronized side-by-side full-document diff row builder.
 */

import type { DocumentUnitItem, EvidenceItem } from "../types/api";

export interface InlineToken {
  kind: "equal" | "del" | "add";
  text: string;
}

export interface InlineDiffPair {
  oldTokens: InlineToken[];
  newTokens: InlineToken[];
}

export type SideRowKind = "equal" | "add" | "del" | "mod" | "page_header";

export interface SideBySideRow {
  rowKey: string;
  kind: SideRowKind;
  leftLineNo: number | null;
  rightLineNo: number | null;
  leftUnitIndex: number | null;
  rightUnitIndex: number | null;
  leftText: string;
  rightText: string;
  leftTokens: InlineToken[];
  rightTokens: InlineToken[];
  evidenceId: string | null;
  label?: string;
}

export interface MinimapBand {
  rowIndex: number;
  ratio: number;
  kind: "add" | "del" | "mod";
}

const TOKEN_RE = /[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]|[A-Za-z0-9_]+|\s+|[^\sA-Za-z0-9_\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]/g;

function tokenize(text: string): string[] {
  if (!text) return [];
  const matches = text.match(TOKEN_RE);
  return matches ? matches : Array.from(text);
}

function mergeTokens(tokens: InlineToken[]): InlineToken[] {
  const out: InlineToken[] = [];
  for (let i = 0; i < tokens.length; i += 1) {
    const cur = tokens[i];
    if (!cur.text) continue;
    if (out.length > 0 && out[out.length - 1].kind === cur.kind) {
      out[out.length - 1].text += cur.text;
    } else {
      out.push({ kind: cur.kind, text: cur.text });
    }
  }
  return out;
}

/**
 * Computes word/character-level inline diff tokens for Side A (old) and Side B (new).
 * Guards against O(N*M) blowup on massive paragraphs by trimming common prefix/suffix
 * and falling back gracefully above 450x450 differing tokens.
 */
export function computeInlineDiff(
  oldText: string | null | undefined,
  newText: string | null | undefined
): InlineDiffPair {
  const aStr = oldText || "";
  const bStr = newText || "";
  if (aStr === bStr) {
    const tok: InlineToken[] = aStr ? [{ kind: "equal", text: aStr }] : [];
    return { oldTokens: tok, newTokens: tok };
  }
  if (!aStr) {
    return { oldTokens: [], newTokens: [{ kind: "add", text: bStr }] };
  }
  if (!bStr) {
    return { oldTokens: [{ kind: "del", text: aStr }], newTokens: [] };
  }

  const a = tokenize(aStr);
  const b = tokenize(bStr);

  let prefix = 0;
  const minLen = Math.min(a.length, b.length);
  while (prefix < minLen && a[prefix] === b[prefix]) {
    prefix += 1;
  }

  let suffix = 0;
  while (
    suffix < minLen - prefix &&
    a[a.length - 1 - suffix] === b[b.length - 1 - suffix]
  ) {
    suffix += 1;
  }

  const prefixText = a.slice(0, prefix).join("");
  const suffixText = suffix > 0 ? a.slice(a.length - suffix).join("") : "";
  const midA = a.slice(prefix, a.length - suffix);
  const midB = b.slice(prefix, b.length - suffix);

  const oldOut: InlineToken[] = [];
  const newOut: InlineToken[] = [];
  if (prefixText) {
    oldOut.push({ kind: "equal", text: prefixText });
    newOut.push({ kind: "equal", text: prefixText });
  }

  if (midA.length === 0) {
    newOut.push({ kind: "add", text: midB.join("") });
  } else if (midB.length === 0) {
    oldOut.push({ kind: "del", text: midA.join("") });
  } else if (midA.length * midB.length > 200000) {
    oldOut.push({ kind: "del", text: midA.join("") });
    newOut.push({ kind: "add", text: midB.join("") });
  } else {
    const n = midA.length;
    const m = midB.length;
    const cols = m + 1;
    const dp = new Int32Array((n + 1) * cols);

    for (let i = n - 1; i >= 0; i -= 1) {
      const rowOff = i * cols;
      const nextOff = (i + 1) * cols;
      for (let j = m - 1; j >= 0; j -= 1) {
        if (midA[i] === midB[j]) {
          dp[rowOff + j] = dp[nextOff + j + 1] + 1;
        } else {
          const down = dp[nextOff + j];
          const right = dp[rowOff + j + 1];
          dp[rowOff + j] = down >= right ? down : right;
        }
      }
    }

    let i = 0;
    let j = 0;
    while (i < n && j < m) {
      if (midA[i] === midB[j]) {
        oldOut.push({ kind: "equal", text: midA[i] });
        newOut.push({ kind: "equal", text: midB[j] });
        i += 1;
        j += 1;
      } else if (dp[(i + 1) * cols + j] >= dp[i * cols + (j + 1)]) {
        oldOut.push({ kind: "del", text: midA[i] });
        i += 1;
      } else {
        newOut.push({ kind: "add", text: midB[j] });
        j += 1;
      }
    }
    while (i < n) {
      oldOut.push({ kind: "del", text: midA[i] });
      i += 1;
    }
    while (j < m) {
      newOut.push({ kind: "add", text: midB[j] });
      j += 1;
    }
  }

  if (suffixText) {
    oldOut.push({ kind: "equal", text: suffixText });
    newOut.push({ kind: "equal", text: suffixText });
  }

  return {
    oldTokens: mergeTokens(oldOut),
    newTokens: mergeTokens(newOut),
  };
}

interface FlatLine {
  unitIndex: number;
  lineNo: number;
  text: string;
}

function flattenUnits(units: DocumentUnitItem[]): FlatLine[] {
  const out: FlatLine[] = [];
  let lineNo = 1;
  for (let u = 0; u < units.length; u += 1) {
    const unit = units[u];
    const lines = (unit.text || "").split(/\r?\n/);
    for (let k = 0; k < lines.length; k += 1) {
      const trimmed = lines[k];
      if (!trimmed && lines.length === 1) continue;
      out.push({ unitIndex: unit.unit_index, lineNo, text: trimmed });
      lineNo += 1;
    }
  }
  return out;
}

function lineSimilarity(a: string, b: string): number {
  if (a === b) return 1;
  if (!a || !b) return 0;
  const setA = new Set(tokenize(a));
  const setB = new Set(tokenize(b));
  let inter = 0;
  setA.forEach((tok) => {
    if (setB.has(tok)) inter += 1;
  });
  return (2 * inter) / (setA.size + setB.size);
}

function matchEvidenceForLines(
  leftText: string,
  rightText: string,
  evidence: EvidenceItem[]
): string | null {
  const l = leftText.trim();
  const r = rightText.trim();
  if (!l && !r) return null;
  for (let i = 0; i < evidence.length; i += 1) {
    const ev = evidence[i];
    if (ev.channel === "visual") continue;
    const oldT = (ev.old || "").trim();
    const newT = (ev.new || "").trim();
    if (l && oldT && (oldT.indexOf(l) !== -1 || l.indexOf(oldT) !== -1)) {
      return ev.evidence_id;
    }
    if (r && newT && (newT.indexOf(r) !== -1 || r.indexOf(newT) !== -1)) {
      return ev.evidence_id;
    }
  }
  return null;
}

/**
 * Builds synchronized side-by-side diff rows for the full document lens (Beyond Compare style).
 */
export function buildSideBySideRows(
  unitsA: DocumentUnitItem[],
  unitsB: DocumentUnitItem[],
  evidence: EvidenceItem[]
): { rows: SideBySideRow[]; minimap: MinimapBand[]; changeRowIndices: number[] } {
  const linesA = flattenUnits(unitsA);
  const linesB = flattenUnits(unitsB);

  const n = linesA.length;
  const m = linesB.length;
  const rows: SideBySideRow[] = [];
  const minimap: MinimapBand[] = [];
  const changeRowIndices: number[] = [];

  if (n === 0 && m === 0) {
    return { rows, minimap, changeRowIndices };
  }

  // Exact LCS alignment on lines (capped cleanly for huge documents)
  const ops: Array<{ op: "eq" | "del" | "add"; aIdx?: number; bIdx?: number }> = [];

  if (n * m <= 900000) {
    const cols = m + 1;
    const dp = new Int32Array((n + 1) * cols);
    for (let i = n - 1; i >= 0; i -= 1) {
      const rowOff = i * cols;
      const nextOff = (i + 1) * cols;
      const aTxt = linesA[i].text;
      for (let j = m - 1; j >= 0; j -= 1) {
        if (aTxt === linesB[j].text) {
          dp[rowOff + j] = dp[nextOff + j + 1] + 1;
        } else {
          const down = dp[nextOff + j];
          const right = dp[rowOff + j + 1];
          dp[rowOff + j] = down >= right ? down : right;
        }
      }
    }
    let i = 0;
    let j = 0;
    while (i < n && j < m) {
      if (linesA[i].text === linesB[j].text) {
        ops.push({ op: "eq", aIdx: i, bIdx: j });
        i += 1;
        j += 1;
      } else if (dp[(i + 1) * cols + j] >= dp[i * cols + (j + 1)]) {
        ops.push({ op: "del", aIdx: i });
        i += 1;
      } else {
        ops.push({ op: "add", bIdx: j });
        j += 1;
      }
    }
    while (i < n) {
      ops.push({ op: "del", aIdx: i });
      i += 1;
    }
    while (j < m) {
      ops.push({ op: "add", bIdx: j });
      j += 1;
    }
  } else {
    // Linear fallback for >1000x1000 line documents
    const maxLen = Math.max(n, m);
    for (let k = 0; k < maxLen; k += 1) {
      if (k < n && k < m) {
        if (linesA[k].text === linesB[k].text) {
          ops.push({ op: "eq", aIdx: k, bIdx: k });
        } else {
          ops.push({ op: "del", aIdx: k });
          ops.push({ op: "add", bIdx: k });
        }
      } else if (k < n) {
        ops.push({ op: "del", aIdx: k });
      } else {
        ops.push({ op: "add", bIdx: k });
      }
    }
  }

  // Pair contiguous del+add hunks into side-by-side "mod" rows with inline character highlights
  let lastUnitA: number | null = null;
  let lastUnitB: number | null = null;
  const multiUnit = unitsA.length > 1 || unitsB.length > 1;

  function maybeInsertUnitHeader(uA: number | null, uB: number | null): void {
    if (!multiUnit) return;
    const changedA = uA !== null && uA !== lastUnitA;
    const changedB = uB !== null && uB !== lastUnitB;
    if (changedA || changedB) {
      if (uA !== null) lastUnitA = uA;
      if (uB !== null) lastUnitB = uB;
      const parts: string[] = [];
      if (lastUnitA !== null) parts.push(`A 第 ${lastUnitA} 页/节`);
      if (lastUnitB !== null) parts.push(`B 第 ${lastUnitB} 页/节`);
      rows.push({
        rowKey: `hdr_${rows.length}`,
        kind: "page_header",
        leftLineNo: null,
        rightLineNo: null,
        leftUnitIndex: lastUnitA,
        rightUnitIndex: lastUnitB,
        leftText: "",
        rightText: "",
        leftTokens: [],
        rightTokens: [],
        evidenceId: null,
        label: parts.join("  ↔  "),
      });
    }
  }

  let idx = 0;
  while (idx < ops.length) {
    const cur = ops[idx];
    if (cur.op === "eq") {
      const la = linesA[cur.aIdx!];
      const lb = linesB[cur.bIdx!];
      maybeInsertUnitHeader(la.unitIndex, lb.unitIndex);
      rows.push({
        rowKey: `eq_${la.lineNo}_${lb.lineNo}`,
        kind: "equal",
        leftLineNo: la.lineNo,
        rightLineNo: lb.lineNo,
        leftUnitIndex: la.unitIndex,
        rightUnitIndex: lb.unitIndex,
        leftText: la.text,
        rightText: lb.text,
        leftTokens: [{ kind: "equal", text: la.text }],
        rightTokens: [{ kind: "equal", text: lb.text }],
        evidenceId: null,
      });
      idx += 1;
      continue;
    }

    const delGroup: FlatLine[] = [];
    const addGroup: FlatLine[] = [];
    while (idx < ops.length && ops[idx].op !== "eq") {
      if (ops[idx].op === "del") delGroup.push(linesA[ops[idx].aIdx!]);
      else addGroup.push(linesB[ops[idx].bIdx!]);
      idx += 1;
    }

    const pairedCount = Math.min(delGroup.length, addGroup.length);
    for (let k = 0; k < pairedCount; k += 1) {
      const la = delGroup[k];
      const lb = addGroup[k];
      maybeInsertUnitHeader(la.unitIndex, lb.unitIndex);
      const sim = lineSimilarity(la.text, lb.text);
      const inline =
        sim >= 0.2
          ? computeInlineDiff(la.text, lb.text)
          : {
              oldTokens: [{ kind: "del" as const, text: la.text }],
              newTokens: [{ kind: "add" as const, text: lb.text }],
            };
      const rowIndex = rows.length;
      rows.push({
        rowKey: `mod_${la.lineNo}_${lb.lineNo}`,
        kind: "mod",
        leftLineNo: la.lineNo,
        rightLineNo: lb.lineNo,
        leftUnitIndex: la.unitIndex,
        rightUnitIndex: lb.unitIndex,
        leftText: la.text,
        rightText: lb.text,
        leftTokens: inline.oldTokens,
        rightTokens: inline.newTokens,
        evidenceId: matchEvidenceForLines(la.text, lb.text, evidence),
      });
      changeRowIndices.push(rowIndex);
    }

    for (let k = pairedCount; k < delGroup.length; k += 1) {
      const la = delGroup[k];
      maybeInsertUnitHeader(la.unitIndex, null);
      const rowIndex = rows.length;
      rows.push({
        rowKey: `del_${la.lineNo}`,
        kind: "del",
        leftLineNo: la.lineNo,
        rightLineNo: null,
        leftUnitIndex: la.unitIndex,
        rightUnitIndex: null,
        leftText: la.text,
        rightText: "",
        leftTokens: [{ kind: "del", text: la.text }],
        rightTokens: [],
        evidenceId: matchEvidenceForLines(la.text, "", evidence),
      });
      changeRowIndices.push(rowIndex);
    }

    for (let k = pairedCount; k < addGroup.length; k += 1) {
      const lb = addGroup[k];
      maybeInsertUnitHeader(null, lb.unitIndex);
      const rowIndex = rows.length;
      rows.push({
        rowKey: `add_${lb.lineNo}`,
        kind: "add",
        leftLineNo: null,
        rightLineNo: lb.lineNo,
        leftUnitIndex: null,
        rightUnitIndex: lb.unitIndex,
        leftText: "",
        rightText: lb.text,
        leftTokens: [],
        rightTokens: [{ kind: "add", text: lb.text }],
        evidenceId: matchEvidenceForLines("", lb.text, evidence),
      });
      changeRowIndices.push(rowIndex);
    }
  }

  const total = Math.max(rows.length, 1);
  for (let i = 0; i < changeRowIndices.length; i += 1) {
    const rIdx = changeRowIndices[i];
    const kind = rows[rIdx].kind;
    if (kind === "add" || kind === "del" || kind === "mod") {
      minimap.push({
        rowIndex: rIdx,
        ratio: rIdx / total,
        kind,
      });
    }
  }

  return { rows, minimap, changeRowIndices };
}

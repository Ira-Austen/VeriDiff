import type { GapItem } from "./types/api";

function pageRanges(sorted: number[]): string {
  const ranges: string[] = [];
  for (let i = 0; i < sorted.length; i++) {
    const start = sorted[i];
    while (sorted[i + 1] === sorted[i] + 1) i++;
    ranges.push(start === sorted[i] ? String(start) : `${start}–${sorted[i]}`);
  }
  return ranges.join("、");
}

export interface AnnotationGroups {
  representatives: number[];
  members: Map<number, number[]>;
  count: number;
}

function annotationGroups(
  pages: Map<number, GapItem>, field: "annotation_layout_page" | "annotation_match_page"
): AnnotationGroups {
  const byFirst = new Map<number, number[]>();
  const members = new Map<number, number[]>();
  const single: number[] = [];
  for (const [page, gap] of pages) {
    const first = gap[field];
    // 旧记录或缺少代表页时保留该页，不跳转到其他文件或原因。
    if (first == null || first > page || pages.get(first)?.[field] !== first) {
      single.push(page);
      continue;
    }
    const group = byFirst.get(first) ?? [];
    group.push(page);
    byFirst.set(first, group);
  }
  const repeated: number[][] = [];
  for (const group of byFirst.values()) {
    if (group.length === 1) {
      single.push(group[0]);
      continue;
    }
    group.sort((a, b) => a - b);
    repeated.push(group);
    for (const page of group) members.set(page, group);
  }
  repeated.sort((a, b) => a.length - b.length || a[0] - b[0]);
  const representatives = single.sort((a, b) => a - b).concat(repeated.map(group => group[0]));
  return { representatives, members, count: repeated.length };
}

export function groupReviewGaps(gaps: GapItem[]) {
  const groups = new Map<string, { gap: GapItem; pages: Map<number, GapItem> }>();
  gaps.forEach((gap, index) => {
    // 未定位到文件或原页的提示可能来自不同配对，逐项保留。
    const key = gap.input_id && gap.page != null
      ? JSON.stringify([gap.input_id, gap.channel, gap.reason])
      : String(index);
    const group = groups.get(key) ?? { gap, pages: new Map<number, GapItem>() };
    if (gap.page != null) group.pages.set(gap.page, gap);
    groups.set(key, group);
  });
  return [...groups.values()].map(({ gap, pages }) => {
    const sorted = [...pages.keys()].sort((a, b) => a - b);
    return {
      ...gap, range: pageRanges(sorted), count: pages.size, pages: sorted,
      layout: annotationGroups(pages, "annotation_layout_page"),
      match: annotationGroups(pages, "annotation_match_page"),
    };
  });
}

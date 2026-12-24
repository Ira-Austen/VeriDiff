import type {
  ExcludedFileEntry,
  PairingEntry,
  PairingResponse,
  UnpairedFileEntry,
} from "../types/api";

export type FolderNodeStatus = "confirmed" | "pending" | "old_only" | "new_only" | "excluded";

export interface FolderLeafItem {
  key: string;
  name: string;
  status: FolderNodeStatus;
  oldRelpath: string | null;
  newRelpath: string | null;
  oldFileId: string | null;
  newFileId: string | null;
  oldBytes?: number | null;
  newBytes?: number | null;
  sameContent?: boolean;
  moveKind?: "NONE" | "MOVED" | "RENAMED" | "MOVED_AND_RENAMED";
  contentStatus?: string;
  similarity?: number | null;
  matchKind: string;
  reason?: string;
  reasonLabel?: string;
  excludeReason?: string;
}

export interface FolderTreeNode {
  path: string;
  name: string;
  depth: number;
  children: FolderTreeNode[];
  files: FolderLeafItem[];
  counts: {
    confirmed: number;
    pending: number;
    old_only: number;
    new_only: number;
    excluded: number;
    identical: number;
    modified: number;
  };
}

function stripGroupPrefix(relpath: string): string {
  const norm = relpath.replace(/\\/g, "/").replace(/^\/+/, "");
  const parts = norm.split("/");
  if (parts.length > 1 && (parts[0].toLowerCase() === "old" || parts[0].toLowerCase() === "new")) {
    return parts.slice(1).join("/");
  }
  return norm;
}

function splitDirAndName(relpath: string): { dir: string; name: string } {
  const clean = stripGroupPrefix(relpath);
  const idx = clean.lastIndexOf("/");
  if (idx === -1) return { dir: "", name: clean };
  return { dir: clean.slice(0, idx), name: clean.slice(idx + 1) };
}

function emptyCounts() {
  return {
    confirmed: 0,
    pending: 0,
    old_only: 0,
    new_only: 0,
    excluded: 0,
    identical: 0,
    modified: 0,
  };
}

export function buildFolderPairingTree(proposal: PairingResponse): FolderTreeNode {
  const root: FolderTreeNode = {
    path: "",
    name: "根目录",
    depth: 0,
    children: [],
    files: [],
    counts: emptyCounts(),
  };
  const dirMap = new Map<string, FolderTreeNode>();
  dirMap.set("", root);

  function ensureDir(dirPath: string): FolderTreeNode {
    if (!dirPath) return root;
    const existing = dirMap.get(dirPath);
    if (existing) return existing;
    const parts = dirPath.split("/");
    let curPath = "";
    let parent = root;
    for (let i = 0; i < parts.length; i += 1) {
      const seg = parts[i];
      curPath = curPath ? `${curPath}/${seg}` : seg;
      let node = dirMap.get(curPath);
      if (!node) {
        node = {
          path: curPath,
          name: seg,
          depth: i + 1,
          children: [],
          files: [],
          counts: emptyCounts(),
        };
        dirMap.set(curPath, node);
        parent.children.push(node);
      }
      parent = node;
    }
    return parent;
  }

  function addLeaf(rel: string, leaf: FolderLeafItem): void {
    const { dir } = splitDirAndName(rel);
    const target = ensureDir(dir);
    target.files.push(leaf);
  }

  for (let i = 0; i < proposal.confirmed.length; i += 1) {
    const c: PairingEntry = proposal.confirmed[i];
    const { name } = splitDirAndName(c.old_relpath);
    addLeaf(c.old_relpath, {
      key: `${c.old_file_id}::${c.new_file_id}`,
      name,
      status: "confirmed",
      oldRelpath: c.old_relpath,
      newRelpath: c.new_relpath,
      oldFileId: c.old_file_id,
      newFileId: c.new_file_id,
      oldBytes: c.old_bytes,
      newBytes: c.new_bytes,
      sameContent: c.same_content,
      moveKind: c.move_kind,
      contentStatus: c.content_status,
      similarity: c.similarity,
      matchKind: c.match_kind,
      reason: c.reason,
      reasonLabel: c.reason_label,
    });
  }

  for (let i = 0; i < proposal.pending_pairings.length; i += 1) {
    const p: PairingEntry = proposal.pending_pairings[i];
    const { name } = splitDirAndName(p.old_relpath);
    addLeaf(p.old_relpath, {
      key: `${p.old_file_id}::${p.new_file_id}`,
      name,
      status: "pending",
      oldRelpath: p.old_relpath,
      newRelpath: p.new_relpath,
      oldFileId: p.old_file_id,
      newFileId: p.new_file_id,
      oldBytes: p.old_bytes,
      newBytes: p.new_bytes,
      sameContent: p.same_content,
      moveKind: p.move_kind,
      contentStatus: p.content_status,
      similarity: p.similarity,
      matchKind: p.match_kind,
      reason: p.reason,
      reasonLabel: p.reason_label,
    });
  }

  for (let i = 0; i < proposal.unpaired_old.length; i += 1) {
    const u: UnpairedFileEntry = proposal.unpaired_old[i];
    const { name } = splitDirAndName(u.original_relpath);
    addLeaf(u.original_relpath, {
      key: `old::${u.project_file_id}`,
      name,
      status: "old_only",
      oldRelpath: u.original_relpath,
      newRelpath: null,
      oldFileId: u.project_file_id,
      newFileId: null,
      oldBytes: u.byte_length,
      matchKind: "UNPAIRED_OLD",
    });
  }

  for (let i = 0; i < proposal.unpaired_new.length; i += 1) {
    const u: UnpairedFileEntry = proposal.unpaired_new[i];
    const { name } = splitDirAndName(u.original_relpath);
    addLeaf(u.original_relpath, {
      key: `new::${u.project_file_id}`,
      name,
      status: "new_only",
      oldRelpath: null,
      newRelpath: u.original_relpath,
      oldFileId: null,
      newFileId: u.project_file_id,
      newBytes: u.byte_length,
      matchKind: "UNPAIRED_NEW",
    });
  }

  const exOld: ExcludedFileEntry[] = proposal.excluded_old || [];
  for (let i = 0; i < exOld.length; i += 1) {
    const ex = exOld[i];
    const { name } = splitDirAndName(ex.original_relpath);
    addLeaf(ex.original_relpath, {
      key: `ex_old::${ex.project_file_id}`,
      name,
      status: "excluded",
      oldRelpath: ex.original_relpath,
      newRelpath: null,
      oldFileId: ex.project_file_id,
      newFileId: null,
      oldBytes: ex.byte_length,
      matchKind: "EXCLUDED_OLD",
      excludeReason: ex.exclude_reason,
    });
  }

  const exNew: ExcludedFileEntry[] = proposal.excluded_new || [];
  for (let i = 0; i < exNew.length; i += 1) {
    const ex = exNew[i];
    const { name } = splitDirAndName(ex.original_relpath);
    addLeaf(ex.original_relpath, {
      key: `ex_new::${ex.project_file_id}`,
      name,
      status: "excluded",
      oldRelpath: null,
      newRelpath: ex.original_relpath,
      oldFileId: null,
      newFileId: ex.project_file_id,
      newBytes: ex.byte_length,
      matchKind: "EXCLUDED_NEW",
      excludeReason: ex.exclude_reason,
    });
  }

  function rollup(node: FolderTreeNode): void {
    node.children.sort((a, b) => a.name.localeCompare(b.name));
    node.files.sort((a, b) => a.name.localeCompare(b.name));
    const counts = emptyCounts();
    for (let i = 0; i < node.files.length; i += 1) {
      const f = node.files[i];
      counts[f.status] += 1;
      if (f.status === "confirmed") {
        if (f.sameContent) counts.identical += 1;
        else counts.modified += 1;
      }
    }
    for (let i = 0; i < node.children.length; i += 1) {
      rollup(node.children[i]);
      counts.confirmed += node.children[i].counts.confirmed;
      counts.pending += node.children[i].counts.pending;
      counts.old_only += node.children[i].counts.old_only;
      counts.new_only += node.children[i].counts.new_only;
      counts.excluded += node.children[i].counts.excluded;
      counts.identical += node.children[i].counts.identical;
      counts.modified += node.children[i].counts.modified;
    }
    node.counts = counts;
  }

  rollup(root);
  return root;
}

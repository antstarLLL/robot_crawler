import { App, Button, Checkbox, Input, Space } from "antd";
import axios from "axios";
import { useRef, useState } from "react";
import { formatAxiosError } from "../utils/formatAxiosError";

const CHUNK = 2097152;

function relFileName(file: File): string {
  const w = (file as File & { webkitRelativePath?: string }).webkitRelativePath;
  if (w && w.trim()) return w.replace(/\\/g, "/");
  return file.name;
}

async function uploadOne(
  file: File,
  opts: { dataset: string; subdir: string; uploadRel?: string },
): Promise<string> {
  const rel = opts.uploadRel || relFileName(file);
  const initBody = JSON.stringify({
    filename: rel,
    total_size: file.size,
    dataset_name: opts.dataset,
    subdir: opts.subdir,
  });
  const r = await fetch("/upload/cephfs/init", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: initBody,
  });
  if (!r.ok) throw new Error(await r.text());
  const j = (await r.json()) as { upload_id: string; received_bytes?: number };
  let off = j.received_bytes || 0;
  while (off < file.size) {
    const end = Math.min(off + CHUNK, file.size);
    const slice = file.slice(off, end);
    const buf = await slice.arrayBuffer();
    const pr = await fetch(`/upload/cephfs/${encodeURIComponent(j.upload_id)}/chunk?offset=${off}`, {
      method: "PUT",
      body: buf,
    });
    if (!pr.ok) throw new Error(await pr.text());
    const pj = (await pr.json()) as { received_bytes: number };
    off = pj.received_bytes;
  }
  const cr = await fetch(`/upload/cephfs/${encodeURIComponent(j.upload_id)}/complete`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
  if (!cr.ok) throw new Error(await cr.text());
  const cj = (await cr.json()) as { final_path: string };
  return cj.final_path;
}

/** 浏览器直传 CephFS（分片 PUT → Import Server），与 Streamlit iframe 逻辑对齐 */
export default function CephfsChunkUpload({
  syncToken,
  onMergeRequest,
  defaultDataset,
}: {
  syncToken: string;
  onMergeRequest: () => void;
  defaultDataset: string;
}) {
  const { message } = App.useApp();
  const [subdir, setSubdir] = useState("");
  const [dataset, setDataset] = useState(defaultDataset);
  const [folderMode, setFolderMode] = useState(false);
  const [busy, setBusy] = useState(false);
  const [log, setLog] = useState<string[]>([]);
  const fiRef = useRef<HTMLInputElement>(null);

  const pushLog = (s: string) => {
    const line = `${new Date().toISOString().slice(11, 19)} ${s}`;
    setLog((prev) => [line, ...prev].slice(0, 80));
  };

  const run = async () => {
    const fi = fiRef.current;
    const files = fi?.files;
    if (!files?.length) {
      message.warning(folderMode ? "请选择文件夹或拖入队列（简化版请用文件多选）" : "请先选择文件");
      return;
    }
    setBusy(true);
    const paths: string[] = [];
    try {
      pushLog(`开始上传 ${files.length} 个文件…`);
      for (let i = 0; i < files.length; i++) {
        const f = files[i];
        const disp = relFileName(f);
        pushLog(`上传: ${disp} (${f.size} B)`);
        const fp = await uploadOne(f, { dataset, subdir, uploadRel: folderMode ? disp : undefined });
        paths.push(fp);
        pushLog(`完成: ${fp}`);
      }
      const reg = await axios.post("/import/browser-upload/register", { token: syncToken, paths });
      if (!reg.data?.ok) {
        const d = reg.data as unknown;
        throw new Error(typeof d === "object" && d !== null ? JSON.stringify(d) : String(d));
      }
      message.success(`已登记 ${paths.length} 条路径，请点击「合并直传路径」`);
      pushLog("已登记，等待合并");
      if (fi) fi.value = "";
    } catch (e) {
      const msg = e instanceof Error ? e.message : formatAxiosError(e);
      message.error(msg);
      pushLog(`错误: ${msg}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Space direction="vertical" style={{ width: "100%" }} size="small">
      <Input addonBefore="dataset_name" value={dataset} onChange={(e) => setDataset(e.target.value)} />
      <Input addonBefore="子目录(可选)" value={subdir} onChange={(e) => setSubdir(e.target.value)} placeholder="my_dataset/run1" />
      <Checkbox checked={folderMode} onChange={(e) => setFolderMode(e.target.checked)}>
        文件夹模式（webkitdirectory）
      </Checkbox>
      <input
        ref={fiRef}
        type="file"
        multiple
        {...(folderMode ? { webkitdirectory: "", directory: "" } : {})}
        style={{ width: "100%" }}
      />
      <Space wrap>
        <Button type="primary" loading={busy} onClick={() => void run()}>
          开始直传
        </Button>
        <Button onClick={onMergeRequest}>合并直传路径到待导入</Button>
      </Space>
      <pre style={{ maxHeight: 160, overflow: "auto", background: "#f5f5f5", padding: 8, fontSize: 11 }}>
        {log.join("\n")}
      </pre>
    </Space>
  );
}

import { App, Button, Input, List, Space, Typography } from "antd";
import axios from "axios";
import { useEffect, useState } from "react";
import { formatAxiosError } from "../utils/formatAxiosError";

type ListItem = { name: string; path: string; is_dir: boolean; size: number; mtime: number };

/** 服务器侧路径浏览（Import Server /import/paths/*） */
export default function PathBrowser({
  initialCwd,
  onAppendPaths,
}: {
  initialCwd: string;
  onAppendPaths: (paths: string[]) => void;
}) {
  const { message } = App.useApp();
  const [cwd, setCwd] = useState(initialCwd);
  const [items, setItems] = useState<ListItem[]>([]);
  const [mkdirName, setMkdirName] = useState("");
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      setLoading(true);
      try {
        const { data } = await axios.get<{ path: string; items: ListItem[] }>("/import/paths/list", {
          params: { path: cwd },
        });
        if (cancelled) return;
        setCwd(data.path);
        const all = data.items || [];
        setItems([...all.filter((x) => x.is_dir), ...all.filter((x) => !x.is_dir)]);
      } catch (e) {
        if (!cancelled) message.error(formatAxiosError(e));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [cwd, message]);

  const parent = () => {
    const norm = cwd.replace(/\/+$/, "") || "/";
    if (norm === "/") return;
    const parentPath = norm.split("/").slice(0, -1).join("/") || "/";
    setCwd(parentPath);
  };

  const enter = (name: string) => {
    setCwd(`${cwd.replace(/\/+$/, "")}/${name}`);
  };

  const mkdir = async () => {
    const name = mkdirName.trim();
    if (!name || name.includes("/")) {
      message.warning("请输入单级目录名，不含 /");
      return;
    }
    try {
      const { data } = await axios.post("/import/paths/mkdir", { parent: cwd, name });
      if (data?.ok && data?.path) {
        message.success("已创建或已存在");
        setCwd(String(data.path));
        setMkdirName("");
      } else message.error(typeof data === "object" ? JSON.stringify(data) : String(data));
    } catch (e) {
      message.error(formatAxiosError(e));
    }
  };

  return (
    <Space direction="vertical" style={{ width: "100%" }} size="small">
      <Typography.Paragraph copyable style={{ marginBottom: 0, wordBreak: "break-all" }}>
        {cwd}
      </Typography.Paragraph>
      <Space wrap>
        <Button size="small" onClick={() => parent()}>
          上级
        </Button>
        <Button size="small" type="primary" onClick={() => onAppendPaths([cwd])}>
          将当前路径加入待导入
        </Button>
      </Space>
      <Space.Compact style={{ maxWidth: 360 }}>
        <Input placeholder="新建子目录名" value={mkdirName} onChange={(e) => setMkdirName(e.target.value)} />
        <Button onClick={() => void mkdir()}>创建</Button>
      </Space.Compact>
      <List
        size="small"
        bordered
        loading={loading}
        dataSource={items}
        style={{ maxHeight: 280, overflow: "auto" }}
        renderItem={(it) => (
          <List.Item
            actions={
              it.is_dir
                ? [
                    <a key="go" onClick={() => enter(it.name)}>
                      进入
                    </a>,
                  ]
                : undefined
            }
          >
            {it.is_dir ? `📁 ${it.name}` : `📄 ${it.name}`}
          </List.Item>
        )}
      />
    </Space>
  );
}

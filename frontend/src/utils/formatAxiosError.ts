import axios from "axios";

/**
 * 将 axios 错误转为可读字符串。FastAPI 常见体为 `{ "detail": "..." }` 或 `{ "detail": [...] }`。
 */
export function formatAxiosError(e: unknown): string {
  if (!axios.isAxiosError(e)) return String(e);
  const d = e.response?.data;
  if (d == null || d === "") return e.message || "请求失败";
  if (typeof d === "string") return d;
  if (typeof d === "object" && d !== null) {
    const o = d as Record<string, unknown>;
    if ("detail" in o) {
      const det = o.detail;
      if (typeof det === "string") return det;
      if (Array.isArray(det)) {
        try {
          return JSON.stringify(det);
        } catch {
          return e.message;
        }
      }
      if (det && typeof det === "object") return JSON.stringify(det);
    }
    try {
      return JSON.stringify(d);
    } catch {
      return e.message;
    }
  }
  return e.message;
}

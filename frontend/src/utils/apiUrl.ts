/**
 * 与 Vite `base` 一致的前缀，避免子路径部署时 `/api/...` 落到站点根而 404。
 * @param suffix 例如 `api/assets/1/cephfs-download`（不要前导 `/`）
 */
export function apiUrl(suffix: string): string {
  let base = import.meta.env.BASE_URL || "/";
  if (!base.endsWith("/")) base = `${base}/`;
  const s = suffix.replace(/^\//, "");
  return `${base}${s}`;
}

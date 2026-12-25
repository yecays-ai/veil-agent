export function phoneUrl(view?: string) {
  const url = new URL(location.pathname, location.origin);
  const token = new URLSearchParams(location.search).get("t");
  if (token) url.searchParams.set("t", token);
  if (view) url.searchParams.set("view", view);
  return url.pathname + url.search;
}

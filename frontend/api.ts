const base = 'http://localhost:8000/api';
export async function request<T>(path: string, options?: RequestInit): Promise<T> {
  let response: Response;
  try { response = await fetch(base + path, options); }
  catch { throw new Error("Can't reach SteamIntel right now"); }
  const body = await response.json().catch(() => null);
  if (!response.ok) throw new Error(typeof body?.detail === 'string' ? body.detail : 'Request failed (' + response.status + ').');
  return body as T;
}
export type Mode = 'chat' | 'recommend';
type Reply = { reply: string; session_id: string; tool_calls: {args?: {sql_query?: string}}[] };
export function ask(message: string, session_id: string | null, mode: Mode, steam_id: string | null) {
  return request<Reply>('/chat', {method:'POST', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({message, session_id, mode, steam_id})});
}
export function suggestions(mode: Mode, linked: boolean) {
  return request<{suggestions:string[]}>('/suggestions?mode=' + mode + '&linked=' + linked + '&count=4');
}

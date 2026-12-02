// The built app is served by the API itself (python start.py), so it calls its own address. The dev server
// (npm run dev, port 5173) calls the API on localhost:8000. VITE_API_URL (e.g. in frontend/.env.local) overrides both.
const base = (import.meta.env.VITE_API_URL || (import.meta.env.DEV ? 'http://localhost:8000' : '')).replace(/\/+$/, '') + '/api';
const json = {'Content-Type': 'application/json'};
export async function request<T>(path: string, options?: RequestInit): Promise<T> {
  let response: Response;
  try { response = await fetch(base + path, options); }
  catch { throw new Error("Can't reach SteamIntel right now"); }
  const body = await response.json().catch(() => null);
  if (!response.ok) throw new Error(typeof body?.detail === 'string' ? body.detail : 'Request failed (' + response.status + ').');
  return body as T;
}
export type Mode = 'chat' | 'recommend';
export type Turn = {role: 'user' | 'assistant'; text: string};
type Reply = { reply: string; session_id: string; tool_calls: {args?: {sql_query?: string}}[] };
// context: earlier turns carried into a brand-new chat ("Continue in a new chat"); only sent with its first message
export function ask(message: string, session_id: string | null, mode: Mode, steam_id: string | null, context?: Turn[] | null) {
  return request<Reply>('/chat', {method:'POST', headers:json,
    body:JSON.stringify({message, session_id, mode, steam_id, ...(context?.length ? {context} : {})})});
}
export function suggestions(mode: Mode, linked: boolean, count = 4) {
  return request<{suggestions:string[]}>('/suggestions?mode=' + mode + '&linked=' + linked + '&count=' + count);
}

export type Account = {steam_id: string; persona_name: string | null; avatar_url: string | null;
  profile_url: string | null; games_visible: boolean; game_count: number; message: string | null};
// profile: whatever the user pasted (profile link, custom /id/ link, or the 17-digit SteamID64)
export function connectSteam(profile: string) {
  return request<Account>('/steam/connect', {method:'POST', headers:json, body:JSON.stringify({profile})});
}
export function steamAccount(steam_id: string) {
  return request<Account>('/steam/account/' + encodeURIComponent(steam_id));
}

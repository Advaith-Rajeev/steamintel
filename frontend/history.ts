// Saved chats live only in this browser. Each one is the conversation's HTML, gzip-compressed with the
// browser's built-in CompressionStream and stored base64-encoded in localStorage; an index keeps the titles.
import type { Mode } from './api';

export type ChatMeta = {id: string; title: string; mode: Mode; updated: number};
const INDEX = 'steamintel.chats';
const PREFIX = 'steamintel.chat.';
const MAX_CHATS = 30;

async function gzip(text: string) {
  const stream = new Blob([text]).stream().pipeThrough(new CompressionStream('gzip'));
  const bytes = new Uint8Array(await new Response(stream).arrayBuffer());
  let binary = '';
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}
function gunzip(data: string) {
  const bytes = Uint8Array.from(atob(data), c => c.charCodeAt(0));
  return new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'))).text();
}

function readIndex(): ChatMeta[] {
  try { return JSON.parse(localStorage.getItem(INDEX) ?? '[]'); } catch { return []; }
}
export function listChats() {
  return readIndex().sort((a, b) => b.updated - a.updated);
}
export async function saveChat(meta: ChatMeta, html: string) {
  const data = await gzip(html);
  const list = [meta, ...listChats().filter(c => c.id !== meta.id)];
  for (const old of list.splice(MAX_CHATS)) localStorage.removeItem(PREFIX + old.id);
  for (;;) {
    try {
      localStorage.setItem(PREFIX + meta.id, data);
      localStorage.setItem(INDEX, JSON.stringify(list));
      return;
    } catch (e) {
      // storage full: drop the oldest saved chat and try again
      const old = list.length > 1 ? list.pop()! : null;
      if (!old) throw e;
      localStorage.removeItem(PREFIX + old.id);
    }
  }
}
export async function loadChat(id: string) {
  const data = localStorage.getItem(PREFIX + id);
  return data === null ? null : gunzip(data);
}
export function deleteChat(id: string) {
  localStorage.removeItem(PREFIX + id);
  localStorage.setItem(INDEX, JSON.stringify(readIndex().filter(c => c.id !== id)));
}

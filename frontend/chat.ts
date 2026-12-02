import MarkdownIt from 'markdown-it';
import { ask, request, suggestions } from './api';
import './style.css';

const md = new MarkdownIt({html:false});
const el = (id: string) => document.getElementById(id)!;
const prompt = el('prompt') as HTMLInputElement;
const send = el('send') as HTMLButtonElement;
const reset = el('reset') as HTMLButtonElement;
let session: string | null = null;
let busy = false;

function controls() {
  send.disabled = busy || !prompt.value.trim();
  reset.disabled = busy;
  prompt.readOnly = busy;
  for (const button of el('suggestions').querySelectorAll('button')) button.disabled = busy;
}
function article(label: string) {
  const item = document.createElement('article');
  const author = document.createElement('small');
  author.textContent = label;
  item.append(author);
  el('messages').append(item);
  return item;
}
function errorText(e: unknown) { return e instanceof Error ? e.message : 'Please try again.'; }

async function submit(message: string) {
  if (busy || !message.trim()) return;
  busy = true;
  prompt.value = '';
  controls();
  el('error').textContent = '';
  el('welcome').hidden = el('suggestions').hidden = true;
  const question = article('You');
  question.append(document.createTextNode(message));
  el('status').textContent = 'SteamIntel is looking into that…';
  prompt.scrollIntoView({block:'nearest'});
  try {
    const reply = await ask(message, session, 'chat', null);
    session = reply.session_id;
    const answer = article('SteamIntel');
    const body = document.createElement('div');
    body.className = 'markdown';
    body.innerHTML = md.render(reply.reply);
    answer.append(body);
    const sql = reply.tool_calls.map(call => call.args?.sql_query).filter(Boolean);
    if (sql.length) {
      const details = document.createElement('details');
      const summary = document.createElement('summary');
      summary.textContent = 'Show SQL';
      const code = document.createElement('pre');
      code.textContent = sql.join('\n\n');
      details.append(summary, code);
      answer.append(details);
    }
    answer.scrollIntoView({block:'start'});
  } catch (e) {
    question.remove();
    prompt.value = message;
    el('error').textContent = errorText(e);
    el('welcome').hidden = el('suggestions').hidden = Boolean(session);
  } finally {
    el('status').textContent = '';
    reset.hidden = !session;
    busy = false;
    controls();
    prompt.focus({preventScroll:true});
  }
}
document.querySelector('form')!.onsubmit = event => { event.preventDefault(); void submit(prompt.value.trim()); };
prompt.oninput = controls;
reset.onclick = async () => {
  if (!session || busy) return;
  busy = true;
  controls();
  try {
    await request('/chat/' + encodeURIComponent(session), {method:'DELETE'});
    session = null;
    prompt.value = '';
    el('messages').replaceChildren();
    el('error').textContent = '';
    reset.hidden = true;
    el('welcome').hidden = el('suggestions').hidden = false;
    window.scrollTo(0,0);
  } catch (e) { el('error').textContent = errorText(e); }
  finally { busy = false; controls(); prompt.focus(); }
};

void request<{ok:boolean}>('/health').then(data => {
  if (!data.ok) throw new Error();
}).catch(() => { el('health').textContent = "Can't reach SteamIntel right now"; });
void request<{games:number; last_refreshed:string|null}>('/stats').then(data => {
  const date = new Date(data.last_refreshed ?? '');
  el('stats').textContent = data.games.toLocaleString() + ' games' + (isNaN(date.getTime()) ? '' : ' · updated ' + date.toLocaleDateString(undefined,{month:'short',day:'numeric'}));
}).catch(() => {});
void suggestions('chat',false).then(data => {
  for (const text of data.suggestions.slice(0,4)) {
    const button = document.createElement('button');
    button.textContent = text;
    button.onclick = () => void submit(text);
    el('suggestions').append(button);
  }
}).catch(() => {});

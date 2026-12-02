import MarkdownIt from 'markdown-it';
import { ask, connectSteam, request, steamAccount, suggestions, type Account, type Mode, type Turn } from './api';
import { deleteChat, listChats, loadChat, saveChat, type ChatMeta } from './history';
import { Wheel } from './wheel';
import './style.css';

const md = new MarkdownIt({html:false, linkify:true});  // linkify: bare store URLs in replies become links
const el = <T extends HTMLElement = HTMLElement>(id: string) => document.getElementById(id) as T;
const prompt = el<HTMLInputElement>('prompt');
const send = el<HTMLButtonElement>('send');
const reset = el<HTMLButtonElement>('reset');
const accountButton = el<HTMLButtonElement>('account');
const accountMenu = el('account-menu');
const profileInput = el<HTMLInputElement>('profile');
const connectDialog = el<HTMLDialogElement>('connect-dialog');
const ACCOUNT_KEY = 'steamintel.account';
const MAX_CONTEXT_TURNS = 16;  // the backend accepts up to 16 carried-over turns of 4,000 characters
const LIBRARY_PROMPT = el('library-prompt').textContent!;
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');

// the chat being typed into. Once you leave it (New chat, a tab switch, or opening a saved chat) it's only
// kept as a saved, read-only copy, because the server forgets its side of the conversation
type Live = {id: string; mode: Mode; session: string | null; title: string; context: Turn[] | null};
let live: Live = fresh('chat');
let viewing: ChatMeta | null = null;  // a saved chat open read-only
let account: Account | null = null;
let busy = false;
let suggestionRequest = 0;

function fresh(mode: Mode): Live { return {id: crypto.randomUUID(), mode, session: null, title: '', context: null}; }
function errorText(e: unknown) { return e instanceof Error ? e.message : 'Please try again.'; }
function store(action: () => void) { try { action(); } catch { /* storage blocked: still works, just not saved */ } }
function currentMode(): Mode { return viewing?.mode ?? live.mode; }

function controls() {
  send.disabled = busy || !prompt.value.trim();
  reset.disabled = busy;
  prompt.readOnly = busy;
  wheel.disabled = busy;
  el('wheel').classList.toggle('busy', busy);
  for (const button of document.querySelectorAll<HTMLButtonElement>('#chat-list button, #continue, .mode-tab, #library-prompt')) button.disabled = busy;
}
function updateHeader() {
  reset.hidden = !(live.session || live.context || viewing);
  const mode = currentMode();
  for (const [id, tabMode] of [['tab-chat', 'chat'], ['tab-recommend', 'recommend']] as const) {
    el(id).setAttribute('aria-selected', String(mode === tabMode));
  }
  document.body.classList.toggle('recs', mode === 'recommend');  // fades the page from blue to green
}

// swap an element's text with a quick fade-and-slide, so the two pages are easy to tell apart
function swapText(node: HTMLElement, text: string) {
  if (node.textContent === text) return;
  if (reducedMotion.matches || !node.animate) { node.textContent = text; return; }
  node.getAnimations().forEach(a => a.cancel());
  node.animate([{opacity: 1, transform: 'none'}, {opacity: 0, transform: 'translateY(-6px)'}],
               {duration: 110, easing: 'ease-in'}).finished.then(() => {
    node.textContent = text;
    node.animate([{opacity: 0, transform: 'translateY(6px)'}, {opacity: 1, transform: 'none'}],
                 {duration: 180, easing: 'cubic-bezier(.2,.8,.2,1)'});
  }).catch(() => { node.textContent = text; });
}

// ---------------------------------------------------------------- messages

function article(role: 'user' | 'assistant', text: string) {
  const item = document.createElement('article');
  item.dataset.role = role;
  item.dataset.text = text;  // the original text (Markdown for answers), used to carry a saved chat into a new one
  const author = document.createElement('small');
  author.textContent = role === 'user' ? 'You' : 'SteamIntel';
  item.append(author);
  el('messages').append(item);
  return item;
}
function notice(text: string) {
  const note = document.createElement('p');
  note.className = 'notice';
  note.textContent = text;
  return note;
}
function turnsFrom(root: HTMLElement): Turn[] {
  const turns: Turn[] = [];
  for (const item of root.querySelectorAll<HTMLElement>('article[data-role]')) {
    const text = (item.dataset.text ?? '').trim();
    if (text) turns.push({role: item.dataset.role === 'user' ? 'user' : 'assistant', text: text.slice(0, 4000)});
  }
  return turns.slice(-MAX_CONTEXT_TURNS);
}
function hideStart(hidden: boolean) {
  el('welcome').hidden = el('suggestions').hidden = hidden;
  el('quick').hidden = hidden || !(live.mode === 'recommend' && account?.games_visible);
}

async function submit(message: string) {
  if (busy || viewing || !message.trim()) return;
  busy = true;
  prompt.value = '';
  controls();
  el('error').textContent = '';
  hideStart(true);
  const question = article('user', message);
  const text = document.createElement('p');
  text.className = 'user-text';
  text.textContent = message;
  question.append(text);
  el('status').textContent = live.mode === 'recommend' ? 'SteamIntel is finding games for you…' : 'SteamIntel is looking into that…';
  prompt.scrollIntoView({block:'nearest'});
  try {
    const sent = live.session;
    const reply = await ask(message, live.session, live.mode, account?.steam_id ?? null, live.session ? null : live.context);
    live.session = reply.session_id;
    live.context = null;
    if (sent && sent !== reply.session_id) {
      // the server forgot the old chat (idle for an hour, or restarted), so this answer has no earlier context
      question.before(notice('Your previous chat expired, so SteamIntel started a new one and doesn\'t remember the messages above.'));
    }
    const answer = article('assistant', reply.reply);
    const body = document.createElement('div');
    body.className = 'markdown';
    body.innerHTML = md.render(reply.reply);
    for (const link of body.querySelectorAll('a')) {  // keep the chat open when a store link is clicked
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
    }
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
    if (!live.title) live.title = message.length > 80 ? message.slice(0, 77) + '…' : message;
    void persist();
  } catch (e) {
    question.remove();
    prompt.value = message;
    el('error').textContent = errorText(e);
    hideStart(el('messages').childElementCount > 0);
  } finally {
    el('status').textContent = '';
    busy = false;
    updateHeader();
    controls();
    prompt.focus({preventScroll:true});
  }
}

// ---------------------------------------------------------------- saved chats

async function persist() {
  try {
    await saveChat({id: live.id, title: live.title, mode: live.mode, updated: Date.now()}, el('messages').innerHTML);
  } catch { /* storage blocked or full: the chat still works, it just isn't saved */ }
  renderList();
}

function renderList() {
  let chats: ChatMeta[] = [];
  store(() => { chats = listChats(); });
  const list = el('chat-list');
  list.replaceChildren();
  el('no-chats').hidden = chats.length > 0;
  const current = viewing?.id ?? live.id;
  for (const chat of chats) {
    const item = document.createElement('li');
    const open = document.createElement('button');
    open.className = 'chat-link';
    if (chat.id === current) open.setAttribute('aria-current', 'true');
    const title = document.createElement('span');
    title.textContent = chat.title;
    const meta = document.createElement('small');
    meta.textContent = (chat.mode === 'recommend' ? 'Recommendations · ' : '')
      + new Date(chat.updated).toLocaleDateString(undefined, {month:'short', day:'numeric'});
    open.append(title, meta);
    open.onclick = () => void openSaved(chat);
    const remove = document.createElement('button');
    remove.className = 'delete';
    remove.textContent = '×';
    remove.setAttribute('aria-label', 'Delete saved chat: ' + chat.title);
    remove.onclick = () => {
      if (busy || !confirm('Delete "' + chat.title + '"? This can\'t be undone.')) return;
      store(() => deleteChat(chat.id));
      if (chat.id === current) void startNew(currentMode());
      else renderList();
    };
    item.append(open, remove);
    list.append(item);
  }
  controls();
}

async function openSaved(chat: ChatMeta) {
  if (busy || chat.id === (viewing?.id ?? live.id)) return closeSidebar();
  let html: string | null = null;
  try { html = await loadChat(chat.id); } catch { /* unreadable: handled below */ }
  if (html === null) {
    el('error').textContent = "That saved chat couldn't be opened.";
    return;
  }
  await endLive();
  viewing = chat;
  el('messages').innerHTML = html;
  hideStart(true);
  el('ask').hidden = true;
  el('viewing').hidden = false;
  el('viewing-title').textContent = chat.title;
  el('error').textContent = '';
  showWelcomeText();  // keeps the page colors and tab in step with the saved chat's mode
  updateHeader();
  renderList();
  closeSidebar();
  window.scrollTo(0, 0);
}

async function endLive() {
  if (live.session) void request('/chat/' + encodeURIComponent(live.session), {method:'DELETE'}).catch(() => {});
  live = fresh(live.mode);
}

// a new chat; carried = a saved chat whose conversation the new one continues from
async function startNew(mode: Mode, carried?: {html: string; turns: Turn[]; title: string}) {
  await endLive();
  live = fresh(mode);
  viewing = null;
  prompt.value = '';
  el('messages').replaceChildren();
  el('error').textContent = '';
  el('viewing').hidden = true;
  el('ask').hidden = false;
  showWelcome();
  if (carried) {
    live.context = carried.turns;
    live.title = 'Continued: ' + carried.title.replace(/^Continued: /, '');  // at the front so it survives truncation
    el('messages').innerHTML = carried.html;
    el('messages').append(notice('Continued from a saved chat. SteamIntel remembers the conversation above.'));
    hideStart(true);
  }
  updateHeader();
  renderList();
  controls();
  closeSidebar();
  window.scrollTo(0, 0);
  prompt.focus({preventScroll: true});
}

// ---------------------------------------------------------------- welcome and suggestions

function showWelcomeText() {
  const recs = currentMode() === 'recommend';
  swapText(el('welcome-kicker'), recs ? 'GET RECOMMENDATIONS' : 'STEAM CATALOG EXPLORER');
  swapText(el('welcome-title'), recs ? 'What kind of games are you in the mood for?' : 'Hi, what would you like to know about games on Steam?');
  const text = el('welcome-text');
  const connect = recs && !account;
  swapText(text, !recs ? 'Compare games, explore rankings and price trends, or find games like your favorites.'
    : account?.games_visible ? 'Picks are based on your Steam library and what you ask for.'
    : account ? 'Your Steam game list is private, so describe what you like or name a game you loved.'
    : 'Describe what you like or name a game you loved.');
  el('welcome-connect').hidden = !connect;
  prompt.placeholder = recs ? 'Describe a game you’d like, or name one you loved…' : 'Ask about a game, genre, or price…';
}

function showWelcome() {
  showWelcomeText();
  hideStart(false);
  wheel.set([]);
  el('wheel').hidden = true;
  const requestId = ++suggestionRequest;
  const library = live.mode === 'recommend' && Boolean(account?.games_visible);
  const count = 6 + Math.floor(Math.random() * 3);  // 6-8 prompts on the wheel
  void suggestions(live.mode, Boolean(account), count + (library ? 1 : 0)).then(data => {
    if (requestId !== suggestionRequest) return;  // the user switched chats while these loaded
    const rest = data.suggestions.filter(text => text !== LIBRARY_PROMPT).slice(0, count);  // that one has its own tab
    wheel.set(rest);
    el('wheel').hidden = rest.length === 0;
    controls();
  }).catch(() => {});
}

function switchMode(mode: Mode) {
  if (busy || (mode === currentMode() && !viewing && !live.session && !live.context)) return;
  if (mode === 'recommend' && !account) {
    openConnect(true);
    return;
  }
  void startNew(mode);
}

// ---------------------------------------------------------------- Steam account

function setAccount(next: Account | null) {
  account = next;
  store(() => next ? localStorage.setItem(ACCOUNT_KEY, JSON.stringify(next)) : localStorage.removeItem(ACCOUNT_KEY));
  renderAccount();
  // the welcome text, the library tab and the suggestions depend on whether an account is linked
  if (!viewing && el('messages').childElementCount === 0) showWelcome();
}

function renderAccount() {
  const label = el('account-label');
  label.replaceChildren();
  if (account) {
    if (account.avatar_url) {
      const img = document.createElement('img');
      img.src = account.avatar_url;
      img.alt = '';
      label.append(img);
    }
    const name = document.createElement('span');
    name.textContent = account.persona_name ?? 'Steam account';
    label.append(name);
  } else {
    label.textContent = 'Connect Steam';
  }
  el('account-linked').hidden = !account;
  accountButton.classList.toggle('linked', Boolean(account));  // the ▾ arrow only shows when there's a dropdown
  accountButton.setAttribute('aria-haspopup', account ? 'true' : 'dialog');
  if (!account) setMenu(false);
  const link = el<HTMLAnchorElement>('profile-link');
  link.href = account?.profile_url ?? 'https://steamcommunity.com/profiles/' + (account?.steam_id ?? '');
  el('profile-link-text').textContent = 'Open ' + (account?.persona_name ?? 'your') + "'s profile";
  el('account-games').textContent = !account ? '' : account.games_visible
    ? account.game_count.toLocaleString() + ' games in library' : 'Game list is private';
  el('account-message').textContent = account?.message ?? '';
  el('account-message').hidden = !account?.message;
}

// linked: the account button opens a dropdown (profile link, Disconnect). Not linked: a popup to connect.
function setMenu(open: boolean) {
  accountMenu.hidden = !open;
  accountButton.setAttribute('aria-expanded', String(open));
  if (open) el('profile-link').focus();
}
let recommendAfterLink = false;
let dialogVisit = 0;
function openConnect(forRecommendations = false) {
  dialogVisit++;
  recommendAfterLink = forRecommendations;
  el('close-connect').textContent = forRecommendations ? 'Not now' : 'Cancel';
  el<HTMLButtonElement>('connect-btn').disabled = false;
  el('account-error').textContent = '';
  connectDialog.showModal();
  profileInput.focus();
}
accountButton.onclick = () => account ? setMenu(accountMenu.hidden) : openConnect();
el('close-connect').onclick = () => {
  connectDialog.close();
  if (recommendAfterLink) void startNew('recommend');
};
connectDialog.addEventListener('click', e => { if (e.target === connectDialog) connectDialog.close(); });  // backdrop click
document.addEventListener('click', e => {
  if (!accountMenu.hidden && !(e.target as Element).closest('.account-wrap')) setMenu(false);
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && !accountMenu.hidden) { setMenu(false); accountButton.focus(); }
});

el('connect').onsubmit = async event => {
  event.preventDefault();
  const visit = dialogVisit;
  const value = profileInput.value;
  if (!value.trim()) return;
  const button = el<HTMLButtonElement>('connect-btn');
  button.disabled = true;
  el('account-error').textContent = '';
  try {
    const linked = await connectSteam(value);
    if (!connectDialog.open || visit !== dialogVisit) return;
    setAccount(linked);
    profileInput.value = '';
    connectDialog.close();
    if (recommendAfterLink) await startNew('recommend');
    setMenu(true);  // show the linked account (and the privacy note, if its game list is private)
  } catch (e) {
    if (connectDialog.open && visit === dialogVisit) el('account-error').textContent = errorText(e);
  } finally {
    if (visit === dialogVisit) button.disabled = false;
  }
};
el('unlink').onclick = () => { setAccount(null); accountButton.focus(); };

// ---------------------------------------------------------------- page

const wheel = new Wheel(el('wheel'), text => void submit(text));

// the "Connect your Steam account" link under the recommendations welcome text
const connectLink = document.createElement('button');
connectLink.id = 'welcome-connect';
connectLink.className = 'text-link';
connectLink.textContent = 'Connect your Steam account for picks based on your library';
connectLink.hidden = true;
connectLink.onclick = () => openConnect();
el('welcome-text').after(connectLink);

el('tab-chat').onclick = () => switchMode('chat');
el('tab-recommend').onclick = () => switchMode('recommend');
el('library-prompt').onclick = () => void submit(LIBRARY_PROMPT);

// Browsers can't check whether an app is installed, so try the steam:// link the Steam app registers and
// watch whether the page loses focus (the app, or the browser's "Open Steam?" prompt, takes it). If nothing
// happens, offer the website instead.
el('open-steam').onclick = () => {
  let left = false;
  const mark = () => { left = true; };
  window.addEventListener('blur', mark, {once: true});
  el('steam-fallback').hidden = true;
  window.location.href = 'steam://open/main';
  setTimeout(() => {
    window.removeEventListener('blur', mark);
    if (!left && document.hasFocus()) el('steam-fallback').hidden = false;
  }, 1500);
};

// the handle in the middle of the sidebar's edge shows or hides the chat history (remembered per browser)
const SIDEBAR_KEY = 'steamintel.sidebarHidden';
function setSidebarHidden(hidden: boolean) {
  document.body.classList.toggle('sidebar-collapsed', hidden);
  const handle = el('sidebar-handle');
  const label = hidden ? 'Show chat history' : 'Hide chat history';
  handle.setAttribute('aria-expanded', String(!hidden));
  handle.setAttribute('aria-label', label);
  handle.title = label;
  store(() => localStorage.setItem(SIDEBAR_KEY, hidden ? '1' : ''));
}
el('sidebar-handle').onclick = () => setSidebarHidden(!document.body.classList.contains('sidebar-collapsed'));
store(() => setSidebarHidden(localStorage.getItem(SIDEBAR_KEY) === '1'));

function closeSidebar() {
  document.body.classList.remove('sidebar-open');
  el('chats-toggle').setAttribute('aria-expanded', 'false');
}
el('chats-toggle').onclick = () => {
  const open = document.body.classList.toggle('sidebar-open');
  el('chats-toggle').setAttribute('aria-expanded', String(open));
};
el('continue').onclick = () => {
  if (!viewing || busy) return;
  const saved = viewing;
  void startNew(saved.mode, {html: el('messages').innerHTML, turns: turnsFrom(el('messages')), title: saved.title});
};
el('ask').onsubmit = event => { event.preventDefault(); void submit(prompt.value.trim()); };
prompt.oninput = controls;
reset.onclick = () => { if (!busy) void startNew(currentMode()); };

// lets Chrome and Edge offer "Install SteamIntel" (its own app window). Only in the built app: the dev server
// reloads too often for a service worker to be useful
if (import.meta.env.PROD && 'serviceWorker' in navigator) void navigator.serviceWorker.register('/sw.js').catch(() => {});

account = (() => { try { return JSON.parse(localStorage.getItem(ACCOUNT_KEY) ?? 'null') as Account | null; } catch { return null; } })();
renderAccount();
showWelcome();
renderList();
updateHeader();
if (account) {
  // refresh the stored link's name, avatar and game-list visibility
  void steamAccount(account.steam_id).then(setAccount).catch(() => {});
}

void request<{ok:boolean}>('/health').then(data => {
  if (!data.ok) throw new Error();
}).catch(() => { el('health').textContent = "Can't reach SteamIntel right now"; });
void request<{games:number; last_refreshed:string|null}>('/stats').then(data => {
  const date = new Date(data.last_refreshed ?? '');
  el('stats').textContent = data.games.toLocaleString() + ' games' + (isNaN(date.getTime()) ? '' : ' · updated ' + date.toLocaleDateString(undefined,{month:'short',day:'numeric'}));
}).catch(() => {});
